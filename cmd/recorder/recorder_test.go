package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

const sample = "#EXTM3U\n#EXT-X-PLAYLIST-TYPE:VOD\n#EXTINF:2.000000,\nseg000.ts\n#EXT-X-ENDLIST\n"

func put(t *testing.T, path, data string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(data), 0600); err != nil {
		t.Fatal(err)
	}
}

func TestPlaylist(t *testing.T) {
	names, seconds, err := playlist([]byte(sample))
	if err != nil || seconds != 2 || len(names) != 2 {
		t.Fatalf("invalid result %v %d %v", names, seconds, err)
	}
	for from, to := range map[string]string{
		"VOD": "EVENT", "#EXT-X-ENDLIST": "", "seg000.ts": "../evil.ts",
		"#EXTINF": "#EXT-X-KEY:URI=\"local.key\"\n#EXTINF", "2.000000": "NaN",
		"seg000": "seg001", "seg000.ts\n": "", "#EXTINF:2.000000,\n": "",
	} {
		if _, _, err := playlist([]byte(strings.Replace(sample, from, to, 1))); err == nil {
			t.Errorf("accepted replacement %q -> %q", from, to)
		}
	}
}

func TestBoundaries(t *testing.T) {
	const cfg = `{"current-context":"k3d-vlass","clusters":[{"cluster":{"server":"https://127.0.0.1:16443"}}],"users":[{"user":{}}]}`
	if err := checkConfig([]byte(cfg)); err != nil {
		t.Fatal(err)
	}
	for _, change := range [][2]string{
		{"16443", "6443"}, {"k3d-vlass", "wrong"},
		{`"server":`, `"proxy-url":"http://127.0.0.1:1","server":`},
		{`"server":`, `"insecure-skip-tls-verify":true,"server":`},
		{`"user":{}`, `"user":{"exec":{}}`},
		{`"user":{}`, `"user":{"auth-provider":{}}`},
	} {
		if checkConfig([]byte(strings.Replace(cfg, change[0], change[1], 1))) == nil {
			t.Errorf("unsafe config %v", change)
		}
	}
	for _, path := range []string{"live", "live-srt", "optical", ""} {
		t.Setenv("MTX_PATH", path)
		if run(t.Context(), []string{"hook"}) == nil {
			t.Errorf("accepted %q", path)
		}
	}
	state := t.TempDir()
	path := filepath.Join(state, "incoming", "session", "20261217-160145-224818_+0700.mp4")
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		t.Fatal(err)
	}
	put(t, path, "data")
	if _, err := sessionFile(state, path); err != nil {
		t.Fatal(err)
	}
	if _, err := sessionFile(state, filepath.Join(state, filepath.Base(path))); err == nil {
		t.Fatal("escaped session folder")
	}
	key := filepath.Join(state, "db.env")
	put(t, key, "password=dummy\ntoken=demo\n")
	if got, err := token(key); err != nil || got != "demo" {
		t.Fatalf("read key: %v", err)
	}
	if err := os.Chmod(key, 0644); err != nil {
		t.Fatal(err)
	}
	if _, err := token(key); err == nil {
		t.Fatal("accepted public key file")
	}
}

