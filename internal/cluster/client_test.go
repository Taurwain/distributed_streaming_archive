package cluster

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"testing"
)

const (
	depA = deployments + "/delivery-a"
	svcA = services + "/delivery-a"
	hpaA = autoscalers + "/delivery-a"
)

// Store the JSON as received on the wire, including changes made by a
// simulated HPA independently of the client.
type fakeAPI struct {
	mu      sync.Mutex
	objects map[string]map[string]any
	writes  []string
	fail    string
}

func (a *fakeAPI) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if r.Header.Get("Authorization") != "Bearer test" {
		http.Error(w, "missing token", 401)
		return
	}
	path := r.URL.Path
	key := r.Method + " " + path
	if a.fail == key {
		w.WriteHeader(403)
		return
	}
	existing := a.objects[path]
	if r.Method != "GET" {
		a.writes = append(a.writes, key)
	}
	if r.Method != "POST" && existing == nil {
		w.WriteHeader(404)
		return
	}
	switch r.Method {
	case "GET":
		json.NewEncoder(w).Encode(existing)
	case "DELETE":
		delete(a.objects, path)
		w.WriteHeader(200)
	case "POST", "PATCH":
		var body map[string]any
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			http.Error(w, err.Error(), 400)
			return
		}
		if r.Method == "PATCH" {
			if r.Header.Get("Content-Type") != "application/merge-patch+json" {
				w.WriteHeader(415)
				return
			}
			existing["spec"].(map[string]any)["replicas"] = body["spec"].(map[string]any)["replicas"]
			return
		}
		meta := body["metadata"].(map[string]any)
		if meta["namespace"] != "archive" {
			w.WriteHeader(400)
			return
		}
		path += "/" + meta["name"].(string)
		if a.objects[path] != nil {
			w.WriteHeader(409)
			fmt.Fprint(w, `{"reason":"AlreadyExists"}`)
			return
		}
		a.objects[path] = body
		w.WriteHeader(201)
	default:
		w.WriteHeader(405)
	}
}

func testClient(t *testing.T) (*Client, *fakeAPI) {
	t.Helper()
	a := &fakeAPI{objects: make(map[string]map[string]any)}
	s := httptest.NewTLSServer(a)
	t.Cleanup(s.Close)
	path := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(path, []byte("test\n"), 0600); err != nil {
		t.Fatal(err)
	}
	return &Client{http: s.Client(), baseURL: s.URL, tokenFile: path, config: config{image: "archive-delivery:demo", rps: "5", window: 20}}, a
}

func (a *fakeAPI) expect(t *testing.T, want ...string) {
	t.Helper()
	a.mu.Lock()
	defer a.mu.Unlock()
	if !reflect.DeepEqual(a.writes, want) {
		t.Fatalf("writes %v want %v", a.writes, want)
	}
	a.writes = nil
}

func (a *fakeAPI) scale(desired, ready int) {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.objects[depA]["spec"].(map[string]any)["replicas"] = desired
	a.objects[depA]["status"] = object{"readyReplicas": ready}
}

func TestEnsureAfterReady(t *testing.T) {
	c, a := testClient(t)
	ctx := t.Context()
	status := func(d, r int) {
		t.Helper()
		desired, ready, err := c.Status(ctx, "a")
		if err != nil || desired != d || ready != r {
			t.Fatalf("Status = %d, %d, %v want %d, %d", desired, ready, err, d, r)
		}
	}
	ensure := func() {
		t.Helper()
		if err := c.Ensure(ctx, "a", "dynamic"); err != nil {
			t.Fatal(err)
		}
	}
	status(0, 0)
	ensure()
	a.expect(t, "POST "+services, "POST "+deployments)
	status(1, 0)
	ensure()
	a.expect(t)
	a.scale(1, 1)
	status(1, 1)
	ensure()
	a.expect(t, "POST "+autoscalers)
	a.mu.Lock()
	hpa := a.objects[hpaA]
	a.mu.Unlock()
	var want map[string]any
	err := json.Unmarshal([]byte(`{
	"scaleTargetRef":{"apiVersion":"apps/v1","kind":"Deployment","name":"delivery-a"},
	"minReplicas":1,"maxReplicas":3,
	"metrics":[{"type":"Object","object":{
	  "describedObject":{"apiVersion":"v1","kind":"Service","name":"delivery-a"},
	  "metric":{"name":"archive_segment_rps"},
	  "target":{"type":"AverageValue","averageValue":"5"}}}],
	"behavior":{"scaleDown":{"stabilizationWindowSeconds":20}}}`), &want)
	if err != nil || hpa["apiVersion"] != "autoscaling/v2" || hpa["kind"] != "HorizontalPodAutoscaler" || !reflect.DeepEqual(hpa["spec"], want) {
		t.Fatalf("HPA = %#v", hpa)
	}
	// Simulate an HPA update and temporary loss of readiness. Neither should
	// cause a replica write or a second HPA.
	a.scale(3, 2)
	ensure()
	status(3, 2)
	a.scale(3, 0)
	ensure()
	a.expect(t)
	if err := c.Delete(ctx, "a"); err != nil {
		t.Fatal(err)
	}
	a.expect(t, "DELETE "+hpaA, "DELETE "+depA, "DELETE "+svcA)
	status(0, 0)
	if err := c.Delete(ctx, "a"); err != nil {
		t.Fatal(err)
	}
}

