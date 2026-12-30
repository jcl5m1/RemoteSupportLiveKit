package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func testFinisher(t *testing.T, url string) *finisher {
	t.Helper()
	spool := t.TempDir()
	mux := filepath.Join(t.TempDir(), "mux.sh")
	script := "#!/bin/sh\necho data > \"$1/part000.webm\"\n" +
		`echo '[{"file":"part000.webm","id":"abc","mime_type":"video/webm","started_at":"2026-12-30T00:00:00.000+00:00","duration_ms":5}]'` + "\n"
	if err := os.WriteFile(mux, []byte(script), 0o700); err != nil {
		t.Fatal(err)
	}
	return newFinisher(config{backendURL: url, serviceKey: "k", spool: spool, muxer: mux, keepFailed: time.Hour})
}

func folder(t *testing.T, f *finisher) string {
	t.Helper()
	dir := filepath.Join(f.cfg.spool, "sess", "caller_1798612076142_PA_x")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	return dir
}

func TestUploadAnswers(t *testing.T) {
	for status, done := range map[int]bool{200: true, 409: true, 410: true, 413: true, 422: true, 401: false, 500: false} {
		var path, auth string
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			path, auth = r.URL.Path+"?"+r.URL.Query().Get("role"), r.Header.Get("X-Service-Key")
			w.WriteHeader(status)
		}))
		f := testFinisher(t, srv.URL)
		err := f.finish(context.Background(), folder(t, f))
		srv.Close()
		if (err == nil) != done {
			t.Errorf("status %d: err=%v", status, err)
		}
		if path != "/v1/recorder/sessions/sess/files/abc?caller" || auth != "k" {
			t.Errorf("request %q %q", path, auth)
		}
	}
}

func TestRemoveDeletesTheMedia(t *testing.T) {
	f := testFinisher(t, "")
	dir := folder(t, f)
	f.remove(dir)
	if _, err := os.Stat(filepath.Dir(dir)); !os.IsNotExist(err) {
		t.Error("the session folder is still there")
	}
}

func TestStartOf(t *testing.T) {
	if got := startOf("/x/caller_1798612076142_PA_a_b"); got.UnixMilli() != 1798612076142 {
		t.Error(got)
	}
	if !startOf("/x/other").IsZero() {
		t.Error("a strange folder must count as old")
	}
}

func TestFullDiskClosesThePlan(t *testing.T) {
	var got syncRequest
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewDecoder(r.Body).Decode(&got)
		_, _ = w.Write([]byte(`{"mode":"own","sessions":[{"session_id":"s","token":"t"}]}`))
	}))
	defer srv.Close()
	f := testFinisher(t, srv.URL)
	f.cfg.minFreeMB = 1 << 40
	f.cfg.maxSpoolMB = 10
	m := newManager(f.cfg, f)
	resp, err := m.sync(context.Background())
	if err != nil || got.DiskOK || len(resp.Sessions) != 0 {
		t.Errorf("err=%v disk_ok=%v sessions=%v", err, got.DiskOK, resp.Sessions)
	}
}
