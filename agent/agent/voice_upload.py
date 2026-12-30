"""Send the saved agent voice to the backend (#2632).

One thread in the worker's main process looks at ``AGENT_VOICE_DIR``. A folder
whose lock is free belongs to a job that ended, was killed, or ran before a
restart. The thread builds one file with the real pauses between the sentences,
sends it to the backend with the service key, and deletes the folder.

The folder goes only when the backend has the file, or says that it must not
have it (session purged, no consent), or after ``MAX_AGE_SECONDS``.
"""

from __future__ import annotations

import fcntl
import json
import logging
import shutil
import subprocess
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx

from .voice_tap import AUDIO, INDEX, TMP_PREFIX

logger = logging.getLogger("support-agent.voice")

ENCODED = "voice.m4a"
SCAN_SECONDS = 15.0
MAX_AGE_SECONDS = 7 * 86400
MAX_BACKOFF_SECONDS = 3600.0
REPORT_AFTER_ATTEMPTS = 3
ENCODE_TIMEOUT_SECONDS = 900
CHUNK = 256 * 1024
# The backend's final answers. All others (also 401 and 404 while a deploy
# runs) are tried again.
FINAL_STATUS = {409, 410, 413, 422}


@dataclass
class Segment:
    offset: int
    size: int = 0
    start: float | None = None
    played: float | None = None
    pauses: list[tuple[float, float]] = field(default_factory=list)


@dataclass
class Timeline:
    rate: int
    channels: int
    segments: list[Segment]

    @property
    def frame_bytes(self) -> int:
        return 2 * self.channels

    @property
    def started_at(self) -> float:
        start = self.segments[0].start
        assert start is not None
        return start

    def _bytes(self, seconds: float) -> int:
        return max(0, round(seconds * self.rate)) * self.frame_bytes

    def pieces(self) -> Iterator[tuple[str, int, int]]:
        """``("silence", 0, size)`` and ``("audio", offset, size)`` in order."""
        position = 0
        for seg in self.segments:
            assert seg.start is not None and seg.played is not None
            gap = self._bytes(seg.start - self.started_at) - position
            if gap > 0:
                yield "silence", 0, gap
                position += gap
            left = min(seg.size, self._bytes(seg.played))
            left -= left % self.frame_bytes
            offset = seg.offset
            spoken = paused = 0.0
            for start, end in seg.pauses:
                before = self._bytes(max(0.0, start - seg.start - paused - spoken))
                before = min(before, left)
                if before:
                    yield "audio", offset, before
                silence = self._bytes(end - max(start, seg.start))
                if silence:
                    yield "silence", 0, silence
                offset += before
                left -= before
                position += before + silence
                spoken += before / self.frame_bytes / self.rate
                paused += max(0.0, end - max(start, seg.start))
            if left:
                yield "audio", offset, left
                position += left


def read_timeline(folder: Path) -> Timeline | None:
    """None if the caller heard nothing."""
    rate = channels = 0
    segments: dict[int, Segment] = {}
    last_seen: dict[int, float] = {}
    for line in (folder / INDEX).read_bytes().splitlines():
        try:
            ev = json.loads(line)
            kind = ev["ev"]
        except (ValueError, KeyError, TypeError):
            continue  # a kill can cut the last line
        if kind == "format":
            rate, channels = ev["rate"], ev["channels"]
        elif kind == "tick":
            # The tick belongs to the segment that plays, the oldest without an end.
            playing = [n for n, s in segments.items() if s.played is None]
            if playing:
                last_seen[min(playing)] = ev["at"]
        elif kind == "open":
            segments[ev["seg"]] = Segment(offset=ev["offset"])
        elif (seg := segments.get(ev["seg"])) is None:
            continue
        elif kind == "start":
            seg.start = ev["at"]
        elif kind == "pause":
            seg.pauses.append((ev["start"], ev["end"]))
        elif kind == "end":
            seg.played = ev["played"]
            if seg.start is None and seg.played > 0:
                seg.start = ev["at"] - seg.played
    ordered = [segments[k] for k in sorted(segments)]
    total = (folder / AUDIO).stat().st_size
    ends = [s.offset for s in ordered[1:]] + [total]
    for number, (seg, end) in enumerate(zip(ordered, ends, strict=True), start=1):
        seg.size = max(0, end - seg.offset)
        if seg.played is None and seg.start is not None:
            # Killed in the middle: the caller heard it until the last tick.
            heard = last_seen.get(number, seg.start) - seg.start
            seg.played = max(0.0, heard - sum(e - s for s, e in seg.pauses))
    heard_segments = [s for s in ordered if s.start is not None and s.played and s.size]
    heard_segments.sort(key=lambda s: s.start or 0.0)
    if not rate or not heard_segments:
        return None
    return Timeline(rate, channels, heard_segments)


