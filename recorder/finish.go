package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"log/slog"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// finisher turns closed folders into files, uploads them and deletes them.
// It works on one folder at a time, so that it needs little CPU and memory.
type finisher struct {
	cfg    config
	queue  chan string
	client *http.Client
}

type mediaFile struct {
	File       string `json:"file"`
	ID         string `json:"id"`
	MimeType   string `json:"mime_type"`
	StartedAt  string `json:"started_at"`
	DurationMS int64  `json:"duration_ms"`
}

func newFinisher(cfg config) *finisher {
	return &finisher{cfg: cfg, queue: make(chan string, 10000), client: &http.Client{Timeout: 30 * time.Minute}}
}

func (f *finisher) add(dir string) { f.queue <- dir }

func (f *finisher) recover() {
	dirs, _ := filepath.Glob(filepath.Join(f.cfg.spool, "*", "*"))
	for _, d := range dirs {
		slog.Info("found a folder of an earlier run", "dir", filepath.Base(d))
		f.add(d)
	}
}

func (f *finisher) run(ctx context.Context) {
	for {
		select {
		case <-ctx.Done():
			return
		case dir := <-f.queue:
			err := f.finish(ctx, dir)
			if err == nil {
				f.remove(dir)
				continue
			}
			if ctx.Err() != nil {
				return // the next start finds the folder
			}
			if time.Since(startOf(dir)) > f.cfg.keepFailed {
				slog.Error("gave up, media deleted", "dir", filepath.Base(dir), "error", err)
				f.remove(dir)
				continue
			}
			slog.Warn("not finished, will try again", "dir", filepath.Base(dir), "error", err)
			time.AfterFunc(time.Minute, func() { f.add(dir) })
		}
	}
}

// startOf reads the time from the folder name <role>_<unix ms>_<sid>.
func startOf(dir string) time.Time {
	parts := strings.SplitN(filepath.Base(dir), "_", 3)
	if len(parts) == 3 {
		if ms, err := strconv.ParseInt(parts[1], 10, 64); err == nil {
			return time.UnixMilli(ms)
		}
	}
	return time.Time{} // not our folder: do not keep it
}

func (f *finisher) remove(dir string) {
	if err := os.RemoveAll(dir); err != nil {
		slog.Error("could not delete", "error", err)
	}
	_ = os.Remove(filepath.Dir(dir)) // the session folder, if it is empty now
}

func (f *finisher) finish(ctx context.Context, dir string) error {
	role, _, _ := strings.Cut(filepath.Base(dir), "_")
	session := filepath.Base(filepath.Dir(dir))
	args := append(strings.Fields(f.cfg.muxer), dir)
	cmd := exec.CommandContext(ctx, "nice", append([]string{"-n", "10"}, args...)...)
	out, err := cmd.Output()
	if err != nil {
		var exit *exec.ExitError
		if errors.As(err, &exit) {
			tail := string(exit.Stderr)
			if len(tail) > 500 {
				tail = tail[len(tail)-500:]
			}
			return fmt.Errorf("mux: %w: %s", err, tail)
		}
		return err
	}
	var files []mediaFile
	if err := json.Unmarshal(out, &files); err != nil {
		return fmt.Errorf("mux output: %w", err)
	}
	for _, m := range files {
		if err := f.upload(ctx, session, role, filepath.Join(dir, m.File), m); err != nil {
			return err
		}
	}
	slog.Info("finished", "session", session, "role", role, "files", len(files))
	return nil
}

func (f *finisher) upload(ctx context.Context, session, role, path string, m mediaFile) error {
	file, err := os.Open(path)
	if err != nil {
		return err
	}
	defer file.Close()
	st, err := file.Stat()
	if err != nil {
		return err
	}
	q := url.Values{"role": {role}, "started_at": {m.StartedAt}, "duration_ms": {strconv.FormatInt(m.DurationMS, 10)}}
	req, err := http.NewRequestWithContext(ctx, http.MethodPut,
		fmt.Sprintf("%s/v1/recorder/sessions/%s/files/%s?%s", f.cfg.backendURL, session, m.ID, q.Encode()), file)
	if err != nil {
		return err
	}
	req.ContentLength = st.Size()
	req.Header.Set("X-Service-Key", f.cfg.serviceKey)
	req.Header.Set("Content-Type", m.MimeType)
	res, err := f.client.Do(req)
	if err != nil {
		return err
	}
	res.Body.Close()
	switch res.StatusCode {
	case http.StatusOK:
		return nil
	case http.StatusConflict, http.StatusGone, http.StatusRequestEntityTooLarge, http.StatusUnprocessableEntity:
		// Final: for example the session is deleted. The local copy must go too.
		slog.Warn("the backend does not want this file", "session", session, "status", res.StatusCode)
		return nil
	}
	return fmt.Errorf("upload: HTTP %d", res.StatusCode)
}

// disk returns the size of the spool and the free space of its disk, in MB.
func (f *finisher) disk() (spoolMB, freeMB int64) {
	var used int64
	_ = filepath.WalkDir(f.cfg.spool, func(_ string, d fs.DirEntry, err error) error {
		if err == nil && !d.IsDir() {
			if i, e := d.Info(); e == nil {
				used += i.Size()
			}
		}
		return nil
	})
	var st syscall.Statfs_t
	if err := syscall.Statfs(f.cfg.spool, &st); err == nil {
		freeMB = int64(st.Bavail) * int64(st.Bsize) >> 20
	}
	return used >> 20, freeMB
}
