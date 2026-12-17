package control

import (
	"bytes"
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	_ "github.com/lib/pq"
)

type fakeCluster struct {
	desired, ready int
	calls          []int
	onDelete       func()
}

func (c *fakeCluster) Ensure(_ context.Context, id, mode string) error {
	c.calls = append(c.calls, c.ready)
	c.desired = 1
	if mode == "static" {
		c.desired = 3
	}
	return nil
}
func (c *fakeCluster) Status(context.Context, string) (int, int, error) {
	return c.desired, c.ready, nil
}
func (c *fakeCluster) Delete(context.Context, string) error {
	if c.onDelete != nil {
		c.onDelete()
	}
	c.desired, c.ready = 0, 0
	return nil
}

type roundTrip func(*http.Request) (*http.Response, error)

func (rt roundTrip) RoundTrip(r *http.Request) (*http.Response, error) { return rt(r) }

const playlist = "#EXTM3U\n#EXTINF:2,\nseg000.ts\n#EXT-X-ENDLIST\n"
const mediaBytes = "example segment"

func fixture(t *testing.T, dir, id string) registration {
	t.Helper()
	root := filepath.Join(dir, id)
	check(t, os.MkdirAll(root, 0700))
	r := registration{ID: id, Title: "Видео", Origin: "origin://" + id, Duration: 2, Profile: "hls-720p"}
	for _, name := range []string{manifest, "seg000.ts"} {
		body := mediaBytes
		if name == manifest {
			body = playlist
		}
		check(t, os.WriteFile(filepath.Join(root, name), []byte(body), 0600))
		r.Files = append(r.Files, asset{name, int64(len(body)), fmt.Sprintf("%x", sha256.Sum256([]byte(body)))})
	}
	data, err := json.Marshal(r)
	check(t, err)
	check(t, os.WriteFile(filepath.Join(root, "registration.json"), data, 0600))
	return r
}

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func request(h http.Handler, method, path, token string, body []byte) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, path, bytes.NewReader(body))
	if token != "" {
		r.Header.Set("Authorization", "Bearer "+token)
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	return w
}

func TestOriginAndGateway(t *testing.T) {
	dir := t.TempDir()
	reg := fixture(t, dir, "a")
	check(t, reg.validate())
	check(t, reg.verify(dir))
	check(t, os.WriteFile(filepath.Join(dir, "a", "seg000.ts"), []byte("altered segment"), 0600))
	if reg.verify(dir) == nil {
		t.Fatal("corrupt source accepted")
	}
	v := makeVideo(reg, operation{State: hot}, 1)
	v.observed = time.Now()
	v.ready = 1
	s := &Server{catalog: map[string]*video{"a": v}, client: &http.Client{Transport: roundTrip(func(r *http.Request) (*http.Response, error) {
		if r.Host != "delivery-a:8080" || r.Header.Get("Authorization") != "" {
			t.Fatalf("invalid upstream request %v", r)
		}
		body := mediaBytes
		if r.URL.Path == "/index.m3u8" {
			body = playlist
		}
		return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(body))}, nil
	})}}
	h := s.Handler(http.NewServeMux())
	for _, tc := range []struct {
		path   string
		status int
		want   string
	}{
		{"/metrics", 200, `archive_segment_requests_total{video_id="a"} 0`},
		{"/media/a/index.m3u8", 200, playlist},
		{"/media/a/seg000.ts", 200, mediaBytes},
		{"/media/a/seg001.ts", 404, "NOT_FOUND"},
		{"/media/a/%2e%2e/secret", 404, "NOT_FOUND"},
		{"/media/a/..%2fsecret", 404, "NOT_FOUND"},
		{"/metrics", 200, `archive_segment_requests_total{video_id="a"} 1`},
		{"/api/admin/policy", 401, "UNAUTHORIZED"},
	} {
		got := request(h, "GET", tc.path, "", nil)
		if got.Code != tc.status || !strings.Contains(got.Body.String(), tc.want) {
			t.Fatalf("%s: %d %s", tc.path, got.Code, got.Body)
		}
	}
}

func testDatabase(t *testing.T) *sql.DB {
	t.Helper()
	dsn := os.Getenv("CONTROL_TEST_DATABASE_URL")
	if dsn == "" {
		t.Skip("set CONTROL_TEST_DATABASE_URL for PostgreSQL integration")
	}
	db, err := sql.Open("postgres", dsn)
	check(t, err)
	t.Cleanup(func() { db.Close() })
	db.SetMaxOpenConns(1)
	schema := fmt.Sprintf("control_test_%d", time.Now().UnixNano())
	_, err = db.Exec("CREATE SCHEMA " + schema + "; SET search_path TO " + schema)
	check(t, err)
	t.Cleanup(func() { db.Exec("DROP SCHEMA " + schema + " CASCADE") })
	return db
}

