package control

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
)

// All fields are protected by video.mu. The UI shows the last ten one-second
// buckets. HPA consumes the raw cumulative counter through its own adapter.
type traffic struct {
	last                      time.Time
	active                    int
	requests, failures, bytes uint64
	duration                  time.Duration
	buckets                   [10]struct {
		at    int64
		count uint64
	}
}

func (t *traffic) segment(now time.Time) {
	t.requests++
	sec := now.Unix()
	b := &t.buckets[sec%10]
	if b.at != sec {
		b.at = sec
		b.count = 0
	}
	b.count++
}

func (t *traffic) rate(now time.Time) float64 {
	var total uint64
	for _, b := range t.buckets {
		if delta := now.Unix() - b.at; delta >= 0 && delta < 10 {
			total += b.count
		}
	}
	return float64(total) / 10
}

func (s *Server) metricsFresh(now time.Time) bool {
	return s.cfg.Mode == "static" || now.Sub(time.Unix(s.lastScrape.Load(), 0)) < time.Minute
}

func (s *Server) metrics(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
	var data strings.Builder
	data.WriteString("# TYPE archive_segment_requests_total counter\n")
	for _, v := range s.videos() {
		v.mu.Lock()
		t, desired, ready := v.traffic, v.desired, v.ready
		v.mu.Unlock()
		id := v.reg.ID
		fmt.Fprintf(&data, "archive_segment_requests_total{video_id=%q} %d\n", id, t.requests)
		fmt.Fprintf(&data, "archive_media_errors_total{video_id=%q} %d\n", id, t.failures)
		fmt.Fprintf(&data, "archive_media_bytes_total{video_id=%q} %d\n", id, t.bytes)
		fmt.Fprintf(&data, "archive_media_duration_seconds_sum{video_id=%q} %.6f\n", id, t.duration.Seconds())
		fmt.Fprintf(&data, "archive_media_active{video_id=%q} %d\n", id, t.active)
		fmt.Fprintf(&data, "archive_desired_replicas{video_id=%q} %d\n", id, desired)
		fmt.Fprintf(&data, "archive_ready_replicas{video_id=%q} %d\n", id, ready)
	}
	if _, err := io.WriteString(w, data.String()); err == nil && r.Method == "GET" {
		s.lastScrape.Store(time.Now().Unix())
	}
}

func (v *video) available(now time.Time) bool {
	return v.op.State == hot && v.ready > 0 && now.Sub(v.observed) < 10*time.Second
}

func (s *Server) media(w http.ResponseWriter, r *http.Request) {
	v := s.lookup(r.PathValue("id"))
	if v == nil {
		notFound(w, r)
		return
	}
	file, ok := v.files[r.PathValue("file")]
	if !ok {
		notFound(w, r)
		return
	}
	start := time.Now().UTC()
	v.mu.Lock()
	if v.op.State == cooling {
		if err := s.demand(r.Context(), v, false); err != nil {
			v.mu.Unlock()
			unavailable(w, r)
			return
		}
	}
	if !v.available(start) {
		v.mu.Unlock()
		unavailable(w, r)
		return
	}
	v.traffic.last = start
	v.traffic.active++
	if file.Path != manifest && r.Method == "GET" {
		v.traffic.segment(start)
	}
	v.mu.Unlock()
	var sent int
	var success bool
	defer func() {
		v.mu.Lock()
		defer v.mu.Unlock()
		v.traffic.last = time.Now().UTC()
		v.traffic.active--
		v.traffic.bytes += uint64(sent)
		v.traffic.duration += time.Since(start)
		if !success {
			v.traffic.failures++
		}
	}()

	body, err := s.fetch(r.Context(), v, file)
	if errors.Is(err, errMissing) {
		notFound(w, r)
		return
	}
	if err != nil {
		unavailable(w, r)
		return
	}
	mime := "video/mp2t"
	if file.Path == manifest {
		mime = "application/vnd.apple.mpegurl"
	}
	w.Header().Set("Content-Type", mime)
	w.Header().Set("Cache-Control", "no-store")
	out := &countWriter{ResponseWriter: w}
	http.ServeContent(out, r, file.Path, time.Time{}, bytes.NewReader(body))
	sent, success = out.bytes, out.success
}

type countWriter struct {
	http.ResponseWriter
	bytes   int
	success bool
}

func (w *countWriter) WriteHeader(code int) {
	w.success = code == 200 || code == 206
	w.ResponseWriter.WriteHeader(code)
}
func (w *countWriter) Write(b []byte) (int, error) {
	n, err := w.ResponseWriter.Write(b)
	w.bytes += n
	if err != nil {
		w.success = false
	}
	return n, err
}

var errMissing = errors.New("delivery file not found")

// The readiness probe and the public gateway use the same Service, path,
// transport and checksum. Only validated paths reach the upstream.
func (s *Server) fetch(ctx context.Context, v *video, file asset) ([]byte, error) {
	url := "http://delivery-" + v.reg.ID + ":8080/" + file.Path
	req, err := http.NewRequestWithContext(ctx, "GET", url, nil)
	if err != nil {
		return nil, err
	}
	resp, err := s.client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode == 404 {
		return nil, errMissing
	}
	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("delivery status %d", resp.StatusCode)
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, file.Size+1))
	if err != nil {
		return nil, err
	}
	sum := sha256.Sum256(body)
	if int64(len(body)) != file.Size || !strings.EqualFold(hex.EncodeToString(sum[:]), file.SHA) {
		return nil, errors.New("delivery size or SHA-256 mismatch")
	}
	return body, nil
}
