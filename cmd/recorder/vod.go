package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
)

// Only HLS assets enter Control's files list. The transport checksum list
// additionally protects the poster, registration and full source digest.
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

type bundle struct {
	dir      string
	reg      registration
	metadata []byte
	files    []asset
}

func inspect(path string) (asset, error) {
	st, err := os.Lstat(path)
	if err != nil {
		return asset{}, err
	}
	if !st.Mode().IsRegular() || st.Size() == 0 {
		return asset{}, fmt.Errorf("expected nonempty regular file %s", path)
	}
	f, err := os.Open(path)
	if err != nil {
		return asset{}, err
	}
	defer f.Close()
	h := sha256.New()
	n, err := io.Copy(h, f)
	if err != nil {
		return asset{}, err
	}
	if n != st.Size() {
		return asset{}, fmt.Errorf("size changed during read: %s", path)
	}
	return asset{filepath.Base(path), n, hex.EncodeToString(h.Sum(nil))}, nil
}

func media(ctx context.Context, dir, bin string, args ...string) ([]byte, error) {
	cmd := exec.CommandContext(ctx, bin, append([]string{"-v", "error", "-protocol_whitelist", "file"}, args...)...)
	cmd.Dir = dir
	out, err := cmd.Output()
	if err != nil {
		var exit *exec.ExitError
		if errors.As(err, &exit) {
			return nil, fmt.Errorf("%s: %w: %.512s", bin, err, exit.Stderr)
		}
	}
	return out, err
}

func convert(ctx context.Context, dir, path string) error {
	out, err := media(ctx, dir, "ffprobe", "-f", "mov", "-show_entries", "stream=codec_type,codec_name,width,height:format=duration", "-of", "json", path)
	if err != nil {
		return err
	}
	var probe struct {
		Streams []struct {
			Type          string `json:"codec_type"`
			Codec         string `json:"codec_name"`
			Width, Height int
		}
		Format struct{ Duration string }
	}
	if err = json.Unmarshal(out, &probe); err != nil {
		return err
	}
	video := false
	for _, stream := range probe.Streams {
		switch stream.Type {
		case "video":
			if video || stream.Codec != "h264" || stream.Width != 1280 || stream.Height != 720 {
				return errors.New("expected a single 1280x720 H.264 video")
			}
			video = true
		case "audio":
			if stream.Codec != "aac" {
				return errors.New("only AAC audio is supported")
			}
		}
	}
	if !video {
		return errors.New("no video stream")
	}
	// Keep three-digit names on longer recordings as well. A keyframe is
	// required for each cut, so verify actual segment lengths and sizes below.
	duration, err := strconv.ParseFloat(probe.Format.Duration, 64)
	if err != nil || !(duration > 0 && duration <= 7200) {
		return errors.New("invalid or unsupported MP4 duration")
	}
	interval := max(2, int(math.Ceil(duration/999)))
	_, err = media(ctx, dir, "ffmpeg", "-nostdin", "-xerror", "-f", "mov", "-i", path,
		"-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-f", "hls", "-hls_time", strconv.Itoa(interval),
		"-hls_playlist_type", "vod", "-hls_flags", "independent_segments",
		"-hls_segment_filename", "seg%03d.ts", "index.m3u8")
	if err != nil {
		return err
	}
	_, err = media(ctx, dir, "ffmpeg", "-nostdin", "-xerror", "-f", "mov", "-i", path,
		"-map", "0:v:0", "-frames:v", "1", "-vf", "scale=640:360", "-q:v", "3", "poster.jpg")
	if err != nil {
		return err
	}
	// Decode the complete generated VOD, including its last segment.
	_, err = media(ctx, dir, "ffmpeg", "-nostdin", "-xerror", "-i", "index.m3u8", "-f", "null", "-")
	return err
}

