package main

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

const sample = "#EXTM3U\n#EXTINF:2,\nseg000.ts\n#EXT-X-ENDLIST\n"

func write(t *testing.T, path string, data []byte) {
	t.Helper()
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
}

func fixture(t *testing.T, manifest string, edit func(*registration)) string {
	t.Helper()
	root := t.TempDir()
	path := filepath.Join(root, "a")
	if err := os.Mkdir(path, 0700); err != nil {
		t.Fatal(err)
	}
	reg := registration{ID: "a", Origin: "origin://a"}
	for _, f := range []struct{ name, body string }{{playlist, manifest}, {"seg000.ts", "segment"}} {
		write(t, filepath.Join(path, f.name), []byte(f.body))
		reg.Files = append(reg.Files, asset{Path: f.name, Size: int64(len(f.body)), SHA: fmt.Sprintf("%x", sha256.Sum256([]byte(f.body)))})
	}
	if edit != nil {
		edit(&reg)
	}
	info, err := json.Marshal(reg)
	if err != nil {
		t.Fatal(err)
	}
	write(t, filepath.Join(path, "registration.json"), info)
	return root
}

func TestDelivery(t *testing.T) {
	d := new(delivery)
	request := func(method, path, byteRange string, code int) *httptest.ResponseRecorder {
		t.Helper()
		w := httptest.NewRecorder()
		r := httptest.NewRequest(method, path, nil)
		if byteRange != "" {
			r.Header.Set("Range", byteRange)
		}
		d.ServeHTTP(w, r)
		if w.Code != code {
			t.Fatalf("%s %s: got %d want %d", method, path, w.Code, code)
		}
		return w
	}
	request("GET", "/healthz", "", 200)
	request("GET", "/readyz", "", 503)
	request("GET", "/index.m3u8", "", 503)
	request("GET", "/seg000.ts", "", 503)
	origin, dir := fixture(t, sample, nil), t.TempDir()
	c, err := warm(origin, "a", dir)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.RemoveAll(origin); err != nil {
		t.Fatal(err)
	}
	d.active.Store(c)
	request("GET", "/readyz", "", 200)
	list := request("GET", "/index.m3u8", "", 200)
	if list.Body.String() != sample || list.Header().Get("Content-Type") != "application/vnd.apple.mpegurl" {
		t.Fatal("playlist response")
	}
	seg := request("GET", "/seg000.ts", "", 200)
	if seg.Body.String() != "segment" || seg.Header().Get("Content-Type") != "video/mp2t" {
		t.Fatal("segment response")
	}
	if request("GET", "/seg000.ts", "bytes=1-3", 206).Body.String() != "egm" {
		t.Fatal("wrong range")
	}
	request("GET", "/seg000.ts", "bytes=99-100", 416)
	request("HEAD", "/seg000.ts", "", 200)
	request("POST", "/seg000.ts", "", 405)
	for _, path := range []string{"/", "/registration.json", "/../seg000.ts", "/seg001.ts", "/%2e%2e%2findex.m3u8", "/a/seg000.ts"} {
		request("GET", path, "", 404)
	}
	m := request("GET", "/metrics", "", 200).Body.String()
	if !strings.Contains(m, "delivery_segments_total 2\n") || !strings.Contains(m, fmt.Sprintf("delivery_bytes_total %d\n", len(sample)+10)) {
		t.Fatalf("metrics %q", m)
	}
	d.draining.Store(true)
	request("GET", "/readyz", "", 503)
	request("GET", "/healthz", "", 200)
	if request("GET", "/seg000.ts", "", 200).Body.String() != "segment" {
		t.Fatal("late request lost while withdrawing from the Service")
	}
	request("GET", "/index.m3u8", "", 200)
	d.draining.Store(false)
	if err := os.Remove(filepath.Join(dir, "seg000.ts")); err != nil {
		t.Fatal(err)
	}
	request("GET", "/seg000.ts", "", 503)
	request("GET", "/readyz", "", 503)
	request("GET", "/healthz", "", 503)
}

func TestBadOriginNeverReady(t *testing.T) {
	for name, edit := range map[string]func(*registration){
		"id":           func(r *registration) { r.ID = "b" },
		"uri":          func(r *registration) { r.Origin = "origin://c" },
		"sha":          func(r *registration) { r.Files[1].SHA = strings.Repeat("0", 64) },
		"playlist sha": func(r *registration) { r.Files[0].SHA = strings.Repeat("0", 64) },
		"size":         func(r *registration) { r.Files[1].Size++ },
		"duplicate":    func(r *registration) { r.Files = append(r.Files, r.Files[1]) },
		"path":         func(r *registration) { r.Files[1].Path = "../seg000.ts" },
		"no playlist":  func(r *registration) { r.Files = r.Files[1:] },
	} {
		t.Run(name, func(t *testing.T) {
			if c, err := warm(fixture(t, sample, edit), "a", t.TempDir()); err == nil || c != nil {
				t.Fatal("accepted invalid registration")
			}
		})
	}
	for _, s := range []string{"../seg000.ts", "https://invalid/seg000.ts", "seg001.ts", "seg000.ts\nseg000.ts", "#EXT-X-KEY:URI=\"key\"\nseg000.ts", ""} {
		if c, err := warm(fixture(t, strings.Replace(sample, "seg000.ts", s, 1), nil), "a", t.TempDir()); err == nil || c != nil {
			t.Errorf("accepted reference %q", s)
		}
	}
	root := fixture(t, sample, nil)
	path := filepath.Join(root, "a", "seg000.ts")
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	target := filepath.Join(root, "outside")
	write(t, target, []byte("segment"))
	if err := os.Symlink(target, path); err != nil {
		t.Fatal(err)
	}
	if _, err := warm(root, "a", t.TempDir()); err == nil {
		t.Fatal("symlink escaped origin")
	}
}

// DELIVERY_FIXTURES="$PWD/.local/fixtures" go test -v ./cmd/delivery -run TestPlayback
func TestPlayback(t *testing.T) {
	root := os.Getenv("DELIVERY_FIXTURES")
	if root == "" {
		t.Skip("set DELIVERY_FIXTURES to decode the three local HLS recordings")
	}
	for _, id := range []string{"a", "b", "c"} {
		t.Run(id, func(t *testing.T) {
			c, err := warm(root, id, t.TempDir())
			if err != nil {
				t.Fatal(err)
			}
			d := new(delivery)
			d.active.Store(c)
			s := httptest.NewServer(d)
			defer s.Close()
			cmd := exec.CommandContext(t.Context(), "ffmpeg", "-v", "error", "-xerror", "-nostdin", "-progress", "pipe:1", "-i", s.URL+"/index.m3u8", "-f", "null", "-")
			out, err := cmd.CombinedOutput()
			if err != nil || !strings.Contains(string(out), "frame=1800\n") || d.segments.Load() != 30 {
				t.Fatalf("decode: %v, segments=%d, %s", err, d.segments.Load(), out)
			}
			t.Logf("frames=1800 segments=%d media_bytes=%d", d.segments.Load(), d.bytes.Load())
		})
	}
}