func TestStaticAndOwnershipTransfer(t *testing.T) {
	c, a := testClient(t)
	ctx := t.Context()
	for _, mode := range []string{"static", "static"} {
		if err := c.Ensure(ctx, "a", mode); err != nil {
			t.Fatal(err)
		}
	}
	a.expect(t, "POST "+services, "POST "+deployments)
	if d, r, err := c.Status(ctx, "a"); err != nil || d != 3 || r != 0 {
		t.Fatalf("static = %d %d %v", d, r, err)
	}
	a.scale(3, 3)
	if err := c.Ensure(ctx, "a", "dynamic"); err != nil {
		t.Fatal(err)
	}
	a.expect(t, "POST "+autoscalers)
	a.scale(2, 2)
	if err := c.Ensure(ctx, "a", "static"); err != nil {
		t.Fatal(err)
	}
	a.expect(t, "DELETE "+hpaA, "PATCH "+depA)
	if d, r, err := c.Status(ctx, "a"); err != nil || d != 3 || r != 2 {
		t.Fatalf("transfer = %d %d %v", d, r, err)
	}
}

func TestPodContract(t *testing.T) {
	c, _ := testClient(t)
	c.image = "test-image"
	spec := c.deployment("b", "dynamic")["spec"].(object)
	template := spec["template"].(object)
	selector := service("b")["spec"].(object)["selector"]
	if !reflect.DeepEqual(template["metadata"].(object)["labels"], selector) || reflect.DeepEqual(selector, labels("a")) {
		t.Fatal("service selector does not isolate videos")
	}
	pod := template["spec"].(object)
	volumes := pod["volumes"].([]object)
	pvc := volumes[0]["persistentVolumeClaim"].(object)
	if pvc["claimName"] != "origin" || pvc["readOnly"] != true || volumes[1]["emptyDir"] == nil || pod["automountServiceAccountToken"] != false {
		t.Fatalf("unsafe pod: %#v", pod)
	}
	container := pod["containers"].([]object)[0]
	if container["image"] != "test-image" || container["imagePullPolicy"] != "Never" || container["env"].([]object)[0]["value"] != "b" || container["volumeMounts"].([]object)[0]["readOnly"] != true {
		t.Fatal("bad delivery container")
	}
	for k, path := range map[string]string{"readinessProbe": "/readyz", "livenessProbe": "/healthz"} {
		get := container[k].(object)["httpGet"].(object)
		if get["path"] != path || get["port"] != 8080 {
			t.Fatalf("bad %s: %v", k, get)
		}
	}
}

func TestFailures(t *testing.T) {
	c, a := testClient(t)
	ctx := t.Context()
	for _, id := range []string{"", "../b", "a/b", "a?", "-a", strings.Repeat("a", 55)} {
		if c.Ensure(ctx, id, "dynamic") == nil || c.Delete(ctx, id) == nil {
			t.Fatalf("unsafe id %q", id)
		}
		if _, _, err := c.Status(ctx, id); err == nil {
			t.Fatalf("unsafe status id %q", id)
		}
	}
	if c.Ensure(ctx, "a", "bad") == nil {
		t.Fatal("unexpected mode accepted")
	}
	a.fail = "GET " + depA
	if _, _, err := c.Status(ctx, "a"); err == nil {
		t.Fatal("forbidden status reported as absent")
	}
	if c.Ensure(ctx, "a", "dynamic") == nil {
		t.Fatal("forbidden deployment ignored")
	}
	a.mu.Lock()
	a.fail = "DELETE " + hpaA
	a.mu.Unlock()
	if c.Delete(ctx, "a") == nil {
		t.Fatal("continued after HPA error")
	}
	a.expect(t)
}

func TestSettings(t *testing.T) {
	for _, k := range []string{"HPA_RPS", "HPA_WINDOW", "DELIVERY_IMAGE"} {
		t.Setenv(k, "")
	}
	if cfg, err := settings(); err != nil || cfg != (config{image: "archive-delivery:demo", rps: "5", window: 20}) {
		t.Fatalf("defaults: %v %v", cfg, err)
	}
	t.Setenv("HPA_RPS", "2.5")
	t.Setenv("HPA_WINDOW", "0")
	t.Setenv("DELIVERY_IMAGE", "demo:v2")
	if cfg, err := settings(); err != nil || cfg != (config{image: "demo:v2", rps: "2.5", window: 0}) {
		t.Fatalf("config: %v %v", cfg, err)
	}
	t.Setenv("HPA_RPS", "0")
	if _, err := settings(); err == nil {
		t.Fatal("zero target accepted")
	}
	t.Setenv("HPA_RPS", "1")
	t.Setenv("HPA_WINDOW", "3601")
	if _, err := settings(); err == nil {
		t.Fatal("invalid window accepted")
	}
}
