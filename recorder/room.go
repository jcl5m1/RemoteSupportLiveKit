package main

import (
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"sync"
	"time"

	"github.com/livekit/protocol/livekit"
	lksdk "github.com/livekit/server-sdk-go/v2"
	"github.com/pion/webrtc/v4"
)

const (
	firstFrameGrace = 4 * time.Second  // from publish (or unmute) to the first frame
	silenceLimit    = 8 * time.Second  // no frame from any track of the person
	aloneLimit      = 15 * time.Second // nobody to record: leave
)

// roomRec records one room. One folder per connection of a person:
// <spool>/<session>/<role>_<unix ms>_<participant sid>/<kind>_<track sid>.rec
type roomRec struct {
	cfg       config
	files     *finisher
	sessionID string
	room      *lksdk.Room
	started   time.Time

	mu        sync.Mutex
	people    map[string]string // identity -> role
	conns     map[string]*conn  // participant sid -> connection
	lastHuman time.Time
	gone      bool
}

type conn struct {
	identity string
	dir      string
	wg       sync.WaitGroup
	tracks   map[string]*track // track sid -> track
	closed   bool
}

type track struct {
	pub    *lksdk.RemoteTrackPublication
	since  time.Time // published or unmuted
	writer *trackWriter
	failed bool
}

func joinRoom(cfg config, files *finisher, s planSession) (*roomRec, error) {
	r := &roomRec{cfg: cfg, files: files, sessionID: s.SessionID, started: time.Now(), lastHuman: time.Now(),
		people: map[string]string{}, conns: map[string]*conn{}}
	for _, p := range s.People {
		r.people[p.Identity] = p.Role
	}
	cb := &lksdk.RoomCallback{
		OnDisconnected:            func() { r.mu.Lock(); r.gone = true; r.mu.Unlock() },
		OnParticipantDisconnected: r.personLeft,
		ParticipantCallback: lksdk.ParticipantCallback{
			OnTrackPublished:   func(p *lksdk.RemoteTrackPublication, rp *lksdk.RemoteParticipant) { r.subscribe(p, rp) },
			OnTrackSubscribed:  r.record,
			OnTrackUnpublished: r.trackGone,
			OnTrackUnmuted:     r.unmuted,
			OnTrackUnsubscribed: func(_ *webrtc.TrackRemote, p *lksdk.RemoteTrackPublication, rp *lksdk.RemoteParticipant) {
				r.trackGone(p, rp)
			},
		},
	}
	room, err := lksdk.ConnectToRoomWithToken(s.URL, s.Token, cb, lksdk.WithAutoSubscribe(false))
	if err != nil {
		return nil, err
	}
	r.mu.Lock()
	r.room = room
	r.mu.Unlock()
	slog.Info("joined", "session", s.SessionID)
	r.subscribeAll()
	return r, nil
}

func (r *roomRec) setPeople(list []person) {
	r.mu.Lock()
	next := map[string]string{}
	for _, p := range list {
		next[p.Identity] = p.Role
	}
	var removed []string
	for identity := range r.people {
		if _, ok := next[identity]; !ok {
			removed = append(removed, identity)
		}
	}
	added := false
	for identity := range next {
		if _, ok := r.people[identity]; !ok {
			added = true
		}
	}
	r.people = next
	r.mu.Unlock()
	for _, identity := range removed {
		r.stopPerson(identity)
	}
	if added {
		r.subscribeAll()
	}
}

func (r *roomRec) stopPerson(identity string) {
	r.mu.Lock()
	var pubs []*lksdk.RemoteTrackPublication
	var sids []string
	for sid, c := range r.conns {
		if c.identity == identity {
			sids = append(sids, sid)
			for _, t := range c.tracks {
				pubs = append(pubs, t.pub)
			}
		}
	}
	r.mu.Unlock()
	for _, p := range pubs {
		_ = p.SetSubscribed(false)
	}
	for _, sid := range sids {
		r.closeConn(sid)
	}
}

func (r *roomRec) subscribeAll() {
	for _, rp := range r.room.GetRemoteParticipants() {
		for _, p := range rp.TrackPublications() {
			if pub, ok := p.(*lksdk.RemoteTrackPublication); ok {
				r.subscribe(pub, rp)
			}
		}
	}
}

