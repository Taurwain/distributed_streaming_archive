package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"
)

const playlist = "index.m3u8"
const maxMetadata = 1 << 20

var (
	validID = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,52}[a-z0-9])?$`)
	segment = regexp.MustCompile(`^seg[0-9]{3}\.ts$`)
)

type asset struct {
	Path string `json:"path"`
	Size int64  `json:"size_bytes"`
	SHA  string `json:"sha256"`
}

type registration struct {
	ID     string  `json:"id"`
	Origin string  `json:"origin_uri"`
	Files  []asset `json:"files"`
}

// Only the immutable file set returned by warm is published to HTTP handlers.
type cache struct {
	dir   string
	files map[string]bool
}

func warm(origin, id, dir string) (*cache, error) {
	if !validID.MatchString(id) {
		return nil, errors.New("invalid VIDEO_ID")
	}
	parent, err := os.OpenRoot(origin)
	if err != nil {
		return nil, err
	}
	defer parent.Close()
	root, err := parent.OpenRoot(id)
	if err != nil {
		return nil, err
	}
	defer root.Close()

	meta, err := root.Open("registration.json")
	if err != nil {
		return nil, err
	}
	defer meta.Close()
	data, err := io.ReadAll(io.LimitReader(meta, maxMetadata+1))
	if err != nil {
		return nil, err
	}
	var reg registration
	if len(data) > maxMetadata || json.Unmarshal(data, &reg) != nil || reg.ID != id || reg.Origin != "origin://"+id || len(reg.Files) < 2 {
		return nil, errors.New("invalid registration")
	}

	c := &cache{dir: dir, files: make(map[string]bool)}
	for _, file := range reg.Files {
		if (file.Path != playlist && !segment.MatchString(file.Path)) || c.files[file.Path] ||
			file.Size <= 0 || (file.Path == playlist && file.Size > maxMetadata) || len(file.SHA) != sha256.Size*2 {
			return nil, fmt.Errorf("invalid registered file %q", file.Path)
		}
		if err := copyVerified(root, dir, file); err != nil {
			return nil, fmt.Errorf("cache %s: %w", file.Path, err)
		}
		c.files[file.Path] = true
	}
	if !c.files[playlist] {
		return nil, errors.New("missing playlist")
	}
	data, err = os.ReadFile(filepath.Join(dir, playlist))
	if err != nil {
		return nil, err
	}
	if err := validatePlaylist(string(data), c.files); err != nil {
		return nil, err
	}
	return c, nil
}

func copyVerified(root *os.Root, dir string, file asset) error {
	src, err := root.Open(file.Path)
	if err != nil {
		return err
	}
	defer src.Close()
	info, err := src.Stat()
	if err != nil {
		return err
	}
	if !info.Mode().IsRegular() || info.Size() != file.Size {
		return errors.New("unexpected file type or size")
	}
	dst, err := os.OpenFile(filepath.Join(dir, file.Path), os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return err
	}
	hash := sha256.New()
	n, copyErr := io.Copy(io.MultiWriter(dst, hash), io.LimitReader(src, file.Size))
	closeErr := dst.Close()
	if copyErr != nil {
		return copyErr
	}
	if closeErr != nil {
		return closeErr
	}
	if n != file.Size || !strings.EqualFold(hex.EncodeToString(hash.Sum(nil)), file.SHA) {
		return errors.New("size or SHA-256 mismatch")
	}
	return nil
}

func validatePlaylist(body string, files map[string]bool) error {
	lines := strings.Split(strings.TrimSpace(body), "\n")
	if strings.TrimSpace(lines[0]) != "#EXTM3U" || strings.TrimSpace(lines[len(lines)-1]) != "#EXT-X-ENDLIST" {
		return errors.New("expected a complete HLS VOD playlist")
	}
	seen := map[string]bool{}
	for _, line := range lines {
		line = strings.TrimSpace(line)
		if strings.HasPrefix(line, "#") {
			if strings.Contains(strings.ToUpper(line), "URI=") {
				return errors.New("URI attribute forbidden")
			}
			continue
		}
		if line == "" {
			continue
		}
		if !segment.MatchString(line) || !files[line] || seen[line] {
			return fmt.Errorf("invalid segment reference %q", line)
		}
		seen[line] = true
	}
	if len(seen) != len(files)-1 {
		return errors.New("unused segments")
	}
	return nil
}
