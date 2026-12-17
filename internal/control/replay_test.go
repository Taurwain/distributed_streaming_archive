package control

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"image"
	"image/jpeg"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

const replay = "replay-0123456789abcdef"

func TestReplayRegistration(t *testing.T) {
	s := &Server{
		cfg:     Config{Origin: t.TempDir(), Token: "test"},
		policy:  policy{MaxVideos: 12},
		catalog: make(map[string]*video),
	}
	h := s.Handler(http.NewServeMux())
	post := func(reg registration, token string, want int) {
		t.Helper()
		data, err := json.Marshal(reg)
		check(t, err)
		got := request(h, "POST", "/api/videos", token, data)
		if got.Code != want {
			t.Fatalf("register %s: got %d want %d", reg.ID, got.Code, want)
		}
	}
	reg := fixture(t, s.cfg.Origin, replay)
	check(t, reg.validate())
	check(t, reg.verify(s.cfg.Origin))
	post(reg, "", 401)
	for _, id := range []string{"d", "replay-1234", replay + "0", "replay-0123456789abcdeg", strings.ToUpper(replay)} {
		post(fixture(t, s.cfg.Origin, id), "test", 400)
	}
	check(t, os.WriteFile(filepath.Join(s.cfg.Origin, replay, "seg000.ts"), []byte("damaged"), 0600))
	post(reg, "test", 400)
	if len(s.catalog) != 0 {
		t.Fatal("invalid replay was published")
	}
	reg = fixture(t, s.cfg.Origin, replay)
	for i := 0; i < 9; i++ {
		id := fmt.Sprintf("replay-%016x", i)
		if !s.hasRoom(id) {
			t.Fatalf("no room for replay %d", i)
		}
		s.catalog[id] = makeVideo(registration{ID: id}, operation{State: cold}, 1)
	}
	post(reg, "test", 409)
	for _, id := range fixtureIDs {
		if !s.hasRoom(id) {
			t.Fatalf("lost reserved slot for %s", id)
		}
		s.catalog[id] = makeVideo(registration{ID: id}, operation{State: cold}, 1)
	}
	post(reg, "test", 409)
}

func TestReplayPoster(t *testing.T) {
	dir, web := t.TempDir(), t.TempDir()
	reg := fixture(t, dir, replay)
	s := &Server{cfg: Config{Origin: dir, Web: web}, catalog: make(map[string]*video)}
	h := s.Handler(http.NewServeMux())
	var img bytes.Buffer
	check(t, jpeg.Encode(&img, image.NewRGBA(image.Rect(0, 0, 4, 4)), nil))
	path := filepath.Join(dir, replay, "poster.jpg")
	url := "/posters/" + replay + ".jpg"
	get := func(url string, want int) []byte {
		t.Helper()
		w := request(h, "GET", url, "", nil)
		if w.Code != want {
			t.Fatalf("%s: got %d want %d", url, w.Code, want)
		}
		if want == 200 && w.Header().Get("Content-Type") != "image/jpeg" {
			t.Fatalf("unexpected MIME type for %s", url)
		}
		return w.Body.Bytes()
	}
	check(t, os.WriteFile(path, img.Bytes(), 0600))
	get(url, 404) // A file alone does not publish an unregistered replay.
	v := makeVideo(reg, operation{State: cold}, 1)
	s.catalog[replay] = v
	if !bytes.Equal(get(url, 200), img.Bytes()) {
		t.Fatal("poster bytes changed")
	}
	if v.op.State != cold || !v.op.Activity.IsZero() {
		t.Fatal("poster request affected playback lifecycle")
	}
	metric := `archive_segment_requests_total{video_id="` + replay + `"} 0`
	if !strings.Contains(request(h, "GET", "/metrics", "", nil).Body.String(), metric) {
		t.Fatal("replay metric missing")
	}
	check(t, os.Mkdir(filepath.Join(web, "posters"), 0700))
	for _, id := range fixtureIDs {
		check(t, os.WriteFile(filepath.Join(web, "posters", id+".jpg"), []byte("static"), 0600))
		if string(get("/posters/"+id+".jpg", 200)) != "static" {
			t.Fatal("fixture poster must use static web directory")
		}
	}
	for _, bad := range []string{
		"/posters/", url + ".jpg", "/posters/" + replay + ".png",
		"/posters/" + replay + "/registration.json", "/posters/..%2fsecret.jpg",
		"/media/" + replay + "/poster.jpg",
	} {
		get(bad, 404)
	}
	check(t, os.WriteFile(path, []byte("<html>wrong content</html>"), 0600))
	get(url, 404)
	check(t, os.Remove(path))
	get(url, 404)
	check(t, os.WriteFile(filepath.Join(dir, "other.jpg"), img.Bytes(), 0600))
	check(t, os.Symlink("../other.jpg", path))
	get(url, 404)
	check(t, os.Remove(path))
	check(t, os.WriteFile(path, img.Bytes(), 0600))
	check(t, os.Rename(filepath.Join(dir, replay), filepath.Join(dir, "other")))
	check(t, os.Symlink("other", filepath.Join(dir, replay)))
	get(url, 404)
}

