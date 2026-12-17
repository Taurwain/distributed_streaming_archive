package control

import (
	"context"
	"crypto/rand"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"time"
)

type card struct {
	Registered time.Time `json:"registered_at"`
	ID         string    `json:"id"`
	Title      string    `json:"title"`
	Duration   int       `json:"duration_seconds"`
	State      string    `json:"state"`
	Available  bool      `json:"available"`
	Playback   string    `json:"playback_url"`
	Status     string    `json:"status_url"`
	Desired    int       `json:"desired"`
	Ready      int       `json:"ready"`
	RPS        float64   `json:"rps"`
	Mode       string    `json:"mode"`
	Error      string    `json:"error_code"`
}

func (s *Server) card(v *video) card {
	now := time.Now()
	c := card{Registered: v.registered, ID: v.reg.ID, Title: v.reg.Title, Duration: v.reg.Duration, State: v.op.State, Available: v.available(now), Status: "/api/videos/" + v.reg.ID + "/status", Desired: v.desired, Ready: v.ready, RPS: v.traffic.rate(now), Mode: s.cfg.Mode, Error: v.op.Error}
	if c.Available {
		c.Playback = "/media/" + c.ID + "/" + manifest
	}
	return c
}

func (s *Server) snapshot(v *video) card {
	v.mu.Lock()
	defer v.mu.Unlock()
	return s.card(v)
}

func send(w http.ResponseWriter, status int, data any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(data)
}
func problem(w http.ResponseWriter, status int, code, message string) {
	send(w, status, map[string]string{"code": code, "message": message, "request_id": w.Header().Get("X-Request-ID")})
}
func notFound(w http.ResponseWriter, r *http.Request) {
	problem(w, 404, "NOT_FOUND", "Resource not found")
}
func unavailable(w http.ResponseWriter, r *http.Request) {
	problem(w, 503, "UNAVAILABLE", "Temporarily unavailable")
}

func (s *Server) operator(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if subtle.ConstantTimeCompare([]byte(r.Header.Get("Authorization")), []byte("Bearer "+s.cfg.Token)) != 1 {
			w.Header().Set("WWW-Authenticate", "Bearer")
			problem(w, 401, "UNAUTHORIZED", "Operator token required")
			return
		}
		next(w, r)
	}
}

func (s *Server) Handler(mux *http.ServeMux) http.Handler {
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(200) })
	mux.HandleFunc("GET /readyz", func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), time.Second)
		defer cancel()
		if s.db.PingContext(ctx) != nil {
			unavailable(w, r)
			return
		}
		w.WriteHeader(200)
	})
	mux.HandleFunc("GET /metrics", s.metrics)
	mux.HandleFunc("GET /media/{id}/{file}", s.media)
	mux.HandleFunc("GET /api/videos", func(w http.ResponseWriter, r *http.Request) {
		out := []card{}
		for _, v := range s.videos() {
			out = append(out, s.snapshot(v))
		}
		send(w, 200, out)
	})
	mux.HandleFunc("GET /api/videos/{id}", s.status)
	mux.HandleFunc("GET /api/videos/{id}/status", s.status)
	mux.HandleFunc("POST /api/videos/{id}/prepare", s.prepare(false))
	mux.HandleFunc("POST /api/videos", s.operator(s.registration))
	mux.HandleFunc("GET /api/admin/videos/{id}", s.operator(s.admin))
	mux.HandleFunc("POST /api/admin/videos/{id}/retry", s.operator(s.prepare(true)))
	mux.HandleFunc("GET /api/admin/policy", s.operator(func(w http.ResponseWriter, r *http.Request) {
		send(w, 200, map[string]any{"version": s.version, "saved": s.policy, "effective": s.policy, "mode": s.cfg.Mode, "metrics_fresh": s.metricsFresh(time.Now())})
	}))
	mux.HandleFunc("/api/", notFound)
	mux.HandleFunc("/media/", notFound)
	static := http.FileServer(http.Dir(s.cfg.Web))
	mux.HandleFunc("GET /posters/{file}", s.poster(static))
	mux.HandleFunc("/posters/", notFound)
	mux.Handle("/", static)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var id [12]byte
		_, _ = rand.Read(id[:])
		w.Header().Set("X-Request-ID", hex.EncodeToString(id[:]))
		// Reject traversal before ServeMux can normalize and redirect it.
		if strings.Contains(r.URL.Path, "..") || strings.Contains(r.URL.Path, "//") || strings.ContainsAny(r.URL.Path, "\\\x00") || r.URL.RawPath != "" {
			notFound(w, r)
			return
		}
		mux.ServeHTTP(w, r)
	})
}

func (s *Server) status(w http.ResponseWriter, r *http.Request) {
	v := s.lookup(r.PathValue("id"))
	if v == nil {
		notFound(w, r)
		return
	}
	send(w, 200, s.snapshot(v))
}

func (s *Server) admin(w http.ResponseWriter, r *http.Request) {
	v := s.lookup(r.PathValue("id"))
	if v == nil {
		notFound(w, r)
		return
	}
	v.mu.Lock()
	result := struct {
		card
		Operation operation `json:"operation"`
		Attempts  int       `json:"attempts"`
		Reason    string    `json:"reason"`
		Policy    policy    `json:"effective_policy"`
		Warning   string    `json:"cluster_error,omitempty"`
		Fresh     bool      `json:"metrics_fresh"`
		Active    int       `json:"active_requests"`
	}{s.card(v), v.op, v.op.Attempts, v.op.Reason, s.policy, v.warning, s.metricsFresh(time.Now()), v.traffic.active}
	v.mu.Unlock()
	send(w, 200, result)
}

func (s *Server) registration(w http.ResponseWriter, r *http.Request) {
	reg, err := decode(http.MaxBytesReader(w, r.Body, maxJSON))
	if err != nil {
		problem(w, 400, "INVALID_JSON", "Invalid registration")
		return
	}
	v, created, err := s.register(r.Context(), reg)
	switch {
	case errors.Is(err, errConflict):
		problem(w, 409, "CONFLICT", "Video already exists or catalog is full")
	case errors.Is(err, errInvalid):
		problem(w, 400, "INVALID_SOURCE", "Check metadata, manifest and checksums")
	case err != nil:
		unavailable(w, r)
	case created:
		send(w, 201, s.snapshot(v))
	default:
		send(w, 200, s.snapshot(v))
	}
}

func (s *Server) prepare(retry bool) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		v := s.lookup(r.PathValue("id"))
		if v == nil {
			notFound(w, r)
			return
		}
		v.mu.Lock()
		err := s.demand(r.Context(), v, retry)
		c := s.card(v)
		v.mu.Unlock()
		switch {
		case errors.Is(err, errActiveLimit):
			w.Header().Set("Retry-After", "5")
			problem(w, 503, "ACTIVE_LIMIT", "All active video slots are in use")
		case errors.Is(err, errConflict):
			problem(w, 409, "CONFLICT", "Cannot retry in this state")
		case errors.Is(err, errUnavailable):
			send(w, 503, map[string]string{"code": c.Error, "error_code": c.Error, "message": "Operator retry required", "request_id": w.Header().Get("X-Request-ID"), "status_url": c.Status})
		case err != nil:
			unavailable(w, r)
		case c.Available:
			send(w, 200, c)
		default:
			w.Header().Set("Retry-After", "1")
			send(w, 202, c)
		}
	}
}
