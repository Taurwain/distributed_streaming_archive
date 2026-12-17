package demoload

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestBounds(t *testing.T) {
	m := http.NewServeMux()
	Register(m)
	for _, x := range []struct {
		body, origin string
		code         int
	}{
		{`{"viewers":0}`, "", 200},
		{`{"viewers":0,"id":"c"}`, "", 200},
		{`{"viewers":1}`, "", 400},
		{`{"viewers":61,"id":"b"}`, "", 400},
		{`{"id":"../x","viewers":1}`, "", 400},
		{`{"id":"replay-1234567890abcdef","viewers":1}`, "", 400},
		{`{"id":"replay-1234567890abcdef","viewers":0}`, "", 400},
		{`{"viewers":0}`, "https://other.invalid", 403},
	} {
		w := httptest.NewRecorder()
		r := httptest.NewRequest("POST", "/api/demo/load", strings.NewReader(x.body))
		r.Header.Set("Content-Type", "application/json")
		r.Header.Set("Origin", x.origin)
		m.ServeHTTP(w, r)
		if w.Code != x.code {
			t.Fatal(w.Code, x)
		}
	}
}
