package control

import (
	"image/jpeg"
	"io"
	"net/http"
	"os"
	"slices"
	"strings"
)

const maxPosterBytes = 4 << 20

// Posters are optional metadata. Reading one never starts or extends playback.
func (s *Server) poster(static http.Handler) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		id, ok := strings.CutSuffix(r.PathValue("file"), ".jpg")
		if !ok {
			notFound(w, r)
			return
		}
		if slices.Contains(fixtureIDs[:], id) {
			static.ServeHTTP(w, r)
			return
		}
		if !replayID.MatchString(id) || s.lookup(id) == nil {
			notFound(w, r)
			return
		}
		f, err := openPoster(s.cfg.Origin, id)
		if err != nil {
			notFound(w, r)
			return
		}
		defer f.Close()
		stat, err := f.Stat()
		if err != nil || !stat.Mode().IsRegular() || stat.Size() > maxPosterBytes {
			notFound(w, r)
			return
		}
		content := io.NewSectionReader(f, 0, stat.Size())
		if _, err := jpeg.DecodeConfig(content); err != nil {
			notFound(w, r)
			return
		}
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("Content-Type", "image/jpeg")
		http.ServeContent(w, r, "poster.jpg", stat.ModTime(), content)
	}
}

func openPoster(dir, id string) (*os.File, error) {
	origin, err := os.OpenRoot(dir)
	if err != nil {
		return nil, err
	}
	defer origin.Close()
	// Refuse aliases to other recordings, even when they stay in origin.
	info, err := origin.Lstat(id)
	if err != nil || !info.IsDir() {
		return nil, os.ErrNotExist
	}
	root, err := origin.OpenRoot(id)
	if err != nil {
		return nil, err
	}
	defer root.Close()
	info, err = root.Lstat("poster.jpg")
	if err != nil || !info.Mode().IsRegular() {
		return nil, os.ErrNotExist
	}
	return root.Open("poster.jpg")
}
