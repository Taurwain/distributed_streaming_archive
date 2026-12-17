// Package demoload drives real, bounded segment traffic from the local demo.
// Its internal viewers join gradually, each requesting one segment every 2s.
package demoload

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"
)

const duration = 90 * time.Second
const endpoint = "http://127.0.0.1:8080"

type stats struct {
	ID        string `json:"id"`
	Viewers   int    `json:"viewers"`
	Requests  int    `json:"requests"`
	Errors    int    `json:"errors"`
	Remaining int    `json:"remaining_seconds"`
}
type generator struct {
	sync.Mutex
	stats
	cancel     context.CancelFunc
	end        time.Time
	generation uint64
}

func Register(mux *http.ServeMux) {
	g := &generator{}
	mux.HandleFunc("GET /api/demo/load", g.status)
	mux.HandleFunc("POST /api/demo/load", g.start)
}

func (g *generator) status(w http.ResponseWriter, r *http.Request) {
	g.Lock()
	s := g.stats
	s.Remaining = max(0, int(time.Until(g.end).Seconds()+0.99))
	if s.Remaining == 0 {
		s.Viewers = 0
	}
	g.Unlock()
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	_ = json.NewEncoder(w).Encode(s)
}

func (g *generator) start(w http.ResponseWriter, r *http.Request) {
	if origin := r.Header.Get("Origin"); origin != "" {
		u, err := url.Parse(origin)
		if err != nil || u.Host != r.Host {
			http.Error(w, "local origin only", 403)
			return
		}
	}
	var in struct {
		ID      string `json:"id"`
		Viewers int    `json:"viewers"`
	}
	if !strings.HasPrefix(r.Header.Get("Content-Type"), "application/json") || json.NewDecoder(http.MaxBytesReader(w, r.Body, 1024)).Decode(&in) != nil || in.Viewers < 0 || in.Viewers > 60 {
		http.Error(w, "expected a, b or c and 0..60 viewers", 400)
		return
	}
	// Only the fixtures have the fixed 30-segment sequence used by watch.
	// Preserve the ID-less stop request used by the demo.
	if in.ID != "a" && in.ID != "b" && in.ID != "c" && !(in.Viewers == 0 && in.ID == "") {
		http.Error(w, "expected a, b or c and 0..60 viewers", 400)
		return
	}
	g.Lock()
	if g.cancel != nil {
		g.cancel()
	}
	g.generation++
	if in.Viewers == 0 {
		g.Viewers = 0
		g.end = time.Time{}
	} else {
		ctx, cancel := context.WithTimeout(context.Background(), duration)
		g.cancel = cancel
		g.end = time.Now().Add(duration)
		g.stats = stats{ID: in.ID, Viewers: in.Viewers}
		for i := 0; i < in.Viewers; i++ {
			go g.watch(ctx, g.generation, in.ID, i, in.Viewers)
		}
	}
	g.Unlock()
	g.status(w, r)
}

var client = &http.Client{Timeout: 4 * time.Second}

func (g *generator) watch(ctx context.Context, generation uint64, id string, index, viewers int) {
	t := time.NewTimer(2 * time.Second * time.Duration(index) / time.Duration(viewers))
	defer t.Stop()
	for n := index; ; n++ {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
		t.Reset(2 * time.Second)
		req, _ := http.NewRequestWithContext(ctx, "GET", fmt.Sprintf("%s/media/%s/seg%03d.ts", endpoint, id, n%30), nil)
		res, err := client.Do(req)
		failed := err != nil
		if !failed {
			bytes, readErr := io.Copy(io.Discard, res.Body)
			_ = res.Body.Close()
			failed = res.StatusCode != 200 || readErr != nil || bytes == 0
		}
		g.Lock()
		if g.generation == generation && ctx.Err() == nil {
			g.Requests++
			if failed {
				g.Errors++
			}
		}
		g.Unlock()
	}
}
