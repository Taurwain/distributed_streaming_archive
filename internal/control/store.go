package control

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net/http"
	"reflect"
	"sort"
	"sync"
	"sync/atomic"
	"time"

	"archive/migrations"
)

type Cluster interface {
	Ensure(context.Context, string, string) error
	Status(context.Context, string) (int, int, error)
	Delete(context.Context, string) error
}

type Config struct {
	Mode, Origin, Web, Token string
	IdleSeconds              int
}

type policy struct {
	Mode      string `json:"mode"`
	Idle      int    `json:"idle_seconds"`
	Lease     int    `json:"lease_seconds"`
	Timeout   int    `json:"warming_seconds"`
	Attempts  int    `json:"max_attempts"`
	Min       int    `json:"min_replicas"`
	Max       int    `json:"max_replicas"`
	MaxVideos int    `json:"max_videos"`
}

type Server struct {
	db         *sql.DB
	cluster    Cluster
	cfg        Config
	policy     policy
	version    int64
	client     *http.Client
	lastScrape atomic.Int64
	mu         sync.RWMutex
	catalog    map[string]*video
}

type video struct {
	reg            registration
	files          map[string]asset
	mu             sync.Mutex
	op             operation
	revision       int64
	desired, ready int
	observed       time.Time
	warning        string
	traffic        traffic
}

func makeVideo(reg registration, op operation, revision int64) *video {
	v := &video{reg: reg, op: op, revision: revision, files: make(map[string]asset)}
	for _, a := range reg.Files {
		v.files[a.Path] = a
	}
	return v
}

func New(ctx context.Context, db *sql.DB, c Cluster, cfg Config) (*Server, error) {
	if cfg.Mode != "dynamic" && cfg.Mode != "static" || cfg.Token == "" || cfg.IdleSeconds <= 0 || cfg.IdleSeconds > 86400*365 {
		return nil, errors.New("invalid MODE, OPERATOR_TOKEN or IDLE_SECONDS")
	}
	p := policy{Mode: cfg.Mode, Idle: cfg.IdleSeconds, Lease: 60, Timeout: 120, Attempts: 3, Min: 1, Max: 3, MaxVideos: 3}
	if p.Mode == "static" {
		p.Min = 3
	}
	s := &Server{db: db, cluster: c, cfg: cfg, policy: p, catalog: make(map[string]*video),
		client: &http.Client{Timeout: 20 * time.Second, Transport: &http.Transport{DisableKeepAlives: true, DisableCompression: true}, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}}
	if err := migrations.Apply(ctx, db); err != nil {
		return nil, err
	}
	data, _ := json.Marshal(p)
	err := db.QueryRowContext(ctx, `
 WITH current AS (SELECT version,policy FROM archive_policies ORDER BY version DESC LIMIT 1),
 added AS (INSERT INTO archive_policies(policy)
 SELECT $1::jsonb WHERE NOT EXISTS (SELECT FROM current WHERE policy=$1::jsonb)
 RETURNING version)
 SELECT coalesce((SELECT version FROM added),(SELECT version FROM current))`, string(data)).Scan(&s.version)
	if err != nil {
		return nil, err
	}
	if err = s.restore(ctx); err != nil {
		return nil, err
	}
	for _, id := range []string{"a", "b", "c"} {
		if s.catalog[id] != nil {
			continue
		}
		reg, err := readRegistration(cfg.Origin, id)
		if err == nil {
			_, _, err = s.register(ctx, reg)
		}
		if err != nil {
			log.Printf("video_id=%s automatic registration: %v", id, err)
		}
	}
	return s, nil
}

func (s *Server) restore(ctx context.Context) error {
	rows, err := s.db.QueryContext(ctx, "SELECT registration,operation,revision FROM archive_videos")
	if err != nil {
		return err
	}
	defer rows.Close()
	for rows.Next() {
		var raw, opRaw []byte
		var reg registration
		var op operation
		var revision int64
		if err := rows.Scan(&raw, &opRaw, &revision); err != nil {
			return err
		}
		if err := json.Unmarshal(raw, &reg); err != nil {
			return err
		}
		if err := reg.validate(); err != nil {
			return err
		}
		if err := json.Unmarshal(opRaw, &op); err != nil {
			return err
		}
		s.catalog[reg.ID] = makeVideo(reg, op, revision)
	}
	return rows.Err()
}

var (
	errConflict = errors.New("registration conflict or capacity reached")
	errInvalid  = errors.New("invalid source")
)

func (s *Server) register(ctx context.Context, reg registration) (*video, bool, error) {
	if !validID.MatchString(reg.ID) {
		return nil, false, errInvalid
	}
	if v := s.lookup(reg.ID); v != nil {
		if reflect.DeepEqual(reg, v.reg) {
			return v, false, nil
		}
		return nil, false, errConflict
	}
	if err := reg.validate(); err != nil {
		return nil, false, fmt.Errorf("%w: %v", errInvalid, err)
	}
	if err := reg.verify(s.cfg.Origin); err != nil {
		return nil, false, fmt.Errorf("%w: %v", errInvalid, err)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if v := s.catalog[reg.ID]; v != nil {
		if reflect.DeepEqual(reg, v.reg) {
			return v, false, nil
		}
		return nil, false, errConflict
	}
	if len(s.catalog) >= s.policy.MaxVideos {
		return nil, false, errConflict
	}
	op := operation{State: cold, Changed: time.Now().UTC(), Mode: s.cfg.Mode}
	raw, _ := json.Marshal(reg)
	state, _ := json.Marshal(op)
	_, err := s.db.ExecContext(ctx, "INSERT INTO archive_videos(id,registration,operation) VALUES ($1,$2,$3)", reg.ID, string(raw), string(state))
	if err != nil {
		return nil, false, err
	}
	v := makeVideo(reg, op, 1)
	s.catalog[reg.ID] = v
	return v, true, nil
}

func (s *Server) lookup(id string) *video {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.catalog[id]
}

func (s *Server) videos() []*video {
	s.mu.RLock()
	defer s.mu.RUnlock()
	list := make([]*video, 0, len(s.catalog))
	for _, v := range s.catalog {
		list = append(list, v)
	}
	sort.Slice(list, func(i, j int) bool { return list[i].reg.ID < list[j].reg.ID })
	return list
}

// Caller holds v.mu. Publish a transition only after PostgreSQL commits it.
func (s *Server) save(ctx context.Context, v *video, next operation) error {
	if next == v.op {
		return nil
	}
	if next.State != v.op.State {
		next.Changed = time.Now().UTC()
	}
	raw, _ := json.Marshal(next)
	ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	var rev int64
	err := s.db.QueryRowContext(ctx, `UPDATE archive_videos SET operation=$1,revision=revision+1
 WHERE id=$2 AND revision=$3 RETURNING revision`, string(raw), v.reg.ID, v.revision).Scan(&rev)
	if err != nil {
		return err
	}
	if next.State != v.op.State {
		log.Printf("video_id=%s generation=%d %s -> %s reason=%q", v.reg.ID, next.Generation, v.op.State, next.State, next.Reason)
	}
	v.op = next
	v.revision = rev
	return nil
}
