package control

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"reflect"
	"regexp"
	"sort"
	"strings"
)

const manifest = "index.m3u8"
const maxJSON = 1 << 20

var segment = regexp.MustCompile(`^seg[0-9]{3}\.ts$`)
var validID = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,52}[a-z0-9])?$`)
var replayID = regexp.MustCompile(`^replay-[0-9a-f]{16}$`)
var fixtureIDs = [...]string{"a", "b", "c"}

type asset struct {
	Path string `json:"path"`
	Size int64  `json:"size_bytes"`
	SHA  string `json:"sha256"`
}

type registration struct {
	ID       string  `json:"id"`
	Title    string  `json:"title"`
	Origin   string  `json:"origin_uri"`
	Duration int     `json:"duration_seconds"`
	Profile  string  `json:"profile"`
	Files    []asset `json:"files"`
}

func decode(r io.Reader) (registration, error) {
	var reg registration
	dec := json.NewDecoder(r)
	dec.DisallowUnknownFields()
	if err := dec.Decode(&reg); err != nil {
		return reg, err
	}
	if dec.Decode(new(any)) != io.EOF {
		return reg, errors.New("trailing data")
	}
	sort.Slice(reg.Files, func(i, j int) bool { return reg.Files[i].Path < reg.Files[j].Path })
	return reg, nil
}

func (r registration) validate() error {
	if !validID.MatchString(r.ID) || r.Origin != "origin://"+r.ID || strings.TrimSpace(r.Title) == "" || r.Duration <= 0 || r.Profile == "" || len(r.Files) < 2 {
		return errors.New("invalid registration")
	}
	for i, f := range r.Files {
		_, err := hex.DecodeString(f.SHA)
		if (f.Path != manifest && !segment.MatchString(f.Path)) || f.Size <= 0 || f.Size > 16<<20 || len(f.SHA) != 64 || err != nil || (i > 0 && r.Files[i-1].Path == f.Path) {
			return fmt.Errorf("invalid file: %q", f.Path)
		}
	}
	if r.Files[0].Path != manifest || r.Files[0].Size > maxJSON {
		return errors.New("invalid manifest")
	}
	return nil
}

// Open each file relative to the registered video, never a caller-provided URL.
func readRegistration(dir, id string) (registration, error) {
	root, err := os.OpenRoot(dir)
	if err != nil {
		return registration{}, err
	}
	defer root.Close()
	f, err := root.Open(id + "/registration.json")
	if err != nil {
		return registration{}, err
	}
	defer f.Close()
	reg, err := decode(io.LimitReader(f, maxJSON))
	if err == nil && reg.ID != id {
		err = errors.New("registration id mismatch")
	}
	return reg, err
}

func (r registration) verify(dir string) error {
	disk, err := readRegistration(dir, r.ID)
	if err != nil {
		return err
	}
	if !reflect.DeepEqual(disk, r) {
		return errors.New("registration differs from origin")
	}
	parent, err := os.OpenRoot(dir)
	if err != nil {
		return err
	}
	defer parent.Close()
	root, err := parent.OpenRoot(r.ID)
	if err != nil {
		return err
	}
	defer root.Close()
	var playlist bytes.Buffer
	paths := map[string]bool{}
	for _, a := range r.Files {
		f, err := root.Open(a.Path)
		if err != nil {
			return err
		}
		h := sha256.New()
		var out io.Writer = h
		if a.Path == manifest {
			out = io.MultiWriter(h, &playlist)
		} else {
			paths[a.Path] = true
		}
		n, err := io.Copy(out, io.LimitReader(f, a.Size+1))
		f.Close()
		if err != nil {
			return err
		}
		if n != a.Size || !strings.EqualFold(hex.EncodeToString(h.Sum(nil)), a.SHA) {
			return fmt.Errorf("size or SHA-256 mismatch: %s", a.Path)
		}
	}
	lines := strings.Split(strings.TrimSpace(playlist.String()), "\n")
	if strings.TrimSpace(lines[0]) != "#EXTM3U" || strings.TrimSpace(lines[len(lines)-1]) != "#EXT-X-ENDLIST" {
		return errors.New("not HLS VOD")
	}
	for _, line := range lines {
		line = strings.TrimSpace(line)
		if line == "" {
			continue
		}
		if strings.HasPrefix(line, "#") {
			if strings.Contains(strings.ToUpper(line), "URI=") {
				return errors.New("external URI in manifest")
			}
			continue
		}
		if !paths[line] {
			return errors.New("unregistered segment")
		}
		delete(paths, line)
	}
	if len(paths) != 0 {
		return errors.New("unused segments")
	}
	return nil
}