def encode(folder: Path, timeline: Timeline) -> int:
    """Write ``voice.m4a`` and return its length in milliseconds. The low
    priority keeps the CPU for the calls."""
    tmp = folder / f"tmp-{ENCODED}"
    command = [
        "nice", "-n", "19", "ffmpeg", "-v", "error", "-nostdin", "-y",
        "-f", "s16le", "-ar", str(timeline.rate), "-ac", str(timeline.channels), "-i", "pipe:0",
        "-ac", "1", "-c:a", "aac", "-b:a", "48k", "-movflags", "+faststart", "-f", "mp4", str(tmp),
    ]  # fmt: skip
    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
    watchdog = threading.Timer(ENCODE_TIMEOUT_SECONDS, proc.kill)
    watchdog.start()
    size = 0
    try:
        assert proc.stdin is not None
        with open(folder / AUDIO, "rb") as audio:
            for kind, offset, length in timeline.pieces():
                size += length
                if kind == "audio":
                    audio.seek(offset)
                while length > 0:
                    n = min(length, CHUNK)
                    data = audio.read(n) if kind == "audio" else bytes(n)
                    if len(data) < n:
                        data += bytes(n - len(data))
                    proc.stdin.write(data)
                    length -= n
        proc.stdin.close()
        if proc.wait() != 0:
            raise RuntimeError(f"ffmpeg exit code {proc.returncode}")
    finally:
        watchdog.cancel()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    tmp.rename(folder / ENCODED)
    return int(size / timeline.frame_bytes / timeline.rate * 1000)


class VoiceUploader:
    def __init__(self, settings, *, client: httpx.Client | None = None) -> None:
        self._root = Path(settings.agent_voice_dir)
        self._http = client or httpx.Client(
            base_url=settings.backend_url.rstrip("/"),
            headers={"X-Service-Key": settings.service_api_key},
            timeout=120.0,
        )
        self._attempts: dict[str, tuple[int, float]] = {}  # folder: tries, next try

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self._loop, name="voice-uploader", daemon=True)
        thread.start()
        return thread

    def _loop(self) -> None:
        while True:
            try:
                self.scan()
            except Exception:
                logger.exception("agent voice scan failed")
            time.sleep(SCAN_SECONDS)

    def scan(self) -> None:
        if not self._root.is_dir():
            return
        for folder in sorted(self._root.iterdir()):
            if not folder.is_dir():
                continue
            if folder.name.startswith(TMP_PREFIX):
                if time.time() - folder.stat().st_mtime > 3600:
                    shutil.rmtree(folder, ignore_errors=True)
                continue
            tries, not_before = self._attempts.get(folder.name, (0, 0.0))
            if time.monotonic() < not_before:
                continue
            try:
                with open(folder / INDEX, "rb") as index:
                    try:
                        fcntl.flock(index, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue  # the call is live
                    done = self._send(folder)
            except Exception as exc:  # noqa: BLE001 -- tried again later
                done = False
                logger.warning("agent voice %s not sent: %s", folder.name, type(exc).__name__)
            if done:
                shutil.rmtree(folder, ignore_errors=True)
                self._attempts.pop(folder.name, None)
                continue
            tries += 1
            wait = min(SCAN_SECONDS * 2**tries, MAX_BACKOFF_SECONDS)
            self._attempts[folder.name] = (tries, time.monotonic() + wait)
            if tries == REPORT_AFTER_ATTEMPTS:
                self._report(folder, "upload_failed")
            if time.time() - folder.stat().st_mtime > MAX_AGE_SECONDS:
                logger.error("agent voice %s deleted: too old", folder.name)
                self._report(folder, "upload_expired")
                shutil.rmtree(folder, ignore_errors=True)
                self._attempts.pop(folder.name, None)

    def _send(self, folder: Path) -> bool:
        """True if the folder is not needed any more."""
        session_id, _, recording_id = folder.name.partition("_")
        timeline = read_timeline(folder)
        if timeline is None:
            return True
        length_file = folder / "length"
        encoded = folder / ENCODED
        if not encoded.exists() or not length_file.exists():
            length_file.write_text(str(encode(folder, timeline)))
        started_at = datetime.fromtimestamp(timeline.started_at, UTC).isoformat()
        with open(encoded, "rb") as body:
            response = self._http.put(
                f"/v1/sessions/{session_id}/agent-voice/{recording_id}",
                params={"started_at": started_at, "duration_ms": length_file.read_text()},
                content=body,
                headers={
                    "Content-Type": "audio/mp4",
                    "Content-Length": str(encoded.stat().st_size),
                },
            )
        if response.is_success:
            logger.info("agent voice of session %s sent", session_id)
            return True
        logger.warning("agent voice of session %s: HTTP %d", session_id, response.status_code)
        if response.status_code not in FINAL_STATUS:
            return False
        if response.status_code != 410:  # 410: the session data is deleted
            self._report(folder, f"upload_refused:{response.status_code}")
        return True

    def _report(self, folder: Path, code: str) -> None:
        session_id, _, recording_id = folder.name.partition("_")
        try:
            self._http.post(
                f"/v1/sessions/{session_id}/failures",
                json={
                    "failures": [
                        {
                            # The backend removes this row if the file arrives later.
                            "client_failure_id": f"{recording_id}:upload",
                            "type": "recording_failed",
                            "occurred_at": datetime.now(UTC).isoformat(),
                            "detail": {"kind": "agent_voice", "role": "agent", "code": code},
                        }
                    ]
                },
                timeout=10.0,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("agent voice failure not reported: %s", type(exc).__name__)
