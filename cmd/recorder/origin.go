package main

import (
	"archive/tar"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"time"
)

const clusterURL = "https://127.0.0.1:16443"

type kubectl func(context.Context, io.Reader, ...string) (string, error)

func localCluster(ctx context.Context, local string) (kubectl, error) {
	path := filepath.Join(local, "kubeconfig")
	if err := privateFile(path); err != nil {
		return nil, err
	}
	run := func(ctx context.Context, stdin io.Reader, args ...string) (string, error) {
		cmd := exec.CommandContext(ctx, "kubectl", append([]string{"--kubeconfig", path}, args...)...)
		cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "HOME=" + filepath.Join(local, "recorder")}
		cmd.Stdin = stdin
		data, err := cmd.Output()
		if err != nil {
			var ex *exec.ExitError
			if errors.As(err, &ex) {
				return "", fmt.Errorf("kubectl: %w: %.512s", err, ex.Stderr)
			}
			return "", err
		}
		return strings.TrimSpace(string(data)), nil
	}
	raw, err := run(ctx, nil, "config", "view", "--minify", "-o", "json")
	if err != nil {
		return nil, err
	}
	if err := checkConfig([]byte(raw)); err != nil {
		return nil, err
	}
	return func(ctx context.Context, input io.Reader, args ...string) (string, error) {
		flags := []string{"--context=k3d-vlass", "--server=" + clusterURL, "--namespace=archive"}
		return run(ctx, input, append(flags, args...)...)
	}, nil
}

func checkConfig(raw []byte) error {
	var v struct {
		Context  string `json:"current-context"`
		Clusters []struct {
			Cluster struct {
				Server   string
				Proxy    string `json:"proxy-url"`
				Insecure bool   `json:"insecure-skip-tls-verify"`
			}
		}
		Users []struct {
			User struct {
				Exec         json.RawMessage `json:"exec"`
				AuthProvider json.RawMessage `json:"auth-provider"`
			}
		}
	}
	if err := json.Unmarshal(raw, &v); err != nil {
		return errors.New("invalid kubeconfig")
	}
	if v.Context != "k3d-vlass" || len(v.Clusters) != 1 || len(v.Users) != 1 {
		return errors.New("expected only the local k3d-vlass context")
	}
	c := v.Clusters[0].Cluster
	if c.Server != clusterURL || c.Proxy != "" || c.Insecure || len(v.Users[0].User.Exec) > 0 || len(v.Users[0].User.AuthProvider) > 0 {
		return errors.New("refusing unexpected Kubernetes endpoint or credential plugin")
	}
	return nil
}

// The pod has no API credentials and can only mount the origin PVC. The
// deadline bounds its lifetime even if the host process is interrupted.
const seedPod = `apiVersion: v1
kind: Pod
metadata:
  generateName: recorder-
  namespace: archive
spec:
  automountServiceAccountToken: false
  restartPolicy: Never
  activeDeadlineSeconds: 600
  terminationGracePeriodSeconds: 1
  containers:
  - name: copy
    image: postgres:15-alpine
    imagePullPolicy: Never
    command: [sleep, "600"]
    resources:
      requests: {cpu: 20m, memory: 16Mi}
      limits: {cpu: "1", memory: 128Mi}
    volumeMounts:
    - {name: archive, mountPath: /origin}
  volumes:
  - name: archive
    persistentVolumeClaim: {claimName: origin}
`

// A retry after a lost response must validate the existing directory against
// the local manifest, not just trust the directory name or the remote sums.
const checkRemote = `
cd /origin
id=$1
digest=$2
verify() (
  cd "$1"
  printf '%s  SHA256SUMS\n' "$digest" | sha256sum -c - >/dev/null
  sha256sum -c SHA256SUMS >/dev/null
)
if [ -L "$id" ]; then exit 1; fi
if [ -e "$id" ]; then
  verify "$id"
  echo verified
  exit 0
fi
`

const installRemote = `
stage=$(mktemp -d .recorder-XXXXXXXX)
trap 'rm -r "$stage"' EXIT
tar -xf - -C "$stage"
verify "$stage"
chmod 0755 "$stage"
if mv -T "$stage" "$id"; then
  trap - EXIT
else
  verify "$id"
fi
echo verified
`

func (b bundle) tar(w io.Writer) error {
	tw := tar.NewWriter(w)
	for _, entry := range b.files {
		if err := tw.WriteHeader(&tar.Header{Name: entry.Path, Size: entry.Size, Mode: 0644, Typeflag: tar.TypeReg}); err != nil {
			return err
		}
		f, err := os.Open(filepath.Join(b.dir, entry.Path))
		if err != nil {
			return err
		}
		_, err = io.Copy(tw, f)
		f.Close()
		if err != nil {
			return err
		}
	}
	return tw.Close()
}

var recorderPod = regexp.MustCompile(`^pod/recorder-[a-z0-9]+$`)

func upload(ctx context.Context, k kubectl, b bundle) (err error) {
	pod, err := k(ctx, strings.NewReader(seedPod), "create", "-f", "-", "-o", "name")
	if err != nil {
		return err
	}
	if !recorderPod.MatchString(pod) {
		return fmt.Errorf("unexpected seed pod name %q", pod)
	}
	defer func() {
		cleanup, cancel := context.WithTimeout(context.Background(), 15*time.Second)
		defer cancel()
		if _, failure := k(cleanup, nil, "delete", pod, "--ignore-not-found", "--wait=false"); failure != nil {
			err = errors.Join(err, fmt.Errorf("cleanup %s: %w", pod, failure))
		}
	}()
	if _, err = k(ctx, nil, "wait", "--for=condition=Ready", "--timeout=45s", pod); err != nil {
		return err
	}
	execRemote := func(script string, input io.Reader) (string, error) {
		args := []string{"exec"}
		if input != nil {
			args = append(args, "-i")
		}
		return k(ctx, input, append(args, pod, "--", "sh", "-ec", script, "recorder", b.reg.ID, b.files[len(b.files)-1].SHA)...)
	}
	out, err := execRemote(checkRemote, nil)
	if err != nil {
		return err
	}
	if out == "verified" {
		return nil
	}
	if out != "" {
		return fmt.Errorf("unexpected origin response %.80q", out)
	}
	r, w := io.Pipe()
	go func() { w.CloseWithError(b.tar(w)) }()
	defer r.Close()
	out, err = execRemote(checkRemote+installRemote, r)
	if err != nil {
		return err
	}
	if out != "verified" {
		return errors.New("origin verification failed")
	}
	return nil
}