func TestAtomicUpload(t *testing.T) {
	dir, origin := t.TempDir(), t.TempDir()
	put(t, filepath.Join(dir, "index.m3u8"), sample)
	put(t, filepath.Join(dir, "seg000.ts"), "video")
	put(t, filepath.Join(dir, "poster.jpg"), "poster")
	sha := strings.Repeat("a", 64)
	b, err := describe(dir, sha, true)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := describe(dir, sha[:16]+strings.Repeat("b", 48), false); err == nil {
		t.Fatal("accepted hash prefix collision")
	}
	uploads, deletes := 0, 0
	// Exercise the actual remote shell and tar stream in a temporary local
	// directory. No kubectl executable or cluster is used by this test.
	k := func(ctx context.Context, in io.Reader, args ...string) (string, error) {
		switch args[0] {
		case "create":
			spec, _ := io.ReadAll(in)
			if !strings.Contains(string(spec), "claimName: origin") || !strings.Contains(string(spec), "namespace: archive") {
				t.Fatal("bad seed pod")
			}
			return "pod/recorder-test", nil
		case "delete":
			if args[1] != "pod/recorder-test" {
				t.Fatal("incorrect cleanup")
			}
			deletes++
		case "wait":
		case "exec":
			if in != nil {
				uploads++
			}
			cmdline := args[len(args)-4:]
			body, ok := strings.CutPrefix(cmdline[0], "\ncd /origin\n")
			if !ok {
				t.Fatal("unexpected staging directory")
			}
			cmd := exec.CommandContext(ctx, "sh", "-ec", body, cmdline[1], cmdline[2], cmdline[3])
			cmd.Dir = origin
			cmd.Stdin = in
			data, err := cmd.CombinedOutput()
			if err != nil {
				return "", fmt.Errorf("%w: %s", err, data)
			}
			return strings.TrimSpace(string(data)), nil
		default:
			t.Fatal("unexpected command")
		}
		return "", nil
	}
	// A damaged transfer must not expose a partial directory.
	put(t, filepath.Join(dir, "seg000.ts"), "bad!!")
	if _, err := describe(dir, sha, false); err == nil {
		t.Fatal("accepted corrupt local retry")
	}
	if err := upload(t.Context(), k, b); err == nil {
		t.Fatal("published corrupt segment")
	}
	if items, err := os.ReadDir(origin); err != nil || len(items) != 0 {
		t.Fatal("staging directory leaked")
	}
	put(t, filepath.Join(dir, "seg000.ts"), "video")
	for range 2 {
		if err := upload(t.Context(), k, b); err != nil {
			t.Fatal(err)
		}
	}
	if uploads != 2 {
		t.Fatal("existing VOD was uploaded again")
	}
	where := filepath.Join(origin, b.reg.ID, "poster.jpg")
	put(t, where, "different")
	if err := upload(t.Context(), k, b); err == nil {
		t.Fatal("accepted corrupt remote poster")
	}
	if v, _ := os.ReadFile(where); string(v) != "different" {
		t.Fatal("overwrote immutable origin")
	}
	if deletes != 4 {
		t.Fatalf("pod cleanup count %d", deletes)
	}
}

func TestCatalog(t *testing.T) {
	id := "replay-0123456789abcdef"
	for _, tc := range []struct {
		code      int
		state     string
		write, ok bool
	}{
		{201, "COLD", true, true}, {200, "HOT", true, true}, {200, "COLD", false, true},
		{200, "HOT", false, true}, {200, "WARMING", false, true}, {201, "HOT", true, false}, {409, "COLD", true, false}, {307, "COLD", true, false},
	} {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if tc.write {
				if r.Method != "POST" || r.URL.Path != "/api/videos" || r.Header.Get("Authorization") != "Bearer test" {
					t.Error("wrong registration request")
				}
			} else if r.Method != "GET" || r.URL.Path != "/api/videos/"+id+"/status" || r.Header.Get("Authorization") != "" {
				t.Error("wrong status request")
			}
			if tc.code == 307 {
				w.Header().Set("Location", "/unexpected")
			}
			w.WriteHeader(tc.code)
			json.NewEncoder(w).Encode(card{ID: id, State: tc.state, Duration: 20})
		}))
		client := controlClient()
		client.Transport.(*http.Transport).DialContext = func(ctx context.Context, network, addr string) (net.Conn, error) {
			if addr != "127.0.0.1:18080" {
				return nil, fmt.Errorf("wrong target %s", addr)
			}
			return (&net.Dialer{}).DialContext(ctx, network, srv.Listener.Addr().String())
		}
		var body []byte
		if tc.write {
			body = []byte("{}")
		}
		_, err := catalog(t.Context(), client, id, "test", body)
		srv.Close()
		if (err == nil) != tc.ok {
			t.Fatalf("case %+v: %v", tc, err)
		}
	}
}

func TestPilot(t *testing.T) {
	path := os.Getenv("RECORDER_TEST_MP4")
	if path == "" {
		t.Skip("set RECORDER_TEST_MP4 to the absolute path of the 20-second pilot")
	}
	dir := t.TempDir()
	b, err := prepare(t.Context(), dir, path)
	if err != nil {
		t.Fatal(err)
	}
	if b.reg.Duration != 20 || len(b.reg.Files) != 11 || !replayID.MatchString(b.reg.ID) {
		t.Fatalf("unexpected pilot: %+v", b.reg)
	}
	t.Setenv("PATH", dir) // A verified retry needs neither FFmpeg nor FFprobe.
	again, err := prepare(t.Context(), dir, path)
	if err != nil || string(again.metadata) != string(b.metadata) {
		t.Fatalf("retry: %v", err)
	}
}
