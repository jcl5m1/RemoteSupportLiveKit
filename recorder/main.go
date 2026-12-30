// Command recorder saves the calls of consenting people without LiveKit egress
// (#2635, docs/06-recording-transcripts.md).
//
// Once per second it asks the backend which people it must record (syncOnce).
// The backend answers only with people who are in the room and whose consent is
// stored. The recorder joins each room as a hidden, subscribe-only participant
// and writes the encoded frames to disk as they arrive. It decodes nothing.
// mux.py then builds normal MP4/WebM files, and the backend stores them.
//
// The recorder has no LiveKit key and no storage key: the backend gives it a
// token for one room, and takes the files.
package main

import (
	"context"
	"log/slog"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/livekit/protocol/logger"
	lksdk "github.com/livekit/server-sdk-go/v2"
)

type config struct {
	backendURL, serviceKey, spool, muxer string
	maxSpoolMB, minFreeMB                int64
	maxCall                              time.Duration
	keepFailed                           time.Duration
}

func env(name, def string) string {
	if v := os.Getenv(name); v != "" {
		return v
	}
	return def
}

func envInt(name string, def int64) int64 {
	n, err := strconv.ParseInt(env(name, strconv.FormatInt(def, 10)), 10, 64)
	if err != nil {
		slog.Error("bad number in the environment", "name", name)
		os.Exit(2)
	}
	return n
}

func main() {
	cfg := config{
		backendURL: strings.TrimRight(env("BACKEND_URL", "http://backend:8000"), "/"),
		serviceKey: os.Getenv("SERVICE_API_KEY"),
		spool:      env("RECORDER_SPOOL_DIR", "/data/spool"),
		muxer:      env("RECORDER_MUXER", "python3 /app/mux.py"),
		maxSpoolMB: envInt("RECORDER_MAX_SPOOL_MB", 3000),
		minFreeMB:  envInt("RECORDER_MIN_FREE_MB", 2500),
		maxCall:    time.Duration(envInt("RECORDER_MAX_CALL_MINUTES", 180)) * time.Minute,
		keepFailed: time.Duration(envInt("RECORDER_KEEP_FAILED_HOURS", 48)) * time.Hour,
	}
	if cfg.serviceKey == "" {
		slog.Error("SERVICE_API_KEY is not set")
		os.Exit(2)
	}
	if err := os.MkdirAll(cfg.spool, 0o700); err != nil {
		slog.Error("no spool folder", "error", err)
		os.Exit(2)
	}
	lksdk.SetLogger(logger.GetDiscardLogger()) // debug lines with network addresses
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	files := newFinisher(cfg)
	files.recover() // folders of a recorder that was killed
	go files.run(ctx)
	newManager(cfg, files).run(ctx)
	slog.Info("stopped")
}
