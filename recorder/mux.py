"""Build normal media files from the .rec files of one connection (#2635).

    python mux.py <folder>      -> files in <folder>, JSON list on stdout

One person, one connection: every video frame and every audio packet is copied,
nothing is encoded again. H.264 goes to MP4, VP8 to WebM, and audio without
video to WebM.

* A new file starts when the video changes its size (a turned phone, or WebRTC
  that adapts to the network), because players show such a change wrongly.
* Opus sends no packets while a person is silent. Players then lose the lip
  sync, so the holes get silent Opus packets.
* The time of a frame is its RTP time, placed on the wall clock by the packets
  with the shortest delay. Camera and microphone have separate RTP clocks, and
  both then use the clock of this machine.
"""

from __future__ import annotations

import hashlib
import io
import json
import struct
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import BinaryIO

import av

HEAD = struct.Struct("<QII")
SILENCE = b"\xf8\xff\xfe"  # Opus: 20 ms of silence, mono
SILENCE_S = 0.02
MIN_SIDE = 16  # LiveKit ends a video with tiny black frames
DRIFT_WINDOW_S = 60.0


@dataclass
class Packet:
    rtp: int  # unwrapped RTP time from the start of the track
    arrival: float
    parts: list[tuple[int, int]]  # (offset, length) in the .rec file
    size: tuple[int, int] | None = None  # of a key frame
    at: float = 0.0  # wall clock, seconds


@dataclass
class Track:
    path: Path
    mime: str
    clock: int
    packets: list[Packet] = field(default_factory=list)


# --- key frames ---------------------------------------------------------------


class _Bits:
    def __init__(self, data: bytes) -> None:
        self.n = int.from_bytes(data, "big")
        self.left = len(data) * 8

    def u(self, count: int) -> int:
        self.left -= count
        if self.left < 0:
            raise ValueError("short SPS")
        return (self.n >> self.left) & ((1 << count) - 1)

    def ue(self) -> int:
        zeros = 0
        while self.u(1) == 0:
            zeros += 1
            if zeros > 32:
                raise ValueError("bad SPS")
        return (1 << zeros) - 1 + self.u(zeros)

    def se(self) -> int:
        v = self.ue()
        return (v + 1) // 2 if v & 1 else -(v // 2)


def h264_size(sps: bytes) -> tuple[int, int]:
    """Picture size from an SPS NAL unit (without the start code)."""
    b = _Bits(sps[1:].replace(b"\0\0\3", b"\0\0"))
    profile = b.u(8)
    b.u(16)
    b.ue()
    chroma = 1
    if profile in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135):
        chroma = b.ue()
        if chroma == 3:
            b.u(1)
        b.ue()
        b.ue()
        b.u(1)
        if b.u(1):  # scaling lists
            for i in range(8 if chroma != 3 else 12):
                if b.u(1):
                    last = nxt = 8
                    for _ in range(16 if i < 6 else 64):
                        if nxt:
                            nxt = (last + b.se()) % 256
                        last = nxt or last
    b.ue()
    order = b.ue()
    if order == 0:
        b.ue()
    elif order == 1:
        b.u(1)
        b.se()
        b.se()
        for _ in range(b.ue()):
            b.se()
    b.ue()
    b.u(1)
    width = (b.ue() + 1) * 16
    height = b.ue() + 1
    frames_only = b.u(1)
    height *= 16 * (2 - frames_only)
    if not frames_only:
        b.u(1)
    b.u(1)
    if b.u(1):
        left, right, top, bottom = b.ue(), b.ue(), b.ue(), b.ue()
        x = 2 if chroma in (1, 2) else 1
        y = (2 if chroma == 1 else 1) * (2 - frames_only)
        width -= (left + right) * x
        height -= (top + bottom) * y
    return width, height


def key_frame_size(mime: str, data: bytes) -> tuple[int, int] | None:
    """Size if ``data`` starts a key frame, else None."""
    if mime == "video/vp8":
        if len(data) < 10 or data[0] & 1 or data[3:6] != b"\x9d\x01\x2a":
            return None
        w, h = struct.unpack_from("<HH", data, 6)
        return w & 0x3FFF, h & 0x3FFF
    # The SPS comes first in the frame; look only there.
    pos = data.find(b"\0\0\1", 0, 64)
    while pos >= 0 and pos + 3 < len(data):
        if data[pos + 3] & 31 == 7:
            end = data.find(b"\0\0\1", pos + 3)
            sps = data[pos + 3 : end if end > 0 else pos + 200]
            try:
                return h264_size(sps)
            except ValueError:
                return None
        pos = data.find(b"\0\0\1", pos + 3, 256)
    return None


# --- reading ------------------------------------------------------------------