func TestPostgresLifecycle(t *testing.T) {
	db := testDatabase(t)
	ctx := context.Background()
	cfg := Config{Origin: t.TempDir(), Web: t.TempDir(), Token: "test", IdleSeconds: 75, Mode: "dynamic"}
	reg := fixture(t, cfg.Origin, "a")
	cluster := &fakeCluster{}
	s, err := New(ctx, db, cluster, cfg)
	check(t, err)
	h := s.Handler(http.NewServeMux())
	post := func(path, token string, data []byte, code int) {
		t.Helper()
		w := request(h, "POST", path, token, data)
		if w.Code != code {
			t.Errorf("%s expected %d got %d: %s", path, code, w.Code, w.Body)
		}
	}
	data, _ := json.Marshal(reg)
	post("/api/videos", "", data, 401)
	post("/api/videos", "test", data, 200)
	reg.Title = "new"
	data, _ = json.Marshal(reg)
	post("/api/videos", "test", data, 409)
	data, _ = json.Marshal(fixture(t, cfg.Origin, "b"))
	post("/api/videos", "test", data, 201)
	const prepare = "/api/videos/a/prepare"
	const retry = "/api/admin/videos/a/retry"
	var wg sync.WaitGroup
	for i := 0; i < 10; i++ {
		wg.Add(1)
		go func() { defer wg.Done(); post(prepare, "", nil, 202) }()
	}
	wg.Wait()
	v := s.lookup("a")
	check(t, s.reconcile(ctx, v))
	if v.op.Generation != 1 || v.op.State != warming || len(cluster.calls) != 1 {
		t.Fatalf("parallel prepare: %+v", v.op)
	}
	deadline := v.op.Deadline
	version := s.version
	// Simulate process restart after resource creation, before first readiness.
	s, err = New(ctx, db, cluster, cfg)
	check(t, err)
	h = s.Handler(http.NewServeMux())
	v = s.lookup("a")
	if !deadline.Equal(v.op.Deadline) || s.version != version || v.op.Generation != 1 {
		t.Fatal("lost operation or policy")
	}
	cluster.ready = 1
	probeStatus := 503
	probeBody := playlist
	s.client.Transport = roundTrip(func(r *http.Request) (*http.Response, error) {
		if r.URL.String() != "http://delivery-a:8080/index.m3u8" {
			t.Fatalf("unexpected probe %s", r.URL)
		}
		return &http.Response{StatusCode: probeStatus, Body: io.NopCloser(strings.NewReader(probeBody))}, nil
	})
	tick := func(want string) {
		t.Helper()
		check(t, s.reconcile(ctx, v))
		if v.op.State != want {
			t.Fatalf("want %s, got %+v", want, v.op)
		}
	}
	tick(warming)
	post(prepare, "", nil, 202)
	probeStatus = 200
	probeBody = "corrupt"
	tick(warming)
	if v.op.Attempts != 1 || !v.op.Deadline.Equal(deadline) {
		t.Fatal("probe consumed attempt or reset deadline")
	}
	probeBody = playlist
	tick(hot)
	if fmt.Sprint(cluster.calls) != "[0 1]" {
		t.Fatalf("Ensure readiness sequence: %v", cluster.calls)
	}
	post(prepare, "", nil, 200)
	post(retry, "", nil, 401)
	post(retry, "test", nil, 409)
	expire := func() { v.op.Activity = time.Now().Add(-time.Hour); v.op.Lease = time.Time{} }
	expire()
	tick(hot) // no fresh scrape
	request(h, "GET", "/metrics", "", nil)
	tick(cooling)
	post(prepare, "", nil, 200)
	expire()
	tick(cooling)
	cluster.onDelete = func() { post(prepare, "", nil, 202) }
	tick(warming)
	cluster.onDelete = nil
	tick(warming)
	v.op.Deadline = time.Now().Add(-time.Second)
	tick(failed)
	post(prepare, "", nil, 503)
	tick(failed)
	post(retry, "test", nil, 202)
	tick(warming)
	cluster.ready = 1
	tick(hot)
	cluster.ready = 0
	tick(warming)
	cluster.ready = 1
	tick(hot)
	expire()
	tick(cooling)
	tick(cold)

	cfg.Mode = "static"
	s, err = New(ctx, db, cluster, cfg)
	check(t, err)
	if s.version <= version {
		t.Fatal("missing policy revision")
	}
	h = s.Handler(http.NewServeMux())
	v = s.lookup("a")
	post(prepare, "", nil, 202)
	tick(warming)
	cluster.ready = 3
	s.client.Transport = roundTrip(func(r *http.Request) (*http.Response, error) {
		return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(playlist))}, nil
	})
	tick(hot)
	if v.desired != 3 || v.ready != 3 {
		t.Fatal("static replica policy")
	}
}
