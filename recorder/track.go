package main

import (
	"bufio"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"time"

	lksdk "github.com/livekit/server-sdk-go/v2"
	"github.com/livekit/server-sdk-go/v2/pkg/samplebuilder"
	"github.com/pion/rtp"
	"github.com/pion/rtp/codecs"
	"github.com/pion/webrtc/v4"
)

const flushEvery = 200 * time.Millisecond

// trackWriter appends the encoded frames of one track to a .rec file:
// one JSON line, then records of
//
//	uint64 arrival (Unix ns) | uint32 RTP timestamp | uint32 length | payload
//
// (little endian). A kill loses at most the last flushEvery and one torn
// record, which mux.py skips.
type trackWriter struct {
	t     *webrtc.TrackRemote
	sb    *samplebuilder.SampleBuilder
	f     *os.File
	w     *bufio.Writer
	last  atomic.Int64
	ended atomic.Bool
}

func newTrackWriter(t *webrtc.TrackRemote, rp *lksdk.RemoteParticipant, dir, sid string) (*trackWriter, error) {
	mime := strings.ToLower(t.Codec().MimeType)
	var dep rtp.Depacketizer
	late := uint16(1000)
	kind := "video"
	switch mime {
	case "video/h264":
		dep = &codecs.H264Packet{}
	case "video/vp8":
		dep = &codecs.VP8Packet{}
	case "audio/opus":
		dep, late, kind = &codecs.OpusPacket{}, 200, "audio"
	default:
		return nil, fmt.Errorf("codec %s is not supported", mime)
	}
	w := &trackWriter{t: t}
	w.sb = samplebuilder.New(late, dep, t.Codec().ClockRate, samplebuilder.WithPacketDroppedHandler(func() {
		if kind == "video" {
			rp.WritePLI(t.SSRC()) // a lost frame: ask for a new key frame
		}
	}))
	name := fmt.Sprintf("%s_%s_%d.rec", kind, sid, time.Now().UnixMilli())
	f, err := os.OpenFile(filepath.Join(dir, name), os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600)
	if err != nil {
		return nil, err
	}
	head, err := json.Marshal(map[string]any{"mime": mime, "clock": t.Codec().ClockRate})
	if err != nil {
		return nil, err
	}
	w.f, w.w = f, bufio.NewWriterSize(f, 64<<10)
	_, err = w.w.Write(append(head, '\n'))
	return w, err
}

func (w *trackWriter) lastFrame() time.Time {
	if ns := w.last.Load(); ns != 0 {
		return time.Unix(0, ns)
	}
	return time.Time{}
}

// stop makes run return even if the track stays open.
func (w *trackWriter) stop() {
	w.ended.Store(true)
	_ = w.t.SetReadDeadline(time.Now())
}

func (w *trackWriter) run() (err error) {
	defer func() {
		if e := w.w.Flush(); err == nil {
			err = e
		}
		if e := w.f.Close(); err == nil {
			err = e
		}
	}()
	flushed := time.Now()
	arrival := map[uint32]int64{} // RTP timestamp -> arrival of its first packet
	for !w.ended.Load() {
		pkt, _, readErr := w.t.ReadRTP()
		if readErr != nil {
			return nil // the track ended
		}
		now := time.Now()
		if _, ok := arrival[pkt.Timestamp]; !ok {
			if len(arrival) > 5000 { // frames that never became complete
				clear(arrival)
			}
			arrival[pkt.Timestamp] = now.UnixNano()
		}
		w.sb.Push(pkt)
		for s, ts := w.sb.PopWithTimestamp(); s != nil; s, ts = w.sb.PopWithTimestamp() {
			at, ok := arrival[ts]
			if !ok {
				at = now.UnixNano()
			}
			var head [16]byte
			binary.LittleEndian.PutUint64(head[0:], uint64(at))
			binary.LittleEndian.PutUint32(head[8:], ts)
			binary.LittleEndian.PutUint32(head[12:], uint32(len(s.Data)))
			if _, err := w.w.Write(head[:]); err != nil {
				return err
			}
			if _, err := w.w.Write(s.Data); err != nil {
				return err
			}
			delete(arrival, ts)
			w.last.Store(now.UnixNano())
		}
		if now.Sub(flushed) > flushEvery {
			if err := w.w.Flush(); err != nil {
				return err
			}
			flushed = now
		}
	}
	return nil
}
