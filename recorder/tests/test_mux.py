"""mux.py on synthetic tracks: a white flash and a beep at every full second."""

from __future__ import annotations

import json
import sys
from fractions import Fraction
from pathlib import Path

import av
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))
import mux  # noqa: E402

T0 = 1_800_000_000.0  # wall clock of second 0
CODECS = {"video/h264": "libx264", "video/vp8": "libvpx"}


def write_rec(path: Path, mime: str, clock: int, frames: list[tuple[float, float, bytes]]) -> None:
    """frames: (media time, arrival, payload). The RTP time wraps in the file."""
    with path.open("wb") as f:
        f.write(json.dumps({"mime": mime, "clock": clock}).encode() + b"\n")
        for t, arrival, data in frames:
            rtp = (2**32 - 90_000 + round(t * clock)) % 2**32
            f.write(mux.HEAD.pack(round(arrival * 1e9), rtp, len(data)) + data)


def video(mime: str, start: float, end: float, size=(320, 240), delay=0.03, drift=0.0):
    enc = av.CodecContext.create(CODECS[mime], "w")
    enc.width, enc.height = size
    enc.pix_fmt, enc.time_base, enc.framerate = "yuv420p", Fraction(1, 90_000), Fraction(25)
    enc.gop_size, enc.max_b_frames = 50, 0
    enc.options = {"tune": "zerolatency"} if mime == "video/h264" else {"deadline": "realtime"}
    out = []
    for n in range(round(start * 25), round(end * 25)):
        t = n / 25
        level = 235 if t % 1 < 0.1 else 60
        frame = av.VideoFrame.from_ndarray(
            np.full((size[1] * 3 // 2, size[0]), level, np.uint8), format="yuv420p"
        )
        frame.pts = round(t * 90_000)
        out += [(t, T0 + t * (1 + drift) + delay, bytes(p)) for p in enc.encode(frame)]
    return out


def audio(start: float, end: float, delay=0.02, talk=lambda t: True):
    enc = av.CodecContext.create("libopus", "w")
    enc.sample_rate, enc.layout, enc.format = 48000, "mono", "s16"
    enc.options = {"application": "lowdelay"}
    out = []
    for n in range(round(start * 50), round(end * 50)):
        t = n / 50 + np.arange(960) / 48000
        tone = np.where(t % 1 < 0.1, np.sin(2 * np.pi * 880 * t) * 12000, 0).astype(np.int16)
        frame = av.AudioFrame.from_ndarray(tone[None], format="s16", layout="mono")
        frame.sample_rate, frame.pts = 48000, n * 960
        for p in enc.encode(frame):
            if talk(n / 50):
                out.append((n / 50, T0 + n / 50 + delay, bytes(p)))
    return out


def events(path: Path) -> tuple[list[float], list[float], set[tuple[int, int]]]:
    flashes, beeps, sizes = [], [], set()
    with av.open(str(path)) as f:
        lit = False
        if f.streams.video:
            for frame in f.decode(video=0):
                sizes.add((frame.width, frame.height))
                bright = frame.to_ndarray(format="gray").mean() > 150
                if bright and not lit:
                    flashes.append(frame.time)
                lit = bright
    with av.open(str(path)) as f:
        last = -9.0
        for frame in f.decode(audio=0) if f.streams.audio else ():
            loud = np.where(np.abs(frame.to_ndarray()).max(axis=0) > 0.1)[0]
            if len(loud):
                t = frame.time + loud[0] / 48000
                if t - last > 0.5:
                    beeps.append(t)
                last = frame.time + loud[-1] / 48000
    return flashes, beeps, sizes


def start_of(item: dict) -> float:
    from datetime import datetime

    return datetime.fromisoformat(item["started_at"]).timestamp() - T0


@pytest.mark.parametrize("mime", ["video/h264", "video/vp8"])
def test_picture_and_sound_match_the_wall_clock(tmp_path, mime) -> None:
    write_rec(tmp_path / "video_a.rec", mime, 90_000, video(mime, 0.5, 6))
    write_rec(tmp_path / "audio_a.rec", "audio/opus", 48_000, audio(0.2, 6))
    (item,) = mux.build(tmp_path)
    assert item["file"].endswith("mp4" if mime == "video/h264" else "webm")
    flashes, beeps, sizes = events(tmp_path / item["file"])
    assert sizes == {(320, 240)}
    assert len(flashes) == len(beeps) == 5
    zero = start_of(item)
    for i, (f, b) in enumerate(zip(flashes, beeps, strict=True), start=1):
        assert zero + f == pytest.approx(i + 0.03, abs=0.01)  # plus the network delay
        assert zero + b == pytest.approx(i + 0.02, abs=0.02)
    assert item["duration_ms"] == pytest.approx(5800, abs=60)


@pytest.mark.parametrize("mime", ["video/h264", "video/vp8"])
def test_a_new_size_starts_a_new_file(tmp_path, mime) -> None:
    frames = video(mime, 0, 3) + video(mime, 3, 6, size=(240, 320)) + video(mime, 6, 6.2, (16, 16))
    write_rec(tmp_path / "video_a.rec", mime, 90_000, frames)
    write_rec(tmp_path / "audio_a.rec", "audio/opus", 48_000, audio(0, 6.2))
    first, second = mux.build(tmp_path)  # the tiny frames at the end make no file
    assert events(tmp_path / first["file"])[2] == {(320, 240)}
    flashes, beeps, sizes = events(tmp_path / second["file"])
    assert sizes == {(240, 320)}
    assert start_of(second) == pytest.approx(3.03, abs=0.03)
    assert len(flashes) == 3 and len(beeps) >= 3
    assert first["id"] != second["id"]
    assert [first, second] == mux.build(tmp_path)  # a retry gives the same ids


def test_the_tiny_last_frames_do_not_move_the_clock(tmp_path) -> None:
    frames = video("video/vp8", 0, 3)
    tiny = [(t, T0 + 3.0, d) for t, _, d in video("video/vp8", 3, 3.2, (16, 16))]
    write_rec(tmp_path / "video_a.rec", "video/vp8", 90_000, frames + tiny)
    (item,) = mux.build(tmp_path)
    assert start_of(item) == pytest.approx(0.03, abs=0.002)


def test_silence_keeps_the_time(tmp_path) -> None:
    """Opus DTX: no packets from 1.5 s to 4.5 s."""
    write_rec(tmp_path / "video_a.rec", "video/vp8", 90_000, video("video/vp8", 0, 7))
    write_rec(
        tmp_path / "audio_a.rec", "audio/opus", 48_000,
        audio(0, 7, talk=lambda t: not 1.5 < t < 4.5),
    )
    (item,) = mux.build(tmp_path)
    with av.open(str(tmp_path / item["file"])) as f:
        times = [p.pts * p.time_base for p in f.demux(audio=0) if p.pts is not None]
    assert max(b - a for a, b in zip(times, times[1:], strict=False)) <= 0.04
    _, beeps, _ = events(tmp_path / item["file"])
    assert [round(start_of(item) + b) for b in beeps] == [0, 1, 5, 6]


def test_audio_only_torn_and_empty_files(tmp_path) -> None:
    write_rec(tmp_path / "audio_a.rec", "audio/opus", 48_000, audio(0, 3))
    data = (tmp_path / "audio_a.rec").read_bytes()
    (tmp_path / "audio_a.rec").write_bytes(data[:-7])  # killed in a write
    (tmp_path / "video_a.rec").write_bytes(b'{"mime": "vid')  # killed before the first flush
    (item,) = mux.build(tmp_path)
    assert item["mime_type"] == "audio/webm"
    assert len(events(tmp_path / item["file"])[1]) == 3


def test_nothing_recorded(tmp_path) -> None:
    write_rec(tmp_path / "video_a.rec", "video/h264", 90_000, [])
    assert mux.build(tmp_path) == []


def test_clock_drift_is_removed(tmp_path) -> None:
    """The camera clock is 200 ppm slow: 0.12 s after 10 minutes."""
    write_rec(
        tmp_path / "v.rec", "video/vp8", 90_000,
        [(t, T0 + t * 1.0002 + 0.03 + (n % 7) * 0.01, b"\x01" * 20)
         for n, t in enumerate(np.arange(0, 600, 0.1))],
    )
    track = mux.read_track(tmp_path / "v.rec")
    last = track.packets[-1]
    assert last.at - T0 == pytest.approx(599.9 * 1.0002 + 0.03, abs=0.01)
