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
	"slices"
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
	MaxActive int    `json:"max_active_videos"`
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
	slots      chan struct{}
}

type video struct {
	registered     time.Time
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
	p := policy{Mode: cfg.Mode, Idle: cfg.IdleSeconds, Lease: 60, Timeout: 120, Attempts: 3, Min: 1, Max: 3, MaxVideos: 12, MaxActive: 3}
	if p.Mode == "static" {
		p.Min = 3
	}
	s := &Server{db: db, cluster: c, cfg: cfg, policy: p, catalog: make(map[string]*video),
		slots:  make(chan struct{}, p.MaxActive),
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
	for _, id := range fixtureIDs {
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
	rows, err := s.db.QueryContext(ctx, "SELECT registration,operation,revision,created_at FROM archive_videos")
	if err != nil {
		return err
	}
	defer rows.Close()
	for rows.Next() {
		var raw, opRaw []byte
		var reg registration
		var op operation
		var revision int64
		var registered time.Time
		if err := rows.Scan(&raw, &opRaw, &revision, &registered); err != nil {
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
		if op.needsSlot() && !s.reserveSlot() {
			return fmt.Errorf("restored operations exceed active video limit of %d", s.policy.MaxActive)
		}
		v := makeVideo(reg, op, revision)
		v.registered = registered.UTC()
		s.catalog[reg.ID] = v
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
	// Keep older DNS-safe IDs readable and idempotent. Only new registrations
	// are restricted to the fixture and automatic recording namespaces.
	if !slices.Contains(fixtureIDs[:], reg.ID) && !replayID.MatchString(reg.ID) {
		return nil, false, errInvalid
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
	if !s.hasRoom(reg.ID) {
		return nil, false, errConflict
	}
	op := operation{State: cold, Changed: time.Now().UTC(), Mode: s.cfg.Mode}
	raw, _ := json.Marshal(reg)
	state, _ := json.Marshal(op)
	var registered time.Time
	err := s.db.QueryRowContext(ctx, "INSERT INTO archive_videos(id,registration,operation) VALUES ($1,$2,$3) RETURNING created_at", reg.ID, string(raw), string(state)).Scan(&registered)
	if err != nil {
		return nil, false, err
	}
	v := makeVideo(reg, op, 1)
	v.registered = registered.UTC()
	s.catalog[reg.ID] = v
	return v, true, nil
}

// Caller holds s.mu. A temporarily missing fixture keeps its catalog slot.
func (s *Server) hasRoom(id string) bool {
	used := len(s.catalog)
	for _, fixture := range fixtureIDs {
		if fixture != id && s.catalog[fixture] == nil {
			used++
		}
	}
	return used < s.policy.MaxVideos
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
	// Serialize admissions across different video IDs without locking any
	// other video. A slot remains occupied until deletion is confirmed and
	// the inactive state has been persisted.
	wasActive, active := v.op.needsSlot(), next.needsSlot()
	if !wasActive && active && !s.reserveSlot() {
		return errActiveLimit
	}
	raw, _ := json.Marshal(next)
	ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	var rev int64
	err := s.db.QueryRowContext(ctx, `UPDATE archive_videos SET operation=$1,revision=revision+1
 WHERE id=$2 AND revision=$3 RETURNING revision`, string(raw), v.reg.ID, v.revision).Scan(&rev)
	if err != nil {
		if !wasActive && active {
			<-s.slots
		}
		return err
	}
	if wasActive && !active {
		<-s.slots
	}
	if next.State != v.op.State {
		log.Printf("video_id=%s generation=%d %s -> %s reason=%q", v.reg.ID, next.Generation, v.op.State, next.State, next.Reason)
	}
	v.op = next
	v.revision = rev
	return nil
}
