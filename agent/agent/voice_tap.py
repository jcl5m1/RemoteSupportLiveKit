"""Save the agent's own voice, with no LiveKit egress (#2632).

``VoiceTap`` sits on top of the session's audio output. It copies each frame to
a writer thread, and it notes when each speech segment starts, pauses and ends.
Nothing here may break or delay a call: the copy goes into a bounded queue, all
file work is in the thread, and any error switches the tap off.

Each job writes one folder in ``AGENT_VOICE_DIR``:

    <session id>_<recording id>/
        audio.pcm     speech only, 16-bit, in capture order
        index.jsonl   the format, then one line for each event, with wall-clock times

The job holds a lock (flock) on ``index.jsonl``. The kernel releases it when the
job ends or is killed. A free lock tells ``voice_upload.py`` that the folder is
complete. The folder must be on a Docker volume, so that a container restart
does not lose it.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import queue
import shutil
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path

from livekit import rtc
from livekit.agents.voice import io
from ulid import ULID

logger = logging.getLogger("support-agent.voice")

INDEX = "index.jsonl"
AUDIO = "audio.pcm"
TMP_PREFIX = ".tmp-"
MAX_QUEUE_BYTES = 32 * 1024 * 1024
TICK_SECONDS = 1.0
MB = 1024 * 1024


class VoiceLimitError(Exception):
    """A size or disk limit stops the recording. The message is the code."""


def spool_bytes(root: Path) -> int:
    total = 0
    for path in root.rglob("*"):
        try:
            total += path.stat().st_size if path.is_file() else 0
        except OSError:  # the uploader removed it
            continue
    return total


class VoiceWriter:
    """Owns the folder of one job. All file work runs in its own thread."""

    def __init__(self, session_id: str, settings, *, on_error: Callable[[str], None]) -> None:
        self._session_id = session_id
        self._root = Path(settings.agent_voice_dir)
        self._max_file = settings.agent_voice_max_mb * MB
        self._max_spool = settings.agent_voice_spool_max_mb * MB
        self._min_free = settings.agent_voice_min_free_mb * MB
        self._on_error = on_error
        self._queue: queue.SimpleQueue[tuple[str, object] | None] = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._queued = 0
        self._thread: threading.Thread | None = None
        self.failed = False

    # --- called from the event loop: never blocks, never raises --------------

    def event(self, **fields) -> None:
        self._put("event", fields, 0)

    def audio(self, data: bytes) -> None:
        self._put("audio", data, len(data))

    def _put(self, kind: str, item: object, size: int) -> None:
        if self.failed:
            return
        with self._lock:
            self._queued += size
            full = self._queued > MAX_QUEUE_BYTES
        if full:  # the disk is much slower than the speech
            self._fail("queue_full")
            return
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="voice-writer", daemon=True)
            self._thread.start()
        self._queue.put((kind, item))

    async def aclose(self) -> None:
        """Finish the files. A slow disk cannot hold the shutdown for long."""
        thread, self._thread = self._thread, None
        if thread is not None:
            self._queue.put(None)
            await asyncio.to_thread(thread.join, 5.0)

    def _fail(self, code: str) -> None:
        if not self.failed:
            self.failed = True
            logger.error("agent voice recording stopped: %s", code)
            self._on_error(code)

    # --- writer thread -------------------------------------------------------

    def _run(self) -> None:
        index = audio = None
        try:
            index, audio = self._open()
            offset = 0
            speaking = 0  # segments that are open and not ended
            last_tick = 0.0
            while True:
                try:
                    item = self._queue.get(timeout=TICK_SECONDS if speaking else None)
                except queue.Empty:
                    item = ("tick", None)
                if item is None:
                    return
                if speaking and time.monotonic() - last_tick >= TICK_SECONDS:
                    # After a hard kill, the last tick shows how much was heard.
                    last_tick = time.monotonic()
                    self._write(index, {"ev": "tick", "at": time.time()})
                kind, value = item
                if kind == "tick":
                    continue
                if kind == "audio":
                    assert isinstance(value, bytes)
                    with self._lock:
                        self._queued -= len(value)
                    if offset + len(value) > self._max_file:
                        raise VoiceLimitError("size_limit")
                    audio.write(value)
                    offset += len(value)
                    continue
                assert isinstance(value, dict)
                if value["ev"] == "open":
                    self._check_disk()
                    value = {**value, "offset": offset}
                    speaking += 1
                elif value["ev"] == "end":
                    speaking -= 1
                self._write(index, value)
        except VoiceLimitError as exc:
            self._fail(str(exc))
        except Exception as exc:
            logger.exception("agent voice writer failed")
            self._fail(type(exc).__name__)
        finally:
            for handle in (audio, index):  # the index last: closing it frees the lock
                if handle is not None:
                    try:
                        handle.close()
                    except OSError:
                        logger.warning("agent voice file did not close cleanly")

    @staticmethod
    def _write(index, event: dict) -> None:
        index.write(json.dumps(event).encode() + b"\n")

    def _check_disk(self) -> None:
        if shutil.disk_usage(self._root).free < self._min_free:
            raise VoiceLimitError("disk_low")
        if spool_bytes(self._root) > self._max_spool:
            raise VoiceLimitError("spool_full")

    def _open(self):
        self._root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._check_disk()
        name = f"{self._session_id}_{ULID()}"
        # The uploader must never see the folder without its lock.
        tmp = self._root / f"{TMP_PREFIX}{name}"
        tmp.mkdir(mode=0o700)
        index = open(tmp / INDEX, "ab", buffering=0)  # noqa: SIM115
        fcntl.flock(index, fcntl.LOCK_EX | fcntl.LOCK_NB)
        audio = open(tmp / AUDIO, "ab", buffering=0)  # noqa: SIM115
        os.rename(tmp, self._root / name)
        return index, audio


class VoiceTap(io.AudioOutput):
    """Audio output that copies what the agent says and passes it on."""

    def __init__(
        self,
        downstream: io.AudioOutput,
        writer: VoiceWriter,
        *,
        allowed: Callable[[], bool],
    ) -> None:
        super().__init__(
            label="VoiceTap",
            next_in_chain=downstream,
            capabilities=io.AudioOutputCapabilities(pause=True),
        )
        self._writer = writer
        self._allowed = allowed
        self._segment = 0
        self._recording = False  # the open segment is recorded
        self._capturing = False
        self._format: tuple[int, int] | None = None
        # Segments that wait for their start and their end, oldest first. None
        # is a segment that is not recorded.
        self._to_start: deque[int | None] = deque()
        self._to_end: deque[int | None] = deque()
        self._pause_start: float | None = None

    @property
    def sample_rate(self) -> int | None:
        return self.next_in_chain.sample_rate if self.next_in_chain else None

    def _safely(self, work: Callable[[], None]) -> None:
        if self._writer.failed:
            return
        try:
            work()
        except Exception as exc:
            logger.exception("agent voice tap failed")
            self._writer._fail(type(exc).__name__)

    async def capture_frame(self, frame: rtc.AudioFrame) -> None:
        self._safely(lambda: self._copy(frame))
        await super().capture_frame(frame)
        if self.next_in_chain:
            await self.next_in_chain.capture_frame(frame)

    def _copy(self, frame: rtc.AudioFrame) -> None:
        if not self._capturing:
            self._capturing = True
            self._recording = self._allowed()
            segment = None
            if self._recording:
                self._segment += 1
                segment = self._segment
                fmt = (frame.sample_rate, frame.num_channels)
                if self._format is None:
                    self._format = fmt
                    self._writer.event(ev="format", rate=fmt[0], channels=fmt[1])
                self._writer.event(ev="open", seg=segment, at=time.time())
            self._to_start.append(segment)
            self._to_end.append(segment)
        if self._recording:
            if (frame.sample_rate, frame.num_channels) != self._format:
                raise ValueError("the audio format changed")
            self._writer.audio(bytes(frame.data.cast("b")))

    def flush(self) -> None:
        self._capturing = False
        super().flush()
        if self.next_in_chain:
            self.next_in_chain.flush()

    def clear_buffer(self) -> None:
        if self.next_in_chain:
            self.next_in_chain.clear_buffer()

    def on_playback_started(self, *, created_at: float) -> None:
        def note() -> None:
            segment = self._to_start.popleft() if self._to_start else None
            if segment is not None:
                self._writer.event(ev="start", seg=segment, at=created_at)

        self._safely(note)
        super().on_playback_started(created_at=created_at)

    def pause(self) -> None:
        if self._pause_start is None:
            self._pause_start = time.time()
        super().pause()

    def resume(self) -> None:
        self._safely(self._note_pause)
        super().resume()

    def _note_pause(self) -> None:
        start, self._pause_start = self._pause_start, None
        if start is not None and self._to_end and self._to_end[0] is not None:
            self._writer.event(ev="pause", seg=self._to_end[0], start=start, end=time.time())

    def on_playback_finished(
        self,
        *,
        playback_position: float,
        interrupted: bool,
        synchronized_transcript: str | None = None,
    ) -> None:
        def note() -> None:
            segment = self._to_end.popleft() if self._to_end else None
            # A segment can end before it starts: nobody heard it.
            if self._to_start and len(self._to_start) > len(self._to_end):
                self._to_start.popleft()
            if segment is not None:
                self._writer.event(
                    ev="end",
                    seg=segment,
                    at=time.time(),
                    played=playback_position,
                    interrupted=interrupted,
                )

        self._safely(note)
        super().on_playback_finished(
            playback_position=playback_position,
            interrupted=interrupted,
            synchronized_transcript=synchronized_transcript,
        )


def attach(session, state, settings, reporter) -> VoiceWriter | None:
    """Start to save the voice of ``session``. Never raises."""
    if not settings.agent_voice_dir:
        return None
    try:
        loop = asyncio.get_running_loop()

        def report(code: str) -> None:  # can come from the writer thread
            loop.call_soon_threadsafe(
                lambda: reporter.report(
                    "recording_failed", kind="agent_voice", role="agent", code=code
                )
            )

        if session.output.audio is None:
            raise RuntimeError("the session has no audio output")
        writer = VoiceWriter(state.session_id, settings, on_error=report)
        session.output.audio = VoiceTap(
            session.output.audio, writer, allowed=lambda: state.recording_allowed
        )
        return writer
    except Exception as exc:
        logger.exception("agent voice is not saved for session %s", state.session_id)
        reporter.report(
            "recording_failed", kind="agent_voice", role="agent", code=type(exc).__name__
        )
        return None
