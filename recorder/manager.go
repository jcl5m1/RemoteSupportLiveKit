package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"time"
)

type person struct {
	Identity string `json:"identity"`
	Role     string `json:"role"`
}

type planSession struct {
	SessionID string   `json:"session_id"`
	RoomName  string   `json:"room_name"`
	URL       string   `json:"url"`
	Token     string   `json:"token"` // empty when the recorder is in the room
	People    []person `json:"people"`
}

type roomStatus struct {
	SessionID string   `json:"session_id"`
	OK        []string `json:"ok"` // identities that are safely on disk now
}

type syncRequest struct {
	Rooms   []roomStatus `json:"rooms"`
	DiskOK  bool         `json:"disk_ok"`
	SpoolMB int64        `json:"spool_mb"`
	FreeMB  int64        `json:"free_mb"`
}

type syncResponse struct {
	Mode     string        `json:"mode"`
	Sessions []planSession `json:"sessions"`
}

// manager keeps the set of joined rooms equal to the plan of the backend.
type manager struct {
	cfg     config
	files   *finisher
	client  *http.Client
	rooms   map[string]*roomRec
	retryAt map[string]time.Time
	mode    string
}

func newManager(cfg config, files *finisher) *manager {
	return &manager{cfg: cfg, files: files, client: newClient(5 * time.Second),
		rooms: map[string]*roomRec{}, retryAt: map[string]time.Time{}}
}

// newClient drops an idle connection after 3 s. The backend (uvicorn) closes it
// after 5 s, and a request at that moment fails.
func newClient(timeout time.Duration) *http.Client {
	return &http.Client{Timeout: timeout, Transport: &http.Transport{IdleConnTimeout: 3 * time.Second}}
}

func (m *manager) run(ctx context.Context) {
	wait := time.Second
	failing := false
	for {
		select {
		case <-ctx.Done():
			for _, r := range m.rooms {
				r.close()
			}
			return
		case <-time.After(wait):
		}
		wait = time.Second
		resp, err := m.sync(ctx)
		if err != nil {
			// The rooms go on: a short backend restart must not cut a recording.
			if !failing {
				slog.Warn("backend does not answer", "error", err)
			}
			failing = true
			m.dropEmpty()
			continue
		}
		if failing || m.mode != resp.Mode {
			slog.Info("connected to the backend", "mode", resp.Mode)
			m.mode = resp.Mode
		}
		failing = false
		m.apply(resp)
		if resp.Mode == "cloud" && len(m.rooms) == 0 {
			wait = 5 * time.Second
		}
	}
}

func (m *manager) sync(ctx context.Context) (*syncResponse, error) {
	spool, free := m.files.disk()
	req := syncRequest{Rooms: []roomStatus{}, SpoolMB: spool, FreeMB: free, DiskOK: m.diskOK(spool, free)}
	for id, r := range m.rooms {
		req.Rooms = append(req.Rooms, roomStatus{SessionID: id, OK: r.healthy()})
	}
	body, err := json.Marshal(req)
	if err != nil {
		return nil, err
	}
	hr, err := http.NewRequestWithContext(ctx, http.MethodPost, m.cfg.backendURL+"/v1/recorder/sync", bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	hr.Header.Set("X-Service-Key", m.cfg.serviceKey)
	hr.Header.Set("Content-Type", "application/json")
	res, err := m.client.Do(hr)
	if err != nil {
		return nil, err
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("sync: HTTP %d", res.StatusCode)
	}
	var out syncResponse
	if err := json.NewDecoder(io.LimitReader(res.Body, 4<<20)).Decode(&out); err != nil {
		return nil, err
	}
	if !req.DiskOK {
		out.Sessions = nil // save what we have; the backend falls back to LiveKit
	}
	return &out, nil
}

func (m *manager) diskOK(spoolMB, freeMB int64) bool {
	return spoolMB < m.cfg.maxSpoolMB && freeMB > m.cfg.minFreeMB
}

func (m *manager) apply(resp *syncResponse) {
	wanted := map[string]bool{}
	for _, s := range resp.Sessions {
		wanted[s.SessionID] = true
		if r, ok := m.rooms[s.SessionID]; ok {
			if !r.ended() {
				r.setPeople(s.People)
				continue
			}
			r.close()
			delete(m.rooms, s.SessionID)
			m.retryAt[s.SessionID] = time.Now().Add(2 * time.Second)
			continue
		}
		if s.Token == "" || time.Now().Before(m.retryAt[s.SessionID]) {
			continue
		}
		r, err := joinRoom(m.cfg, m.files, s)
		if err != nil {
			slog.Warn("could not join", "session", s.SessionID, "error", err)
			m.retryAt[s.SessionID] = time.Now().Add(3 * time.Second)
			continue
		}
		m.rooms[s.SessionID] = r
	}
	for id, r := range m.rooms {
		if !wanted[id] {
			r.close()
			delete(m.rooms, id)
		}
	}
	for id, at := range m.retryAt {
		if time.Since(at) > time.Minute {
			delete(m.retryAt, id)
		}
	}
}

// dropEmpty is for the time without a backend: it leaves rooms with nobody to
// record, so that a hidden recorder never stays alone in a room.
func (m *manager) dropEmpty() {
	for id, r := range m.rooms {
		if r.ended() {
			r.close()
			delete(m.rooms, id)
			m.retryAt[id] = time.Now().Add(10 * time.Second)
		}
	}
}
