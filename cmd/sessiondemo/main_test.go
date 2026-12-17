package main

import (
	"net/http/httptest"
	"testing"
	"time"
)

func TestSession(t *testing.T) {
	done := make(chan struct{})
	d := &demo{last: status{State: "idle"}, publish: func() (string, error) { <-done; return "replay-0000111122223333", nil }}
	local := "http://127.0.0.1:18080"
	check := func(method, origin, host, header string, expected int) {
		t.Helper()
		w := httptest.NewRecorder()
		r := httptest.NewRequest(method, "http://"+host+"/session", nil)
		r.Header.Set("Origin", origin)
		r.Header.Set("X-Archive-Demo", header)
		d.ServeHTTP(w, r)
		if w.Code != expected {
			t.Fatalf("%s %s: %d != %d", method, origin, w.Code, expected)
		}
	}
	check("POST", "", addr, "record", 403)
	check("POST", "http://example.org", addr, "record", 403)
	check("POST", local, "unrelated.test", "record", 404)
	check("POST", local, addr, "", 400)
	check("OPTIONS", local, addr, "", 204)
	check("GET", local, addr, "", 200)
	check("POST", local, addr, "record", 202)
	check("POST", local, addr, "record", 409)
	close(done)
	for i := 0; i < 100; i++ {
		d.mu.Lock()
		v := d.last
		d.mu.Unlock()
		if v.State == "ready" && v.ID == "replay-0000111122223333" {
			return
		}
		time.Sleep(2 * time.Millisecond)
	}
	t.Fatal("no receipt")
}

func TestReceipt(t *testing.T) {
	const id = "replay-0000111122223333"
	for suffix, valid := range map[string]bool{
		"COLD 20s": true, "WARMING 19s": true, "HOT 20s": true, "COLD 11s": false,
		"ERROR 20s": false, "COLD 22": false, "COLD 23s": false, "COLD 20s extra": false,
	} {
		got, err := parseReceipt([]byte(id + " " + suffix + "\n"))
		if (err == nil) != valid || (valid && got != id) {
			t.Errorf("wrong result for %q: %v %v", suffix, got, err)
		}
	}
}
