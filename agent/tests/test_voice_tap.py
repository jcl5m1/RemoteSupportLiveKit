"""The agent's own voice as a file (#2632)."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
from livekit import rtc
from livekit.agents.voice import io

from agent import voice_tap
from agent.voice_tap import AUDIO, INDEX, VoiceTap, VoiceWriter
from agent.voice_upload import VoiceUploader, encode, read_timeline

RATE = 24000
SESSION = "0b9d1c1e-0000-4000-8000-000000000001"
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


def _settings(root, **kw):
    return SimpleNamespace(
        **{
            "agent_voice_dir": str(root),
            "agent_voice_max_mb": 10,
            "agent_voice_spool_max_mb": 100,
            "agent_voice_min_free_mb": 0,
            "backend_url": "http://backend",
            "service_api_key": "k",
            **kw,
        }
    )


class _Speaker(io.AudioOutput):
    """The end of the chain. The test decides when the playback happens."""

    def __init__(self) -> None:
        super().__init__(
            label="speaker",
            capabilities=io.AudioOutputCapabilities(pause=True),
            sample_rate=RATE,
        )
        self.frames = 0

    async def capture_frame(self, frame) -> None:
        await super().capture_frame(frame)
        self.frames += 1

    def flush(self) -> None:
        super().flush()

    def clear_buffer(self) -> None:
        pass


def _frame(value: int, seconds: float = 0.1) -> rtc.AudioFrame:
    n = int(RATE * seconds)
    return rtc.AudioFrame(np.full(n, value, np.int16).tobytes(), RATE, 1, n)


def _tap(root, allowed=lambda: True, **kw):
    codes: list[str] = []
    writer = VoiceWriter(SESSION, _settings(root, **kw), on_error=codes.append)
    speaker = _Speaker()
    return VoiceTap(speaker, writer, allowed=allowed), speaker, writer, codes


async def _say(tap, speaker, value, *, seconds=1.0, start, played=None, interrupted=False):
    for _ in range(round(seconds * 10)):
        await tap.capture_frame(_frame(value))
    speaker.on_playback_started(created_at=start)
    tap.flush()
    speaker.on_playback_finished(
        playback_position=seconds if played is None else played, interrupted=interrupted
    )


def _folder(root) -> Path:
    (folder,) = [p for p in Path(root).iterdir() if p.is_dir()]
    return folder


def _render(folder) -> np.ndarray:
    timeline = read_timeline(folder)
    pcm = (folder / AUDIO).read_bytes()
    out = b"".join(
        pcm[offset : offset + size] if kind == "audio" else bytes(size)
        for kind, offset, size in timeline.pieces()
    )
    return np.frombuffer(out, np.int16)


async def test_segments_keep_their_real_time(tmp_path):
    tap, speaker, writer, codes = _tap(tmp_path)
    await _say(tap, speaker, 100, start=1000.0)
    await _say(tap, speaker, 200, seconds=2.0, start=1003.0, played=0.5, interrupted=True)
    await _say(tap, speaker, 300, start=1005.0)
    await writer.aclose()
    assert codes == [] and speaker.frames == 40
    folder = _folder(tmp_path)
    assert read_timeline(folder).started_at == 1000.0
    x = _render(folder)
    assert len(x) == 6 * RATE
    assert (x[:RATE] == 100).all()
    assert (x[RATE : 3 * RATE] == 0).all()
    assert (x[3 * RATE : int(3.5 * RATE)] == 200).all()  # cut where the caller heard it
    assert (x[int(3.5 * RATE) : 5 * RATE] == 0).all()
    assert (x[5 * RATE :] == 300).all()


async def test_next_segment_can_arrive_before_the_first_ends(tmp_path):
    tap, speaker, writer, _ = _tap(tmp_path)
    await tap.capture_frame(_frame(100, 1.0))
    speaker.on_playback_started(created_at=1000.0)
    tap.flush()
    await tap.capture_frame(_frame(200, 1.0))
    speaker.on_playback_finished(playback_position=1.0, interrupted=False)
    speaker.on_playback_started(created_at=1002.0)
    tap.flush()
    speaker.on_playback_finished(playback_position=1.0, interrupted=False)
    await writer.aclose()
    x = _render(_folder(tmp_path))
    assert (x[:RATE] == 100).all() and (x[2 * RATE :] == 200).all() and len(x) == 3 * RATE


def test_pause_is_silence_in_the_file(tmp_path):
    folder = tmp_path / f"{SESSION}_X"
    folder.mkdir()
    (folder / AUDIO).write_bytes(np.arange(1, RATE + 1, dtype=np.int16).tobytes())
    events = [
        {"ev": "format", "rate": RATE, "channels": 1},
        {"ev": "open", "seg": 1, "offset": 0},
        {"ev": "start", "seg": 1, "at": 50.0},
        {"ev": "pause", "seg": 1, "start": 50.25, "end": 52.25},
        {"ev": "end", "seg": 1, "at": 53.0, "played": 1.0},
    ]
    (folder / INDEX).write_text("\n".join(map(json.dumps, events)))
    x = _render(folder)
    quarter = RATE // 4
    assert len(x) == 3 * RATE
    assert x[quarter - 1] == quarter and (x[quarter : quarter + 2 * RATE] == 0).all()
    assert x[quarter + 2 * RATE] == quarter + 1


async def test_nothing_is_written_without_consent(tmp_path):
    allowed = [False]
    tap, speaker, writer, codes = _tap(tmp_path, allowed=lambda: allowed[0])
    await _say(tap, speaker, 100, start=1000.0)
    assert list(tmp_path.iterdir()) == []
    allowed[0] = True  # stored later: from the next sentence on
    await _say(tap, speaker, 200, start=1002.0)
    await writer.aclose()
    assert set(_render(_folder(tmp_path))) == {200}
    assert speaker.frames == 20 and codes == []


async def test_segment_that_nobody_heard(tmp_path):
    tap, speaker, writer, _ = _tap(tmp_path)
    await tap.capture_frame(_frame(100))
    tap.flush()
    speaker.on_playback_finished(playback_position=0.0, interrupted=True)
    await _say(tap, speaker, 200, start=1002.0)
    await writer.aclose()
    assert set(_render(_folder(tmp_path))) == {200}


@pytest.mark.parametrize(
    ("limits", "code"),
    [
        ({"agent_voice_max_mb": 0}, "size_limit"),
        ({"agent_voice_min_free_mb": 10**9}, "disk_low"),
    ],
)
async def test_limits_stop_the_file_and_not_the_call(tmp_path, limits, code):
    tap, speaker, writer, codes = _tap(tmp_path, **limits)
    await _say(tap, speaker, 100, start=1000.0)
    await asyncio.sleep(0.2)
    await _say(tap, speaker, 100, start=1002.0)
    await writer.aclose()
    assert codes == [code]
    assert speaker.frames == 20


async def test_spool_limit_counts_all_calls(tmp_path):
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "audio.pcm").write_bytes(bytes(2 * 1024 * 1024))
    tap, speaker, writer, codes = _tap(tmp_path, agent_voice_spool_max_mb=1)
    await _say(tap, speaker, 100, start=1000.0)
    await writer.aclose()
    assert codes == ["spool_full"]


async def test_broken_folder_does_not_stop_the_call(tmp_path):
    blocked = tmp_path / "file"
    blocked.write_text("")
    tap, speaker, writer, codes = _tap(blocked / "voice")
    await _say(tap, speaker, 100, start=1000.0)
    await writer.aclose()
    assert codes == ["NotADirectoryError"] and speaker.frames == 10


async def test_slow_disk_does_not_delay_the_call(tmp_path, monkeypatch):
    monkeypatch.setattr(voice_tap, "MAX_QUEUE_BYTES", 10_000)
    monkeypatch.setattr(VoiceWriter, "_check_disk", lambda self: time.sleep(0.5))
    tap, speaker, writer, codes = _tap(tmp_path)
    t = time.monotonic()
    await _say(tap, speaker, 100, start=1000.0)
    assert time.monotonic() - t < 0.3
    assert codes == ["queue_full"] and speaker.frames == 10
    await writer.aclose()


async def test_attach_never_raises():
    reports = []
    reporter = SimpleNamespace(report=lambda t, **d: reports.append((t, d)))
    session = SimpleNamespace(output=SimpleNamespace(audio=None))
    state = SimpleNamespace(session_id=SESSION, recording_allowed=True)
    assert voice_tap.attach(session, state, _settings(""), reporter) is None
    assert reports == []
    assert voice_tap.attach(session, state, _settings("/nowhere"), reporter) is None
    assert reports[0][0] == "recording_failed" and reports[0][1]["kind"] == "agent_voice"


def test_hard_kill_keeps_the_voice(tmp_path):
    """SIGKILL in the middle of a sentence: the lock is free and the file ends
    at the last tick."""
    script = textwrap.dedent("""
        import asyncio, sys, time
        sys.path.insert(0, "tests")
        from tests.test_voice_tap import _tap, _frame
        async def main():
            tap, speaker, writer, _ = _tap(sys.argv[1])
            for _ in range(100):
                await tap.capture_frame(_frame(100))
            speaker.on_playback_started(created_at=time.time())
            print("speaking", flush=True)
            await asyncio.sleep(60)
        asyncio.run(main())
    """)
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(tmp_path)],
        stdout=subprocess.PIPE,
        cwd=Path(__file__).parents[1],
        env={**os.environ, "PYTHONPATH": "."},
    )
    assert proc.stdout.readline() == b"speaking\n"
    time.sleep(2.5)
    folder = _folder(tmp_path)
    with open(folder / INDEX, "rb") as f, pytest.raises(BlockingIOError):
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    proc.send_signal(signal.SIGKILL)
    proc.wait()
    with open(folder / INDEX, "rb") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with open(folder / INDEX, "ab") as f:
        f.write(b'{"ev": "ti')  # a cut line
    assert 1.0 <= len(_render(folder)) / RATE <= 3.0


# --- upload -----------------------------------------------------------------


class _Backend:
    def __init__(self, *statuses: int) -> None:
        self.statuses = list(statuses)
        self.uploads: list[httpx.Request] = []
        self.failures: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        request.read()
        if request.url.path.endswith("/failures"):
            self.failures += json.loads(request.content)["failures"]
            return httpx.Response(200, json={"accepted": 1})
        self.uploads.append(request)
        return httpx.Response(self.statuses.pop(0) if self.statuses else 200, json={})


def _uploader(root, backend) -> VoiceUploader:
    client = httpx.Client(transport=httpx.MockTransport(backend), base_url="http://backend")
    return VoiceUploader(_settings(root), client=client)


async def _recorded(root) -> VoiceWriter:
    tap, speaker, writer, _ = _tap(root)
    await _say(tap, speaker, 3000, start=1000.25)
    await _say(tap, speaker, 3000, start=1003.0)
    return writer


@needs_ffmpeg
async def test_upload_after_the_call_and_not_before(tmp_path):
    writer = await _recorded(tmp_path)
    await asyncio.sleep(0.2)
    backend = _Backend()
    uploader = _uploader(tmp_path, backend)
    uploader.scan()
    assert backend.uploads == []  # the call is live
    await writer.aclose()
    uploader.scan()
    (request,) = backend.uploads
    assert request.url.path.startswith(f"/v1/sessions/{SESSION}/agent-voice/")
    assert request.url.params["started_at"] == "1970-01-01T00:16:40.250000+00:00"
    assert int(request.url.params["duration_ms"]) == 3750
    assert request.content[4:8] == b"ftyp"
    assert list(tmp_path.iterdir()) == []


@needs_ffmpeg
async def test_failed_upload_is_tried_again_and_reported(tmp_path):
    await (await _recorded(tmp_path)).aclose()
    backend = _Backend(503, 404, 401)
    uploader = _uploader(tmp_path, backend)
    for n in range(1, 4):
        uploader.scan()
        uploader.scan()  # waits: no new try
        assert len(backend.uploads) == n and _folder(tmp_path)
        uploader._attempts = {k: (tries, 0.0) for k, (tries, _) in uploader._attempts.items()}
    (failure,) = backend.failures
    assert failure["type"] == "recording_failed"
    assert failure["detail"] == {"kind": "agent_voice", "role": "agent", "code": "upload_failed"}
    uploader.scan()
    assert list(tmp_path.iterdir()) == []


@needs_ffmpeg
@pytest.mark.parametrize(("status", "reported"), [(410, 0), (409, 1), (413, 1)])
async def test_final_refusal_deletes_the_voice(tmp_path, status, reported):
    await (await _recorded(tmp_path)).aclose()
    backend = _Backend(status)
    _uploader(tmp_path, backend).scan()
    assert list(tmp_path.iterdir()) == []
    assert len(backend.failures) == reported


@needs_ffmpeg
async def test_old_voice_is_deleted(tmp_path):
    await (await _recorded(tmp_path)).aclose()
    backend = _Backend(503)
    folder = _folder(tmp_path)
    uploader = _uploader(tmp_path, backend)
    encode(folder, read_timeline(folder))
    (folder / "length").write_text("3750")
    os.utime(folder, (1, 1))
    uploader.scan()
    assert list(tmp_path.iterdir()) == []
    assert backend.failures[0]["detail"]["code"] == "upload_expired"