func playlist(data []byte) ([]string, int, error) {
	lines := strings.Split(strings.TrimSpace(string(data)), "\n")
	if lines[0] != "#EXTM3U" || lines[len(lines)-1] != "#EXT-X-ENDLIST" || len(data) > 1<<20 {
		return nil, 0, errors.New("incomplete HLS manifest")
	}
	vod, pending := false, false
	var duration float64
	names := []string{"index.m3u8"}
	for _, line := range lines[:len(lines)-1] {
		switch {
		case line == "#EXT-X-PLAYLIST-TYPE:VOD":
			vod = true
		case strings.HasPrefix(line, "#EXTINF:"):
			d, err := strconv.ParseFloat(strings.TrimSuffix(strings.TrimPrefix(line, "#EXTINF:"), ","), 64)
			if pending || err != nil || !(d > 0 && d <= 7200) {
				return nil, 0, errors.New("invalid EXTINF")
			}
			duration += d
			pending = true
		case strings.HasPrefix(line, "#"):
			if strings.Contains(strings.ToUpper(line), "URI=") || line == "#EXT-X-ENDLIST" {
				return nil, 0, errors.New("unexpected HLS directive")
			}
		default:
			if !pending || len(names) > 1000 || line != fmt.Sprintf("seg%03d.ts", len(names)-1) {
				return nil, 0, errors.New("invalid HLS segment sequence")
			}
			names = append(names, line)
			pending = false
		}
	}
	if !vod || pending || len(names) < 2 {
		return nil, 0, errors.New("missing VOD segments")
	}
	return names, max(1, int(math.Round(duration))), nil
}

func immutable(path string, data []byte, create bool) error {
	if create {
		return os.WriteFile(path, data, 0600)
	}
	existing, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	if string(existing) != string(data) {
		return fmt.Errorf("immutable file mismatch: %s", path)
	}
	return nil
}

// Recompute everything on retry without rewriting an existing bundle.
func describe(dir, sourceSHA string, create bool) (bundle, error) {
	id := "replay-" + sourceSHA[:16]
	reg := registration{ID: id, Title: "Запись эфира · " + sourceSHA[:8], Origin: "origin://" + id, Profile: "hls-720p"}
	body, err := os.ReadFile(filepath.Join(dir, "index.m3u8"))
	if err != nil {
		return bundle{}, err
	}
	names, seconds, err := playlist(body)
	if err != nil {
		return bundle{}, err
	}
	reg.Duration = seconds
	for _, name := range names {
		file, err := inspect(filepath.Join(dir, name))
		if err != nil {
			return bundle{}, err
		}
		if file.Size > 16<<20 {
			return bundle{}, fmt.Errorf("%s exceeds Control 16 MiB limit", name)
		}
		reg.Files = append(reg.Files, file)
	}
	meta, err := json.MarshalIndent(reg, "", "  ")
	if err != nil {
		return bundle{}, err
	}
	meta = append(meta, '\n')
	if err := immutable(filepath.Join(dir, "registration.json"), meta, create); err != nil {
		return bundle{}, err
	}
	if err := immutable(filepath.Join(dir, "source.sha256"), []byte(sourceSHA+"\n"), create); err != nil {
		return bundle{}, err
	}
	files := append([]asset(nil), reg.Files...)
	for _, name := range []string{"poster.jpg", "registration.json", "source.sha256"} {
		file, err := inspect(filepath.Join(dir, name))
		if err != nil {
			return bundle{}, err
		}
		files = append(files, file)
	}
	var sums strings.Builder
	for _, f := range files {
		fmt.Fprintf(&sums, "%s  %s\n", f.SHA, f.Path)
	}
	checks := filepath.Join(dir, "SHA256SUMS")
	if err := immutable(checks, []byte(sums.String()), create); err != nil {
		return bundle{}, err
	}
	last, err := inspect(checks)
	if err != nil {
		return bundle{}, err
	}
	return bundle{dir, reg, meta, append(files, last)}, nil
}

func prepare(ctx context.Context, store, path string) (bundle, error) {
	src, err := inspect(path)
	if err != nil {
		return bundle{}, err
	}
	dest := filepath.Join(store, "replay-"+src.SHA[:16])
	if info, err := os.Lstat(dest); err == nil {
		if !info.IsDir() {
			return bundle{}, errors.New("invalid bundle directory")
		}
		return describe(dest, src.SHA, false)
	} else if !os.IsNotExist(err) {
		return bundle{}, err
	}
	tmp, err := os.MkdirTemp(store, ".building-")
	if err != nil {
		return bundle{}, err
	}
	defer os.RemoveAll(tmp)
	if err := convert(ctx, tmp, path); err != nil {
		return bundle{}, err
	}
	after, err := inspect(path)
	if err != nil {
		return bundle{}, err
	}
	if after != src {
		return bundle{}, errors.New("recording changed during ingestion")
	}
	b, err := describe(tmp, src.SHA, true)
	if err != nil {
		return bundle{}, err
	}
	if err := os.Rename(tmp, dest); err != nil {
		return bundle{}, err
	}
	b.dir = dest
	return b, nil
}
