// Package cluster manages one delivery workload per video in namespace archive.
package cluster

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"regexp"
	"strconv"
	"strings"
	"time"
)

const (
	account     = "/var/run/secrets/kubernetes.io/serviceaccount/"
	services    = "/api/v1/namespaces/archive/services"
	deployments = "/apis/apps/v1/namespaces/archive/deployments"
	autoscalers = "/apis/autoscaling/v2/namespaces/archive/horizontalpodautoscalers"
)

var validID = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,52}[a-z0-9])?$`)

type Client struct {
	baseURL, tokenFile string
	http               *http.Client
	config
}

type config struct {
	image, rps string
	window     int
}

func env(key, fallback string) string {
	if s := os.Getenv(key); s != "" {
		return s
	}
	return fallback
}

func settings() (config, error) {
	window, err := strconv.Atoi(env("HPA_WINDOW", "20"))
	if err != nil || window < 0 || window > 3600 {
		return config{}, errors.New("HPA_WINDOW must be 0..3600 seconds")
	}
	rps := env("HPA_RPS", "5")
	if !regexp.MustCompile(`^[0-9]+(\.[0-9]{1,3})?$`).MatchString(rps) || strings.Trim(rps, "0.") == "" {
		return config{}, errors.New("HPA_RPS must be a positive number with up to 3 decimal places")
	}
	return config{image: env("DELIVERY_IMAGE", "archive-delivery:demo"), rps: rps, window: window}, nil
}

// New uses the CA and rotating service account credentials mounted by Kubernetes.
func New() (*Client, error) {
	cfg, err := settings()
	if err != nil {
		return nil, err
	}
	ca, err := os.ReadFile(account + "ca.crt")
	if err != nil {
		return nil, err
	}
	roots := x509.NewCertPool()
	if !roots.AppendCertsFromPEM(ca) {
		return nil, errors.New("invalid Kubernetes CA")
	}
	host := env("KUBERNETES_SERVICE_HOST", "kubernetes.default.svc")
	port := env("KUBERNETES_SERVICE_PORT_HTTPS", env("KUBERNETES_SERVICE_PORT", "443"))
	return &Client{
		config: cfg, baseURL: "https://" + net.JoinHostPort(host, port), tokenFile: account + "token",
		http: &http.Client{
			Timeout:       5 * time.Second,
			Transport:     &http.Transport{TLSClientConfig: &tls.Config{RootCAs: roots, MinVersion: tls.VersionTLS12}, IdleConnTimeout: 60 * time.Second},
			CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
		},
	}, nil
}

type object map[string]any

// request reports absence only for GET/DELETE 404. Forbidden, timeouts and
// malformed responses must never be treated as an empty cluster.
func (c *Client) request(ctx context.Context, method, path string, body object, out any) (bool, error) {
	var buf bytes.Buffer
	if body != nil {
		if err := json.NewEncoder(&buf).Encode(body); err != nil {
			return false, err
		}
	}
	req, err := http.NewRequestWithContext(ctx, method, c.baseURL+path, &buf)
	if err != nil {
		return false, err
	}
	token, err := os.ReadFile(c.tokenFile)
	if err != nil {
		return false, err
	}
	req.Header.Set("Authorization", "Bearer "+strings.TrimSpace(string(token)))
	req.Header.Set("Accept", "application/json")
	if method == http.MethodPatch {
		req.Header.Set("Content-Type", "application/merge-patch+json")
	} else if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return false, err
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	if err != nil {
		return false, err
	}
	if resp.StatusCode == 404 && (method == "GET" || method == "DELETE") {
		return false, nil
	}
	if resp.StatusCode == 409 && method == "POST" {
		var status struct{ Reason string }
		if json.Unmarshal(data, &status) == nil && status.Reason == "AlreadyExists" {
			return true, nil
		}
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		var status struct{ Message string }
		_ = json.Unmarshal(data, &status)
		return false, fmt.Errorf("Kubernetes %s %s: %s %.512s", method, path, resp.Status, status.Message)
	}
	if out != nil {
		if err := json.Unmarshal(data, out); err != nil {
			return false, fmt.Errorf("decode %s: %w", path, err)
		}
	}
	return true, nil
}

type deploymentState struct {
	Metadata struct{ DeletionTimestamp *string }
	Spec     struct{ Replicas int }
	Status   struct{ ReadyReplicas int }
}

func (c *Client) Status(ctx context.Context, id string) (desired, ready int, err error) {
	if !validID.MatchString(id) {
		return 0, 0, errors.New("invalid video ID")
	}
	var dep deploymentState
	found, err := c.request(ctx, "GET", deployments+"/delivery-"+id, nil, &dep)
	if err != nil || !found {
		return 0, 0, err
	}
	return dep.Spec.Replicas, dep.Status.ReadyReplicas, nil
}

func (c *Client) createIfAbsent(ctx context.Context, collection, name string, resource object) error {
	found, err := c.request(ctx, "GET", collection+"/"+name, nil, nil)
	if err != nil || found {
		return err
	}
	_, err = c.request(ctx, "POST", collection, resource, nil)
	return err
}

// Ensure is called throughout WARMING and HOT. Dynamic replicas are written
// exactly once at creation. A later pass may attach the HPA after readiness.
func (c *Client) Ensure(ctx context.Context, id, mode string) error {
	if !validID.MatchString(id) {
		return errors.New("invalid video ID")
	}
	if mode != "dynamic" && mode != "static" {
		return errors.New("invalid mode")
	}
	name := "delivery-" + id
	var dep deploymentState
	found, err := c.request(ctx, "GET", deployments+"/"+name, nil, &dep)
	if err != nil {
		return err
	}
	if dep.Metadata.DeletionTimestamp != nil {
		return errors.New("deployment is terminating")
	}
	if !found || mode == "static" {
		// Avoid binding an orphan HPA to a fresh, still cold deployment.
		present, err := c.request(ctx, "GET", autoscalers+"/"+name, nil, nil)
		if err != nil {
			return err
		}
		if present {
			if err := c.detach(ctx, name); err != nil {
				return err
			}
		}
	}
	if err := c.createIfAbsent(ctx, services, name, service(id)); err != nil {
		return err
	}
	if !found {
		_, err = c.request(ctx, "POST", deployments, c.deployment(id, mode), nil)
		return err
	}
	if mode == "static" {
		if dep.Spec.Replicas != 3 {
			_, err = c.request(ctx, "PATCH", deployments+"/"+name, object{"spec": object{"replicas": 3}}, nil)
		}
		return err
	}
	if dep.Status.ReadyReplicas < 1 {
		return nil
	}
	return c.createIfAbsent(ctx, autoscalers, name, c.autoscaler(id))
}

func (c *Client) detach(ctx context.Context, name string) error {
	path := autoscalers + "/" + name
	deleted, err := c.request(ctx, "DELETE", path, nil, nil)
	if err != nil || !deleted {
		return err
	}
	found, err := c.request(ctx, "GET", path, nil, nil)
	if err != nil {
		return err
	}
	if found {
		return errors.New("HPA deletion pending")
	}
	return nil
}

// Delete relinquishes HPA control first. The PVC is never a deletion target.
func (c *Client) Delete(ctx context.Context, id string) error {
	if !validID.MatchString(id) {
		return errors.New("invalid video ID")
	}
	name := "delivery-" + id
	if err := c.detach(ctx, name); err != nil {
		return err
	}
	if _, err := c.request(ctx, "DELETE", deployments+"/"+name, nil, nil); err != nil {
		return err
	}
	_, err := c.request(ctx, "DELETE", services+"/"+name, nil, nil)
	return err
}