// subscribe asks for the microphone and the camera of a person in the plan,
// and for nothing else: other people did not agree, or are the agent.
func (r *roomRec) subscribe(p *lksdk.RemoteTrackPublication, rp *lksdk.RemoteParticipant) {
	if s := p.Source(); s != livekit.TrackSource_CAMERA && s != livekit.TrackSource_MICROPHONE {
		return
	}
	r.mu.Lock()
	role, ok := r.people[rp.Identity()]
	if !ok {
		r.mu.Unlock()
		return
	}
	c := r.conns[rp.SID()]
	if c == nil {
		c = &conn{identity: rp.Identity(), tracks: map[string]*track{},
			dir: filepath.Join(r.cfg.spool, r.sessionID, fmt.Sprintf("%s_%d_%s", role, time.Now().UnixMilli(), rp.SID()))}
		if err := os.MkdirAll(c.dir, 0o700); err != nil {
			slog.Error("spool folder", "error", err)
			r.mu.Unlock()
			return
		}
		r.conns[rp.SID()] = c
	}
	if c.closed || c.tracks[p.SID()] != nil {
		r.mu.Unlock()
		return
	}
	c.tracks[p.SID()] = &track{pub: p, since: time.Now()}
	r.mu.Unlock()
	if p.Kind() == lksdk.TrackKindVideo {
		_ = p.SetVideoQuality(livekit.VideoQuality_HIGH)
	}
	if err := p.SetSubscribed(true); err != nil {
		slog.Warn("subscribe", "session", r.sessionID, "error", err)
	}
}

func (r *roomRec) record(t *webrtc.TrackRemote, p *lksdk.RemoteTrackPublication, rp *lksdk.RemoteParticipant) {
	r.mu.Lock()
	defer r.mu.Unlock()
	c := r.conns[rp.SID()]
	if c == nil || c.closed || c.tracks[p.SID()] == nil {
		return
	}
	entry := c.tracks[p.SID()]
	w, err := newTrackWriter(t, rp, c.dir, p.SID())
	if err != nil {
		entry.failed = true // healthy() reports it, and LiveKit records this person
		slog.Error("track not recorded", "session", r.sessionID, "error", err)
		return
	}
	entry.writer = w
	c.wg.Add(1)
	go func() {
		defer c.wg.Done()
		if err := w.run(); err != nil {
			slog.Error("track writer", "session", r.sessionID, "error", err)
			r.mu.Lock()
			entry.failed = true
			r.mu.Unlock()
		}
	}()
}

func (r *roomRec) trackGone(p *lksdk.RemoteTrackPublication, rp *lksdk.RemoteParticipant) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if c := r.conns[rp.SID()]; c != nil {
		delete(c.tracks, p.SID())
	}
}

func (r *roomRec) unmuted(p lksdk.TrackPublication, rp lksdk.Participant) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if c := r.conns[rp.SID()]; c != nil && c.tracks[p.SID()] != nil {
		c.tracks[p.SID()].since = time.Now()
	}
}

func (r *roomRec) personLeft(rp *lksdk.RemoteParticipant) { r.closeConn(rp.SID()) }

// closeConn ends the files of one connection and gives them to the finisher.
func (r *roomRec) closeConn(sid string) {
	r.mu.Lock()
	c := r.conns[sid]
	if c == nil || c.closed {
		r.mu.Unlock()
		return
	}
	c.closed = true
	delete(r.conns, sid)
	for _, t := range c.tracks {
		if t.writer != nil {
			t.writer.stop()
		}
	}
	r.mu.Unlock()
	go func() {
		c.wg.Wait()
		r.files.add(c.dir)
	}()
}

// healthy lists the people whose media reaches the disk. A person with no
// track, or with all tracks muted, is healthy: there is nothing to save.
func (r *roomRec) healthy() []string {
	r.mu.Lock()
	defer r.mu.Unlock()
	ok := []string{}
	if r.room == nil || r.gone {
		return ok
	}
	now := time.Now()
	present := map[string]string{} // identity -> sid
	for _, rp := range r.room.GetRemoteParticipants() {
		present[rp.Identity()] = rp.SID()
	}
	for identity := range r.people {
		sid, here := present[identity]
		if !here {
			continue
		}
		r.lastHuman = now
		if c := r.conns[sid]; c == nil || c.healthy(now) {
			ok = append(ok, identity)
		}
	}
	return ok
}

func (c *conn) healthy(now time.Time) bool {
	live, fresh := 0, false
	for _, t := range c.tracks {
		if t.failed {
			return false
		}
		if t.pub.IsMuted() {
			continue
		}
		live++
		var last time.Time
		if t.writer != nil {
			last = t.writer.lastFrame()
		}
		if last.IsZero() && now.Sub(t.since) > firstFrameGrace {
			return false // this track never gave a frame
		}
		if now.Sub(last) < silenceLimit || now.Sub(t.since) <= firstFrameGrace {
			fresh = true
		}
	}
	return live == 0 || fresh
}

// ended is true when the room is gone, empty or too old.
func (r *roomRec) ended() bool {
	r.healthy() // refreshes lastHuman
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.gone || time.Since(r.lastHuman) > aloneLimit || time.Since(r.started) > r.cfg.maxCall
}

func (r *roomRec) close() {
	r.mu.Lock()
	var sids []string
	for sid := range r.conns {
		sids = append(sids, sid)
	}
	r.mu.Unlock()
	for _, sid := range sids {
		r.closeConn(sid)
	}
	r.room.Disconnect()
	slog.Info("left", "session", r.sessionID)
}
