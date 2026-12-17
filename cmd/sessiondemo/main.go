// sessiondemo lets the local web UI publish a bounded synthetic session.
// It never accepts a path, duration, command, credential or media URL from a browser.
package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"os/exec"
	"os/signal"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

const addr = "127.0.0.1:18082"

type status struct {
	State   string `json:"state"`
	ID      string `json:"id,omitempty"`
	Started int64  `json:"started_ms,omitempty"`
}

type demo struct {
	mu      sync.Mutex
	last    status
	publish func() (string, error)
}

func (d *demo) run() {
	id, err := d.publish()
	d.mu.Lock()
	defer d.mu.Unlock()
	if err != nil {
		log.Print(err)
		d.last.State = "error"
		return
	}
	d.last.State, d.last.ID = "ready", id
}

func (d *demo) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Host != addr || r.URL.Path != "/session" {
		http.NotFound(w, r)
		return
	}
	origin := r.Header.Get("Origin")
	if origin != "http://127.0.0.1:18080" && origin != "http://localhost:18080" {
		http.Error(w, "local demo only", 403)
		return
	}
	w.Header().Set("Access-Control-Allow-Origin", origin)
	w.Header().Set("Vary", "Origin")
	w.Header().Set("Cache-Control", "no-store")
	if r.Method == "OPTIONS" {
		w.Header().Set("Access-Control-Allow-Methods", "GET, POST")
		w.Header().Set("Access-Control-Allow-Headers", "X-Archive-Demo")
		w.WriteHeader(204)
		return
	}
	d.mu.Lock()
	defer d.mu.Unlock()
	code := 200
	switch r.Method {
	case "GET":
	case "POST":
		if r.Header.Get("X-Archive-Demo") != "record" || r.ContentLength != 0 || r.URL.RawQuery != "" {
			http.Error(w, "invalid request", 400)
			return
		}
		if d.last.State == "running" {
			code = 409
		} else {
			code = 202
			d.last = status{State: "running", Started: time.Now().UnixMilli()}
			go d.run()
		}
	default:
		w.Header().Set("Allow", "GET, POST, OPTIONS")
		w.WriteHeader(405)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(d.last)
}

var receipt = regexp.MustCompile(`^replay-[0-9a-f]{16}$`)

func publish(ctx context.Context) (string, error) {
	// Check room before starting. The controller performs final capacity checks.
	client := http.Client{Timeout: 4 * time.Second, Transport: &http.Transport{}, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	res, err := client.Get("http://127.0.0.1:18080/api/videos")
	if err != nil {
		return "", err
	}
	defer res.Body.Close()
	var videos []json.RawMessage
	if res.StatusCode != 200 || json.NewDecoder(io.LimitReader(res.Body, 1<<20)).Decode(&videos) != nil || len(videos) < 3 || len(videos) >= 12 {
		return "", fmt.Errorf("catalog unavailable or full")
	}
	job, cancel := context.WithTimeout(ctx, 175*time.Second)
	defer cancel()
	cmd := exec.CommandContext(job, "scripts/session.sh", "20")
	cmd.Stderr = os.Stderr
	cmd.WaitDelay = 2 * time.Second
	out, err := cmd.Output()
	if err != nil {
		return "", err
	}
	return parseReceipt(out)
}

func parseReceipt(out []byte) (string, error) {
	fields := strings.Fields(string(out))
	if len(fields) != 3 || !receipt.MatchString(fields[0]) || !strings.HasSuffix(fields[2], "s") {
		return "", fmt.Errorf("invalid session receipt")
	}
	// Inspect the saved duration, not just the requested duration. Playback may
	// already have started by the time the script reads the registration.
	seconds, err := strconv.Atoi(strings.TrimSuffix(fields[2], "s"))
	if err != nil || seconds < 18 || seconds > 22 {
		return "", fmt.Errorf("unexpected replay duration %q", fields[2])
	}
	switch fields[1] {
	case "COLD", "WARMING", "HOT", "COOLING":
		return fields[0], nil
	default:
		return "", fmt.Errorf("unexpected recording state %q", fields[1])
	}
}

func main() {
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	handler := &demo{last: status{State: "idle"}, publish: func() (string, error) { return publish(ctx) }}
	server := http.Server{Addr: addr, Handler: handler, ReadHeaderTimeout: 4 * time.Second, ReadTimeout: 5 * time.Second, WriteTimeout: 5 * time.Second, IdleTimeout: 15 * time.Second}
	go func() { <-ctx.Done(); _ = server.Close() }()
	if err := server.ListenAndServe(); err != nil && err != http.ErrServerClosed {
		log.Fatal(err)
	}
}
