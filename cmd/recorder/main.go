// Command recorder prepares a closed MediaMTX session and registers its VOD.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
	"time"
)

const apiURL = "http://127.0.0.1:18080/api/videos"

var (
	replayID   = regexp.MustCompile(`^replay-[0-9a-f]{16}$`)
	recordName = regexp.MustCompile(`^[0-9]{8}-[0-9]{6}-[0-9]{6}_[+-][0-9]{4}\.mp4$`)
)

func privateFile(path string) error {
	st, err := os.Lstat(path)
	if err != nil {
		return err
	}
	if !st.Mode().IsRegular() || st.Mode().Perm()&0077 != 0 {
		return fmt.Errorf("%s must be a private regular file", path)
	}
	return nil
}

func token(path string) (string, error) {
	if err := privateFile(path); err != nil {
		return "", err
	}
	body, err := os.ReadFile(path)
	if err != nil {
		return "", err
	}
	for _, s := range strings.Split(string(body), "\n") {
		if v, ok := strings.CutPrefix(s, "token="); ok && v != "" && !strings.ContainsAny(v, " \t\r") {
			return v, nil
		}
	}
	return "", errors.New("missing token in db.env")
}

type card struct {
	ID       string `json:"id"`
	State    string `json:"state"`
	Duration int    `json:"duration_seconds"`
}

// No proxy, redirects, externally supplied URL, or credentials on GET.
func catalog(ctx context.Context, client *http.Client, id, key string, metadata []byte) (card, error) {
	var c card
	if !replayID.MatchString(id) {
		return c, errors.New("invalid replay ID")
	}
	method, url := "GET", apiURL+"/"+id+"/status"
	if metadata != nil {
		method, url = "POST", apiURL
	}
	req, err := http.NewRequestWithContext(ctx, method, url, bytes.NewReader(metadata))
	if err != nil {
		return c, err
	}
	if method == "POST" {
		req.Header.Set("Authorization", "Bearer "+key)
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := client.Do(req)
	if err != nil {
		return c, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 && !(method == "POST" && resp.StatusCode == 201) {
		return c, fmt.Errorf("Control %s: HTTP %d", method, resp.StatusCode)
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, 65536)).Decode(&c); err != nil {
		return c, err
	}
	if c.ID != id || c.State == "" || c.Duration <= 0 {
		return c, errors.New("unexpected Control response")
	}
	// A viewer can warm the recording before the receipt is checked via GET.
	if resp.StatusCode == 201 && c.State != "COLD" {
		return c, fmt.Errorf("expected COLD, got %s", c.State)
	}
	return c, nil
}

func controlClient() *http.Client {
	return &http.Client{Timeout: 10 * time.Second, Transport: &http.Transport{},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
}

func sessionFile(state, input string) (string, error) {
	path, err := filepath.Abs(input)
	if err != nil {
		return "", err
	}
	parent := filepath.Join(state, "incoming", "session")
	if filepath.Dir(path) != parent || !recordName.MatchString(filepath.Base(path)) {
		return "", errors.New("expected a session MP4 in the private recording directory")
	}
	resolved, err := filepath.EvalSymlinks(path)
	if err != nil {
		return "", err
	}
	if resolved != path {
		return "", errors.New("symlinked session path")
	}
	return path, nil
}

func ingest(ctx context.Context, local, input string, publish bool) error {
	state := filepath.Join(local, "recorder")
	dir := filepath.Join(state, "vod")
	if err := os.MkdirAll(dir, 0700); err != nil {
		return err
	}
	path, err := filepath.Abs(input)
	if err != nil {
		return err
	}
	if publish {
		path, err = sessionFile(state, input)
		if err != nil {
			return err
		}
		log.Printf("session=%s start", filepath.Base(path))
	}
	// Hooks, manual retries and offline builds cannot race publication.
	lock, err := os.OpenFile(filepath.Join(state, "ingest.lock"), os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return err
	}
	defer lock.Close()
	for {
		err = syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB)
		if !errors.Is(err, syscall.EWOULDBLOCK) {
			break
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(200 * time.Millisecond):
		}
	}
	if err != nil {
		return err
	}
	b, err := prepare(ctx, dir, path)
	if err != nil {
		return err
	}
	log.Printf("id=%s duration=%ds segments=%d verified", b.reg.ID, b.reg.Duration, len(b.reg.Files)-1)
	if !publish {
		fmt.Println(b.dir)
		return nil
	}
	key, err := token(filepath.Join(local, "db.env"))
	if err != nil {
		return err
	}
	k, err := localCluster(ctx, local)
	if err != nil {
		return err
	}
	if err := upload(ctx, k, b); err != nil {
		return fmt.Errorf("upload %s: %w", b.reg.ID, err)
	}
	log.Printf("id=%s verified on origin", b.reg.ID)
	c, err := catalog(ctx, controlClient(), b.reg.ID, key, b.metadata)
	if err != nil {
		return err
	}
	if c.Duration != b.reg.Duration {
		return errors.New("registered duration differs from recording")
	}
	log.Printf("id=%s state=%s registered", c.ID, c.State)
	tmp := path + ".id.tmp"
	if err := os.WriteFile(tmp, []byte(c.ID+"\n"), 0600); err != nil {
		return err
	}
	return os.Rename(tmp, path+".id")
}

func run(ctx context.Context, args []string) error {
	root, err := os.Getwd()
	if err != nil {
		return err
	}
	hook := len(args) == 1 && args[0] == "hook"
	if hook {
		if os.Getenv("MTX_PATH") != "session" {
			return errors.New("only the session path may be recorded")
		}
		root = os.Getenv("ARCHIVE_ROOT")
		if !filepath.IsAbs(root) {
			return errors.New("missing absolute ARCHIVE_ROOT")
		}
	}
	local := filepath.Join(root, ".local")
	if len(args) == 2 && args[0] == "status" {
		c, err := catalog(ctx, controlClient(), args[1], "", nil)
		if err != nil {
			return err
		}
		fmt.Printf("%s %s %ds\n", c.ID, c.State, c.Duration)
		return nil
	}
	if len(args) == 2 && args[0] == "prepare" {
		return ingest(ctx, local, args[1], false)
	}
	if !hook && !(len(args) == 2 && args[0] == "retry") {
		return errors.New("usage: recorder prepare FILE | retry FILE | status ID | hook")
	}
	path := os.Getenv("MTX_SEGMENT_PATH")
	if !hook {
		path = args[1]
	}
	f, err := os.OpenFile(filepath.Join(local, "recorder", "recorder.log"), os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0600)
	if err != nil {
		return err
	}
	defer f.Close()
	log.SetOutput(io.MultiWriter(f, os.Stderr))
	defer log.SetOutput(os.Stderr)
	if err := ingest(ctx, local, path, true); err != nil {
		log.Printf("session=%q failed: %v", filepath.Base(path), err)
		return err
	}
	return nil
}

func main() {
	log.SetFlags(log.LstdFlags | log.LUTC)
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	ctx, cancel := context.WithTimeout(ctx, 20*time.Minute)
	defer cancel()
	if err := run(ctx, os.Args[1:]); err != nil {
		log.Fatal(err)
	}
}