def read_track(path: Path) -> Track | None:
    """Index of one .rec file. The payload stays on disk."""
    total = path.stat().st_size
    with path.open("rb") as f:
        try:
            head = json.loads(f.readline())
        except ValueError:
            return None  # killed before the first flush
        track = Track(path, head["mime"], head["clock"])
        offset, ext, last = f.tell(), 0, None
        while offset + HEAD.size <= total:
            arrival, rtp, length = HEAD.unpack(f.read(HEAD.size))
            offset += HEAD.size
            if offset + length > total:
                break  # torn by a kill
            ext += 0 if last is None else (rtp - last + 2**31) % 2**32 - 2**31
            size = None
            if track.mime.startswith("video"):
                size = key_frame_size(track.mime, f.read(min(length, 1024)))
            f.seek(offset + length)
            if last == rtp and track.packets:
                # H.264: SPS and PPS come before their frame, with the same time.
                prev = track.packets[-1]
                prev.parts.append((offset, length))
                prev.size = prev.size or size
            elif not track.packets or ext > track.packets[-1].rtp:
                track.packets.append(Packet(ext, arrival / 1e9, [(offset, length)], size))
            last = rtp
            offset += length
    if track.packets:
        _place_on_wall_clock(track)
    return track


def _place_on_wall_clock(track: Track) -> None:
    """``at`` = RTP time + offset. The smallest delay in a window is the offset;
    a line through the windows follows the drift between the two clocks."""
    lows: dict[int, tuple[float, float]] = {}
    # The tiny frames at the end of a video have invented times.
    real, tiny = [], False
    for p in track.packets:
        if p.size is not None:
            tiny = min(p.size) <= MIN_SIDE
        if not tiny:
            real.append(p)
    for p in real or track.packets:
        t = p.rtp / track.clock
        w, delay = int(t // DRIFT_WINDOW_S), p.arrival - t
        if w not in lows or delay < lows[w][1]:
            lows[w] = (t, delay)
    points = list(lows.values())
    base = min(d for _, d in points)
    slope = 0.0
    if len(points) >= 3:
        mt = sum(t for t, _ in points) / len(points)
        md = sum(d - base for _, d in points) / len(points)
        var = sum((t - mt) ** 2 for t, _ in points)
        slope = sum((t - mt) * (d - base - md) for t, d in points) / var
        # A crystal is off by less than 0.05 %. More is network delay, not drift.
        slope = max(-5e-4, min(5e-4, slope))
        base = min(d - slope * t for t, d in points)
    for p in track.packets:
        t = p.rtp / track.clock
        p.at = t + base + slope * t


# --- writing ------------------------------------------------------------------


def video_runs(tracks: list[Track]) -> list[tuple[Track, list[Packet]]]:
    """Parts of the video with one size, each from a key frame on."""
    runs: list[tuple[Track, list[Packet]]] = []
    for track in tracks:
        size: tuple[int, int] | None = None
        for p in track.packets:
            if p.size is not None and p.size != size:
                size = p.size
                if min(size) > MIN_SIDE:
                    runs.append((track, []))
            if size is not None and min(size) > MIN_SIDE:
                runs[-1][1].append(p)
    runs.sort(key=lambda r: r[1][0].at)
    return runs


def opus_seconds(packet: bytes) -> float:
    if not packet:
        return 0.0
    config, code = packet[0] >> 3, packet[0] & 3
    frame: float
    if config < 12:
        frame = (10, 20, 40, 60)[config & 3]
    elif config < 16:
        frame = (10, 20)[config & 1]
    else:
        frame = (2.5, 5, 10, 20)[config & 3]
    count = 1 if code == 0 else 2 if code < 3 else (packet[1] & 63 if len(packet) > 1 else 0)
    return frame * count / 1000


def _opus_template() -> io.BytesIO:
    """A tiny Ogg file; only its stream header is used."""
    buf = io.BytesIO()
    with av.open(buf, "w", format="ogg") as out:
        stream = out.add_stream("libopus", rate=48000, layout="stereo")
        frame = av.AudioFrame(format="s16", layout="stereo", samples=960)
        frame.sample_rate, frame.pts = 48000, 0
        for plane in frame.planes:
            plane.update(bytes(plane.buffer_size))
        out.mux(stream.encode(frame))
        out.mux(stream.encode(None))
    buf.seek(0)
    return buf


def _video_template(track: Track, first: bytes, size: tuple[int, int]) -> tuple[io.BytesIO, str]:
    if track.mime == "video/h264":
        return io.BytesIO(first), "h264"
    head = struct.pack("<4sHH4sHHIIII", b"DKIF", 0, 32, b"VP80", *size, 90000, 1, 1, 0)
    return io.BytesIO(head + struct.pack("<IQ", len(first), 0) + first), "ivf"


def _payload(f: BinaryIO, p: Packet) -> bytes:
    out = []
    for offset, length in p.parts:
        f.seek(offset)
        out.append(f.read(length))
    return b"".join(out)


def write_file(
    path: Path,
    video: tuple[Track, list[Packet]] | None,
    audio: list[tuple[Track, Packet]],
) -> tuple[float, float]:
    """Write one file. Returns its start on the wall clock and its length."""
    firsts = ([video[1][0].at] if video else []) + ([audio[0][1].at] if audio else [])
    zero = min(firsts)
    end = zero
    handles = {t.path: t.path.open("rb") for t in {id(t): t for t, _ in audio}.values()}
    sources = []
    options = {"movflags": "+faststart"} if path.suffix == ".mp4" else {}
    out = av.open(str(path), "w", options=options)
    try:
        items: list[tuple[float, int, Track, Packet]] = []
        v_stream = a_stream = None
        if video:
            track, packets = video
            handles[track.path] = track.path.open("rb")
            first = _payload(handles[track.path], packets[0])
            assert packets[0].size is not None
            buf, fmt = _video_template(track, first, packets[0].size)
            sources.append(av.open(buf, format=fmt))
            v_stream = out.add_stream_from_template(sources[-1].streams.video[0])
            items += [(p.at, 0, track, p) for p in packets]
        if audio:
            sources.append(av.open(_opus_template(), format="ogg"))
            a_stream = out.add_stream_from_template(sources[-1].streams.audio[0])
            items += [(p.at, 1, t, p) for t, p in audio]
        items.sort(key=lambda i: (i[0], i[1]))

        streams = (v_stream, a_stream)
        last_pts = [-1, -1]

        def mux(kind: int, data: bytes, at: float, key: bool, seconds: float) -> None:
            nonlocal end
            rate = 90000 if kind == 0 else 48000
            pts = max(round((at - zero) * rate), last_pts[kind] + 1)
            last_pts[kind] = pts
            packet = av.Packet(data)
            packet.time_base = Fraction(1, rate)
            if stream := streams[kind]:
                packet.stream = stream
            packet.pts = packet.dts = pts
            packet.is_keyframe = key
            if seconds:
                packet.duration = round(seconds * rate)
            out.mux(packet)
            end = max(end, at + seconds)

        sound_end: float | None = zero if audio else None
        for at, kind, track, p in items:
            if sound_end is not None:
                while at - sound_end >= SILENCE_S - 0.001:
                    mux(1, SILENCE, sound_end, True, SILENCE_S)
                    sound_end += SILENCE_S
            data = _payload(handles[track.path], p)
            if kind == 0:
                mux(0, data, at, p.size is not None, 0.0)
                continue
            seconds = opus_seconds(data)
            if not seconds:
                continue
            assert sound_end is not None
            # Follow the real time, but never put two packets on one place.
            at = max(at, sound_end - SILENCE_S / 2)
            mux(1, data, at, True, seconds)
            sound_end = at + seconds
    finally:
        out.close()
        for f in [*sources, *handles.values()]:
            f.close()
    return zero, end - zero


def build(folder: Path) -> list[dict]:
    tracks = [t for p in sorted(folder.glob("*.rec")) if (t := read_track(p)) and t.packets]
    runs = video_runs([t for t in tracks if t.mime.startswith("video")])
    sound = sorted(
        ((t, p) for t in tracks if t.mime == "audio/opus" for p in t.packets),
        key=lambda i: i[1].at,
    )
    result = []
    for i in range(max(1, len(runs))):
        video = runs[i] if runs else None
        # The first file takes all earlier sound, the last file all later sound.
        begin = runs[i][1][0].at if runs and i > 0 else float("-inf")
        stop = runs[i + 1][1][0].at if i + 1 < len(runs) else float("inf")
        audio = [s for s in sound if begin <= s[1].at < stop]
        if not video and not audio:
            continue
        mp4 = video is not None and video[0].mime == "video/h264"
        name = f"part{i:03d}.{'mp4' if mp4 else 'webm'}"
        start, seconds = write_file(folder / name, video, audio)
        result.append(
            {
                "file": name,
                # The same after a retry, so that the backend stores it once.
                "id": hashlib.sha256(f"{folder.name}/{i}".encode()).hexdigest()[:32],
                "mime_type": "video/mp4" if mp4 else "video/webm" if video else "audio/webm",
                "started_at": datetime.fromtimestamp(start, UTC).isoformat(timespec="milliseconds"),
                "duration_ms": max(1, round(seconds * 1000)),
            }
        )
    return result


if __name__ == "__main__":
    json.dump(build(Path(sys.argv[1])), sys.stdout)