func TestPostgresReplaySlots(t *testing.T) {
	db := testDatabase(t)
	ctx := context.Background()
	cfg := Config{Origin: t.TempDir(), Web: t.TempDir(), Token: "test", IdleSeconds: 75, Mode: "dynamic"}
	for _, id := range fixtureIDs {
		fixture(t, cfg.Origin, id)
	}
	cluster := &fakeCluster{}
	s, err := New(ctx, db, cluster, cfg)
	check(t, err)
	h := s.Handler(http.NewServeMux())
	for i := 0; i < 10; i++ {
		reg := fixture(t, cfg.Origin, fmt.Sprintf("replay-%016x", i))
		data, err := json.Marshal(reg)
		check(t, err)
		w := request(h, "POST", "/api/videos", "test", data)
		if i == 9 {
			if w.Code != 409 {
				t.Fatalf("expected full catalog, got %d", w.Code)
			}
			break
		}
		if w.Code != 201 || request(h, "POST", "/api/videos", "test", data).Code != 200 {
			t.Fatalf("unexpected registration response for %s: %s", reg.ID, w.Body)
		}
	}
	var wg sync.WaitGroup
	for _, v := range s.videos() {
		wg.Add(1)
		go func() {
			defer wg.Done()
			w := request(h, "POST", "/api/videos/"+v.reg.ID+"/prepare", "", nil)
			if w.Code != 202 && (w.Code != 503 || !strings.Contains(w.Body.String(), "ACTIVE_LIMIT")) {
				t.Errorf("unexpected admission response: %s", w.Body)
			}
		}()
	}
	wg.Wait()
	s, err = New(ctx, db, cluster, cfg)
	check(t, err)
	h = s.Handler(http.NewServeMux())
	var active, waiting []*video
	for _, v := range s.videos() {
		switch v.op.State {
		case warming:
			active = append(active, v)
		case cold:
			waiting = append(waiting, v)
		}
	}
	if len(active) != 3 || len(waiting) != 9 {
		t.Fatalf("after restart: %d active, %d waiting", len(active), len(waiting))
	}
	path := "/api/videos/" + waiting[0].reg.ID + "/prepare"
	active[0].op.Deadline = time.Now().Add(-time.Second)
	check(t, s.reconcile(ctx, active[0]))
	if request(h, "POST", path, "", nil).Code != 503 {
		t.Fatal("released slot before deleting failed deployment")
	}
	check(t, s.reconcile(ctx, active[0]))
	if request(h, "POST", path, "", nil).Code != 202 {
		t.Fatal("failed to reuse cleaned slot")
	}
}

func TestActiveBudget(t *testing.T) {
	for _, op := range []operation{{State: warming}, {State: hot}, {State: cooling}, {State: failed, Deleting: true}} {
		if !op.needsSlot() {
			t.Errorf("missing reservation for %+v", op)
		}
	}
	for _, op := range []operation{{State: cold}, {State: failed}} {
		if op.needsSlot() {
			t.Errorf("unused reservation for %+v", op)
		}
	}
	s := &Server{slots: make(chan struct{}, 3), cfg: Config{Token: "test"}}
	var wg sync.WaitGroup
	admitted := make(chan bool, 12)
	for i := 0; i < 12; i++ {
		wg.Add(1)
		go func() { defer wg.Done(); admitted <- s.reserveSlot() }()
	}
	wg.Wait()
	close(admitted)
	total := 0
	for ok := range admitted {
		if ok {
			total++
		}
	}
	if total != 3 {
		t.Fatalf("got %d reservations, want 3", total)
	}

	v := makeVideo(registration{ID: replay}, operation{State: cold}, 1)
	s.catalog = map[string]*video{replay: v}
	h := s.Handler(http.NewServeMux())
	for _, path := range []string{"/api/videos/" + replay + "/prepare", "/api/admin/videos/" + replay + "/retry"} {
		w := request(h, "POST", path, "test", nil)
		if w.Code != 503 || !strings.Contains(w.Body.String(), "ACTIVE_LIMIT") || w.Header().Get("Retry-After") == "" || v.op.State != cold {
			t.Fatalf("%s bypassed budget: %d %s", path, w.Code, w.Body)
		}
	}
	// A rejected database write must not consume the last slot.
	<-s.slots
	db, err := sql.Open("postgres", "")
	check(t, err)
	check(t, db.Close())
	s.db = db
	if err := s.demand(context.Background(), v, false); err == nil || len(s.slots) != 2 || v.op.State != cold {
		t.Fatalf("failed write leaked a slot: %v", err)
	}
}
