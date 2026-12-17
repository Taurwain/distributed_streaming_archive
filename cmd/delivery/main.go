// Locally: VIDEO_ID=a ORIGIN_DIR=.local/fixtures LISTEN_ADDR=127.0.0.1:8080 go run ./cmd/delivery
package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"sync/atomic"
	"syscall"
	"time"
)

type delivery struct {
	active    atomic.Pointer[cache]
	draining  atomic.Bool
	cacheLost atomic.Bool
	segments  atomic.Uint64
	bytes     atomic.Uint64
}

func (d *delivery) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet && r.Method != http.MethodHead {
		w.Header().Set("Allow", "GET, HEAD")
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	}
	c := d.active.Load()
	switch r.URL.Path {
	case "/healthz":
		if d.cacheLost.Load() {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		w.WriteHeader(http.StatusOK)
		return
	case "/readyz":
		if c == nil || d.draining.Load() {
			w.WriteHeader(http.StatusServiceUnavailable)
		} else {
			w.WriteHeader(http.StatusOK)
		}
		return
	case "/metrics":
		w.Header().Set("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
		fmt.Fprintf(w, "# TYPE delivery_segments_total counter\ndelivery_segments_total %d\n"+
			"# TYPE delivery_bytes_total counter\ndelivery_bytes_total %d\n", d.segments.Load(), d.bytes.Load())
		return
	}
	name := strings.TrimPrefix(r.URL.Path, "/")
	if name != playlist && !segment.MatchString(name) {
		http.NotFound(w, r)
		return
	}
	if c == nil {
		http.Error(w, "not ready", http.StatusServiceUnavailable)
		return
	}
	if !c.files[name] {
		http.NotFound(w, r)
		return
	}
	f, err := os.Open(filepath.Join(c.dir, name))
	if err != nil {
		// Let Kubernetes restart the container to rebuild a lost cache.
		d.cacheLost.Store(true)
		d.active.CompareAndSwap(c, nil)
		http.Error(w, "cache unavailable", http.StatusServiceUnavailable)
		return
	}
	defer f.Close()
	if name == playlist {
		w.Header().Set("Content-Type", "application/vnd.apple.mpegurl")
	} else {
		w.Header().Set("Content-Type", "video/mp2t")
	}
	w.Header().Set("Cache-Control", "no-store")
	out := &mediaWriter{ResponseWriter: w}
	http.ServeContent(out, r, name, time.Time{}, f)
	if out.success && r.Method == http.MethodGet {
		d.bytes.Add(out.bytes)
		if name != playlist {
			d.segments.Add(1)
		}
	}
}

// Count bytes actually written, including byte ranges but excluding HTTP errors.
type mediaWriter struct {
	http.ResponseWriter
	success bool
	bytes   uint64
}

func (w *mediaWriter) WriteHeader(code int) {
	w.success = code == http.StatusOK || code == http.StatusPartialContent
	w.ResponseWriter.WriteHeader(code)
}

func (w *mediaWriter) Write(p []byte) (int, error) {
	n, err := w.ResponseWriter.Write(p)
	w.bytes += uint64(n)
	return n, err
}

func run() error {
	id := os.Getenv("VIDEO_ID")
	origin := os.Getenv("ORIGIN_DIR")
	if origin == "" {
		origin = "/origin"
	}
	addr := os.Getenv("LISTEN_ADDR")
	if addr == "" {
		addr = ":8080"
	}
	dir, err := os.MkdirTemp(os.Getenv("CACHE_DIR"), "delivery-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(dir)
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	listener, err := net.Listen("tcp", addr)
	if err != nil {
		return err
	}
	d := &delivery{}
	server := &http.Server{Handler: d, ReadHeaderTimeout: 5 * time.Second, IdleTimeout: 30 * time.Second, WriteTimeout: 20 * time.Second}
	done := make(chan error, 1)
	go func() { done <- server.Serve(listener) }()
	c, err := warm(origin, id, dir)
	if err != nil {
		server.Close()
		return err
	}
	d.active.Store(c)
	log.Printf("video_id=%s ready files=%d addr=%s", id, len(c.files), listener.Addr())
	select {
	case err := <-done:
		return err
	case <-ctx.Done():
		// During HPA scale-down, Service routes can briefly still point to
		// this pod. Withdraw readiness first, but serve those requests from
		// the intact cache. Leave 20s to finish transfers within the 30s grace.
		d.draining.Store(true)
		time.Sleep(5 * time.Second)
		drain, cancel := context.WithTimeout(context.Background(), 20*time.Second)
		defer cancel()
		return server.Shutdown(drain)
	}
}

func main() {
	log.SetFlags(log.LstdFlags | log.LUTC)
	if err := run(); err != nil && !errors.Is(err, http.ErrServerClosed) {
		log.Fatal(err)
	}
}
