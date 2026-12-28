#!/usr/bin/env python3
"""Simulated caller for live tests of eval examples (work item #2417).

The tool joins a call as the caller. It sends example pictures as the camera
video. It records the answers. See scripts/sim-call/README.md.

Modes:
  gemma  The phone-app caller flow (session, consent, LiveKit room) against the
         LOCAL stack (stack.sh). The backend dispatches our standard agent. The
         agent uses local STT/TTS and the LLM endpoint of the stack. The tool
         plays the voice clip as the microphone and records the agent voice
         (wav) and the agent text (backend transcript).
  prod   The same flow against the production backend. Production uses
         LiveKit Cloud Inference. Guarded: needs --allow-cloud-inference.
  chat   An open meeting as the paired "tester" (display name = alias). Camera
         only, no microphone. Typed chat on topic "chat". Records the chat
         replies that agent participants send to the tester. No chat log is
         sent to the backend.

Commands:
  sim_call.py run --mode gemma --manifest FILE [--out DIR]
  sim_call.py run --mode chat --example DIR --alias vision-4711 --call demo-42
  sim_call.py compare RUN_DIR [RUN_DIR ...] [--out DIR]
  sim_call.py make-fixtures --out DIR [--speech-url URL]
  sim_call.py share RUN_DIR --user USER      USER gets read access (ACL, #2421)
  sim_call.py unshare RUN_DIR --user USER
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime as dt
import hashlib
import io
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import uuid
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

log = logging.getLogger("sim-call")

MODES = ("gemma", "prod", "chat")
LOCAL_BASE_URL = "http://127.0.0.1:8110"
PROD_BASE_URL = "https://remotesupport.lgitech.net/livekit"
PICTURE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
AUDIO_EXT = {".wav", ".mp3", ".ogg", ".opus", ".m4a", ".flac", ".webm"}
CHAT_TOPIC = "chat"
SR = 48000  # microphone and recording sample rate
FRAME_MS = 10
MAX_SIDE = 1280  # camera frames: longer side in pixels
DEFAULT_OUT = Path.home() / "rs-sim" / "results"


class SimError(Exception):
    pass


# ---------------------------------------------------------------- examples


@dataclass
class Example:
    id: str
    pictures: list[Path]
    audio: Path | None = None
    text: str | None = None  # reference text (agent modes); not sent
    chat: list[str] = field(default_factory=list)  # typed messages (chat mode)
    picture_seconds: list[float] = field(default_factory=list)


def _safe_id(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-.")
    if not cleaned:
        raise SimError(f"bad example id {value!r}")
    return cleaned[:80]


def _as_list(value: Any) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def example_from_record(rec: dict, base: Path, index: int) -> Example:
    if not isinstance(rec, dict):
        raise SimError(f"manifest entry {index} is not an object")
    pictures = [base / p for p in _as_list(rec.get("pictures")) + _as_list(rec.get("picture"))]
    audio = rec.get("audio") or rec.get("voice")
    chat = [str(t) for t in _as_list(rec.get("chat"))]
    ex = Example(
        id=_safe_id(str(rec.get("id") or f"example-{index:03d}")),
        pictures=pictures,
        audio=base / audio if audio else None,
        text=rec.get("text"),
        chat=chat,
        picture_seconds=[float(s) for s in _as_list(rec.get("picture_seconds"))],
    )
    return ex


def load_manifest(path: Path) -> list[Example]:
    """JSON (a list, or {"examples": [...]}) or JSONL (one object per line).
    Paths are relative to the manifest folder."""
    raw = path.read_text(encoding="utf-8")
    base = path.parent
    stripped = raw.lstrip()
    if stripped.startswith("[") or (stripped.startswith("{") and path.suffix == ".json"):
        data = json.loads(raw)
        records = data["examples"] if isinstance(data, dict) else data
    else:
        records = [json.loads(line) for line in raw.splitlines() if line.strip()]
    examples = [example_from_record(r, base, i) for i, r in enumerate(records)]
    ids = [e.id for e in examples]
    if len(set(ids)) != len(ids):
        raise SimError("example ids in the manifest are not unique")
    return examples


def load_example_dir(folder: Path) -> Example:
    """A folder with picture file(s), at most one voice clip and an optional
    example.json ({"id", "text", "chat", "picture_seconds"})."""
    meta: dict = {}
    if (folder / "example.json").is_file():
        meta = json.loads((folder / "example.json").read_text(encoding="utf-8"))
    files = sorted(p for p in folder.iterdir() if p.is_file())
    pictures = [p for p in files if p.suffix.lower() in PICTURE_EXT]
    clips = [p for p in files if p.suffix.lower() in AUDIO_EXT]
    if len(clips) > 1:
        raise SimError(f"{folder}: more than one voice clip")
    return Example(
        id=_safe_id(str(meta.get("id") or folder.name)),
        pictures=pictures,
        audio=clips[0] if clips else None,
        text=meta.get("text"),
        chat=[str(t) for t in _as_list(meta.get("chat"))],
        picture_seconds=[float(s) for s in _as_list(meta.get("picture_seconds"))],
    )


def validate(ex: Example, mode: str) -> None:
    if not ex.pictures:
        raise SimError(f"{ex.id}: no picture")
    for p in ex.pictures:
        if not p.is_file():
            raise SimError(f"{ex.id}: picture not found: {p}")
    if mode == "chat":
        if not ex.chat:
            raise SimError(f"{ex.id}: mode chat needs 'chat' messages")
    else:
        if ex.audio is None or not ex.audio.is_file():
            raise SimError(f"{ex.id}: mode {mode} needs a voice clip ('audio')")


def picture_schedule(ex: Example, total_s: float) -> list[tuple[float, int]]:
    """(start second, picture index) for agent modes. Without picture_seconds
    the pictures share ``total_s`` equally; the last picture stays on."""
    n = len(ex.pictures)
    if n == 1:
        return [(0.0, 0)]
    if ex.picture_seconds:
        durations = (ex.picture_seconds + [ex.picture_seconds[-1]] * n)[:n]
    else:
        durations = [max(total_s, 1.0) / n] * n
    out, t = [], 0.0
    for i, d in enumerate(durations):
        out.append((round(t, 3), i))
        t += d
    return out


def chat_steps(ex: Example) -> list[tuple[int, str]]:
    """(picture index, message) for chat mode: message i is asked while
    picture i is shown (the last picture stays for extra messages)."""
    last = len(ex.pictures) - 1
    return [(min(i, last), text) for i, text in enumerate(ex.chat)]


# ---------------------------------------------------------------- guards


def is_loopback_url(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    return host in ("127.0.0.1", "localhost", "::1")


def check_mode_guard(mode: str, base_url: str, n_examples: int, *, allow_cloud: bool,
                     max_examples: int) -> str:
    """Raise SimError when the run is not allowed. Returns a notice to print."""
    if mode in ("gemma", "chat"):
        if not is_loopback_url(base_url):
            raise SimError(
                f"mode {mode} runs only against the local stack (127.0.0.1); got {base_url}. "
                "The data must stay on this machine."
            )
        return f"mode {mode}: {n_examples} example(s) against the local stack {base_url}"
    if mode == "prod":
        notice = (
            f"mode prod: {n_examples} example(s) (pictures and voice clips) go to the production "
            f"service {base_url} and its standard agent. LiveKit Cloud Inference processes them "
            "and spends LiveKit Cloud quota. Production also stores the session, the transcript "
            "and the call recording."
        )
        if not allow_cloud:
            raise SimError(notice + "\nRefused: give --allow-cloud-inference (needs Johnny's OK).")
        if n_examples > max_examples:
            raise SimError(
                notice + f"\nRefused: more than --max-examples {max_examples}. Raise it explicitly."
            )
        return notice
    raise SimError(f"unknown mode {mode}")


# ---------------------------------------------------------------- media


def load_picture(path: Path, size: tuple[int, int] | None = None):
    """RGBA bytes and (w, h). ``size`` letterboxes into a fixed canvas."""
    from PIL import Image, ImageOps

    img = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
    if size is None:
        scale = min(1.0, MAX_SIDE / max(img.size))
        w = max(2, int(img.width * scale) // 2 * 2)
        h = max(2, int(img.height * scale) // 2 * 2)
        img = img.resize((w, h), Image.Resampling.LANCZOS)
    else:
        w, h = size
        fitted = ImageOps.contain(img, (w, h), Image.Resampling.LANCZOS)
        canvas = Image.new("RGB", (w, h))
        canvas.paste(fitted, ((w - fitted.width) // 2, (h - fitted.height) // 2))
        img = canvas
    return img.convert("RGBA").tobytes(), (w, h)


def decode_audio(path: Path) -> bytes:
    """Mono 16-bit PCM at 48 kHz, through ffmpeg."""
    if shutil.which("ffmpeg") is None:
        raise SimError("ffmpeg is needed to read the voice clip")
    proc = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-f", "s16le", "-ac", "1",
         "-ar", str(SR), "-"],
        capture_output=True, check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise SimError(f"cannot decode {path.name}: {proc.stderr.decode(errors='replace')[-300:]}")
    return proc.stdout


def rms_int16(data: bytes) -> float:
    import numpy as np

    a = np.frombuffer(data, dtype=np.int16).astype(np.float32)
    return float(np.sqrt(np.mean(a * a))) if a.size else 0.0


def write_wav(path: Path, pcm: bytes, sr: int = SR) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def decode_session_message(data: bytes) -> dict:
    """An ``lk.agent.session`` message (livekit-agents protobuf) as a dict."""
    try:
        from google.protobuf.json_format import MessageToDict
        from google.protobuf.message import DecodeError
        from livekit.protocol.agent_pb import agent_session as agent_pb
    except ImportError:
        return {"undecoded_bytes": len(data), "decode_error": "ImportError"}
    msg = agent_pb.AgentSessionMessage()
    try:
        msg.ParseFromString(data)
    except DecodeError:
        return {"undecoded_bytes": len(data), "decode_error": "DecodeError"}
    return {"message": MessageToDict(msg)}


def summarize_session_events(events: list[dict], after: float) -> dict:
    """Agent answers and turn times after ``after`` (seconds since start)."""
    answers, user_text = [], []
    user_final_t = speaking_t = None
    for ev in events:
        e = ev.get("message", {}).get("event", {})
        t = ev["t"]
        if t < after:
            continue
        item = e.get("conversationItemAdded", {}).get("item", {}).get("message")
        if item:
            text = " ".join(c.get("text", "") for c in item.get("content", []) if "text" in c)
            if item.get("role") == "ASSISTANT" and text:
                answers.append({"t": t, "text": text})
            elif item.get("role") == "USER" and text:
                user_text.append(text)
        if e.get("userInputTranscribed", {}).get("isFinal") and user_final_t is None:
            user_final_t = t
        if e.get("agentStateChanged", {}).get("newState") == "AS_SPEAKING" and speaking_t is None:
            speaking_t = t
    return {"answers": answers, "user_text": " ".join(user_text).strip(),
            "user_final_t": user_final_t, "speaking_t": speaking_t}


# ---------------------------------------------------------------- http


class Backend:
    def __init__(self, base_url: str) -> None:
        import httpx

        self.base = base_url.rstrip("/")
        self.http = httpx.AsyncClient(timeout=20.0)

    async def aclose(self) -> None:
        await self.http.aclose()

    async def call(self, method: str, path: str, *, token: str | None = None,
                   body: dict | None = None, rate_wait_s: float = 75.0) -> dict:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        deadline = time.monotonic() + rate_wait_s
        while True:
            r = await self.http.request(method, self.base + path, json=body, headers=headers)
            if r.status_code == 429 and time.monotonic() < deadline:
                # Backend rate limits are per minute (5 new sessions/min/IP).
                log.info("rate limited on %s; waiting", path)
                await asyncio.sleep(5)
                continue
            if r.status_code >= 400:
                raise SimError(f"{method} {path}: HTTP {r.status_code} {r.text[:300]}")
            return r.json() if r.content else {}


# ---------------------------------------------------------------- call client


class Recorder:
    """Agent audio into one timeline (silence while the agent is quiet)."""

    def __init__(self, t0: float) -> None:
        self.t0 = t0
        self.chunks: list[tuple[float, bytes]] = []
        self.first_voice_t: float | None = None
        self.last_voice_t: float | None = None
        self.voice_onsets: list[float] = []
        self._tasks: list[asyncio.Task] = []
        self._in_voice = False

    def watch(self, track) -> None:
        self._tasks.append(asyncio.create_task(self._read(track)))

    async def _read(self, track) -> None:
        from livekit import rtc

        stream = rtc.AudioStream(track, sample_rate=SR, num_channels=1)
        try:
            async for ev in stream:
                now = time.monotonic() - self.t0
                data = bytes(ev.frame.data)
                self.chunks.append((now, data))
                if rms_int16(data) > 300:  # about -40 dBFS
                    if self.first_voice_t is None:
                        self.first_voice_t = now
                    if not self._in_voice:
                        self.voice_onsets.append(now)
                    self._in_voice = True
                    self.last_voice_t = now
                elif self.last_voice_t is not None and now - self.last_voice_t > 0.5:
                    self._in_voice = False
        finally:
            with contextlib.suppress(Exception):
                await stream.aclose()

    def voice_after(self, t: float) -> float | None:
        return next((o for o in self.voice_onsets if o >= t), None)

    def pcm(self) -> bytes:
        """Frames placed at their arrival time, gaps filled with silence."""
        if not self.chunks:
            return b""
        out = bytearray()
        for t, data in self.chunks:
            want = int((t - len(data) / 2 / SR) * SR) * 2
            if want > len(out):
                out.extend(b"\0" * (want - len(out)))
            out.extend(data)
        return bytes(out)

    async def aclose(self) -> None:
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t


class Camera:
    """A still picture as a camera track, at a few frames per second."""

    def __init__(self, pictures: list[Path], fps: float) -> None:
        self.fps = fps
        first, self.size = load_picture(pictures[0])
        self.frames = [first] + [load_picture(p, self.size)[0] for p in pictures[1:]]
        self.index = 0
        self.switches: list[tuple[float, int]] = []
        self._task: asyncio.Task | None = None

    async def publish(self, room) -> None:
        from livekit import rtc

        w, h = self.size
        self.source = rtc.VideoSource(w, h)
        track = rtc.LocalVideoTrack.create_video_track("camera", self.source)
        # One layer at a high bitrate, so the receiver gets the full picture size.
        await room.local_participant.publish_track(
            track,
            rtc.TrackPublishOptions(
                source=rtc.TrackSource.SOURCE_CAMERA, simulcast=False,
                video_encoding=rtc.VideoEncoding(max_framerate=self.fps, max_bitrate=4_000_000),
            ),
        )
        self._task = asyncio.create_task(self._loop())

    def show(self, index: int, t: float) -> None:
        self.index = index
        self.switches.append((round(t, 3), index))

    async def _loop(self) -> None:
        from livekit import rtc

        w, h = self.size
        period = 1.0 / self.fps
        while True:
            self.source.capture_frame(
                rtc.VideoFrame(w, h, rtc.VideoBufferType.RGBA, self.frames[self.index])
            )
            await asyncio.sleep(period)

    async def aclose(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task


class Microphone:
    """Silence, or the voice clip, in real time (the agent VAD needs the
    silence after the clip to end the turn)."""

    def __init__(self) -> None:
        self._clip: bytes | None = None
        self._done: asyncio.Event | None = None
        self._task: asyncio.Task | None = None

    async def publish(self, room) -> None:
        from livekit import rtc

        self.source = rtc.AudioSource(SR, 1)
        track = rtc.LocalAudioTrack.create_audio_track("microphone", self.source)
        await room.local_participant.publish_track(
            track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        )
        self._task = asyncio.create_task(self._loop())

    async def play(self, pcm: bytes) -> None:
        self._done = asyncio.Event()
        self._clip = pcm
        await self._done.wait()

    async def _loop(self) -> None:
        from livekit import rtc

        n = SR * FRAME_MS // 1000
        silence = b"\0" * (n * 2)
        start = time.monotonic()
        sent = 0
        pos = 0
        while True:
            if self._clip is not None:
                chunk = self._clip[pos:pos + n * 2]
                pos += n * 2
                if len(chunk) < n * 2:
                    chunk = chunk + silence[len(chunk):]
                    self._clip, pos = None, 0
                    if self._done:
                        self._done.set()
            else:
                chunk = silence
            await self.source.capture_frame(rtc.AudioFrame(chunk, SR, 1, n))
            sent += 1
            delay = start + sent * FRAME_MS / 1000 - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)

    async def aclose(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task


def _is_agent(participant) -> bool:
    from livekit import rtc

    kind = getattr(participant, "kind", None)
    return kind == rtc.ParticipantKind.PARTICIPANT_KIND_AGENT or participant.identity.startswith(
        "agent"
    )


@dataclass
class RunOptions:
    mode: str
    base_url: str
    out: Path
    fps: float = 5.0
    greeting_wait_s: float = 20.0
    silence_s: float = 4.0
    max_answer_s: float = 60.0
    transcript_grace_s: float = 4.0
    alias: str | None = None
    call: str | None = None
    agent_wait_s: float = 60.0
    reply_timeout_s: float = 75.0
    settle_s: float = 1.5
    hold_s: float = 6.0
    write: bool = True


async def run_agent_example(ex: Example, opt: RunOptions) -> dict:
    """Modes gemma and prod: the phone-app caller flow with a voice clip."""
    from livekit import rtc

    result: dict[str, Any] = {"id": ex.id, "mode": opt.mode, "base_url": opt.base_url}
    clip = decode_audio(ex.audio)  # type: ignore[arg-type]
    clip_s = len(clip) / 2 / SR
    result["clip_seconds"] = round(clip_s, 3)
    backend = Backend(opt.base_url)
    room = rtc.Room()
    camera = Camera(ex.pictures, opt.fps)
    mic = Microphone()
    t0 = time.monotonic()
    rec = Recorder(t0)
    texts: dict[str, dict] = {}
    session_id = token = None

    def now() -> float:
        return round(time.monotonic() - t0, 3)

    @room.on("track_subscribed")
    def _on_track(track, _pub, participant) -> None:
        if track.kind == rtc.TrackKind.KIND_AUDIO and _is_agent(participant):
            result.setdefault("agent_identity", participant.identity)
            rec.watch(track)

    other_data: list[dict] = []

    @room.on("data_received")
    def _on_data(packet) -> None:
        who = packet.participant.identity if packet.participant else None
        other_data.append({"t": now(), "topic": packet.topic, "from": who,
                           "text": packet.data.decode("utf-8", "replace")[:2000]})

    def _on_text_stream(reader, identity) -> None:
        async def read() -> None:
            text = await reader.read_all()
            other_data.append({"t": now(), "topic": "lk.transcription", "from": identity,
                               "text": text})
        asyncio.create_task(read())

    room.register_text_stream_handler("lk.transcription", _on_text_stream)
    session_events: list[dict] = []
    usage: dict = {}

    def _on_session_bytes(reader, identity) -> None:
        # Agent session events of livekit-agents (state changes, metrics).
        async def read() -> None:
            data = b"".join([c async for c in reader])
            ev = {"t": now(), "from": identity, **decode_session_message(data)}
            if "sessionUsageUpdated" in ev.get("message", {}).get("event", {}):
                usage["last"] = ev  # sent every second; keep only the newest
            else:
                session_events.append(ev)
        asyncio.create_task(read())

    room.register_byte_stream_handler("lk.agent.session", _on_session_bytes)

    async def poll_transcript(stop: asyncio.Event) -> None:
        while not stop.is_set():
            with contextlib.suppress(Exception):
                page = await backend.call(
                    "GET", f"/v1/sessions/{session_id}/transcript?limit=1000", token=token
                )
                for u in page.get("utterances", []):
                    key = u.get("client_utterance_id") or f"{u.get('seq')}"
                    if key not in texts:
                        texts[key] = {"seen_t": now(), "role": u.get("role"),
                                      "source": u.get("source"), "text": u.get("text"),
                                      "start_ms": u.get("start_ms")}
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), 1.0)

    stop = asyncio.Event()
    poller: asyncio.Task | None = None
    try:
        created = await backend.call("POST", "/v1/sessions", body={
            "device_id": f"sim-call-{uuid.uuid4().hex[:12]}", "locale": "en-US"})
        session_id, token = created["session_id"], created["caller_session_token"]
        result["session_id"] = session_id
        consent = await backend.call(
            "POST", f"/v1/sessions/{session_id}/consent", token=token,
            body={"accepted": True, "consent_text_version": created["consent_text_version"]})
        lk = consent.get("livekit") or {}
        if not lk:
            raise SimError("consent gave no LiveKit credentials")
        result["recording_enabled"] = consent.get("recording_enabled")
        await room.connect(lk["ws_url"], lk["token"])
        result["t_connected"] = now()
        await camera.publish(room)
        camera.show(0, now())
        await mic.publish(room)
        poller = asyncio.create_task(poll_transcript(stop))

        # The agent greets first in SOLO mode. Wait until the greeting ends, so
        # the clip does not interrupt it.
        deadline = time.monotonic() + opt.greeting_wait_s
        while time.monotonic() < deadline:
            if rec.last_voice_t is not None and now() - rec.last_voice_t > 1.5:
                break
            await asyncio.sleep(0.2)
        result["t_greeting_end"] = rec.last_voice_t
        result["agent_joined"] = "agent_identity" in result

        schedule = picture_schedule(ex, clip_s)
        clip_start = now()
        result["t_clip_start"] = clip_start

        async def switch_pictures() -> None:
            for start, idx in schedule[1:]:
                await asyncio.sleep(max(0.0, clip_start + start - now()))
                camera.show(idx, now())

        switcher = asyncio.create_task(switch_pictures())
        await mic.play(clip)
        clip_end = now()
        result["t_clip_end"] = clip_end

        # Listen until the agent answered and has been quiet for silence_s, or
        # max_answer_s passed.
        end_by = clip_end + opt.max_answer_s
        while now() < end_by:
            spoke = rec.last_voice_t is not None and rec.last_voice_t > clip_end
            if spoke and now() - rec.last_voice_t > opt.silence_s:  # type: ignore[operator]
                break
            await asyncio.sleep(0.2)
        result["timed_out"] = now() >= end_by
        await asyncio.sleep(opt.transcript_grace_s)  # transcript batches every 2 s
        switcher.cancel()
    except SimError as exc:
        result["error"] = str(exc)
    except Exception as exc:
        log.exception("example %s failed", ex.id)
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        stop.set()
        if poller:
            with contextlib.suppress(Exception):
                await poller
        if session_id and token:
            with contextlib.suppress(Exception):
                await backend.call("POST", f"/v1/sessions/{session_id}/end", token=token)
        await camera.aclose()
        await mic.aclose()
        await rec.aclose()
        with contextlib.suppress(Exception):
            await room.disconnect()
        await backend.aclose()

    clip_end = result.get("t_clip_end")
    utterances = sorted(texts.values(), key=lambda u: (u["start_ms"] or 0))
    after = clip_end if clip_end is not None else float("inf")
    summary = summarize_session_events(session_events, after)
    # Agent text: the agent session events (live, exact times) first, else the
    # backend transcript (batched every 2 s by the agent).
    agent_after = [u for u in utterances if u["role"] == "agent" and u["seen_t"] >= after]
    answer_audio_t = rec.voice_after(clip_end) if clip_end is not None else None

    def rel(t: float | None) -> float | None:
        return round(t - clip_end, 3) if t is not None and clip_end is not None else None

    result["timings"] = {
        "connect_s": result.get("t_connected"),
        "greeting_end_s": result.get("t_greeting_end"),
        "clip_start_s": result.get("t_clip_start"),
        "clip_end_s": clip_end,
        "first_agent_audio_s": rec.first_voice_t,
        "caller_turn_final_after_clip_end_s": rel(summary["user_final_t"]),
        "agent_speaking_after_clip_end_s": rel(summary["speaking_t"]),
        "answer_audio_after_clip_end_s": rel(answer_audio_t),
        "answer_text_after_clip_end_s": rel(
            summary["answers"][0]["t"] if summary["answers"]
            else agent_after[0]["seen_t"] if agent_after else None),
    }
    if summary["answers"]:
        result["answer_text"] = " ".join(a["text"] for a in summary["answers"]).strip()
        result["answer_text_source"] = "agent_session_events"
    else:
        result["answer_text"] = " ".join(u["text"] for u in agent_after if u["text"]).strip()
        result["answer_text_source"] = "backend_transcript"
    result["caller_stt"] = summary["user_text"] or " ".join(
        u["text"] for u in utterances if u["role"] == "caller" and u["text"]).strip()
    if usage.get("last"):
        result["model_usage"] = usage["last"]["message"]["event"]["sessionUsageUpdated"]
    ok_text = bool(summary["answers"] or agent_after)
    result["picture_switches"] = camera.switches
    result["ok"] = bool("error" not in result and answer_audio_t is not None and ok_text)
    result["files"] = {}
    if opt.write:
        folder = opt.out / ex.id
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        pcm = rec.pcm()
        if pcm:
            write_wav(folder / "agent_audio.wav", pcm)
            result["files"]["agent_audio"] = "agent_audio.wav"
            result["agent_audio_seconds"] = round(len(pcm) / 2 / SR, 3)
        (folder / "agent_text.json").write_text(json.dumps(
            {"answers": summary["answers"], "utterances": utterances,
             "data_messages": other_data,
             "agent_session_events": session_events}, indent=2, ensure_ascii=False))
        result["files"]["agent_text"] = "agent_text.json"
    return result


async def run_chat_example(ex: Example, opt: RunOptions) -> dict:
    """Mode chat: open meeting as the paired tester, typed chat, camera only."""
    from livekit import rtc

    alias = opt.alias or f"sim-{secrets.token_hex(3)}"
    call = opt.call or f"sim-{secrets.token_hex(4)}"
    result: dict[str, Any] = {"id": ex.id, "mode": "chat", "base_url": opt.base_url,
                              "call": call, "alias": alias}
    backend = Backend(opt.base_url)
    room = rtc.Room()
    camera = Camera(ex.pictures, opt.fps)
    t0 = time.monotonic()
    replies: list[dict] = []
    new_reply = asyncio.Event()

    def now() -> float:
        return round(time.monotonic() - t0, 3)

    @room.on("data_received")
    def _on_data(packet) -> None:
        p = packet.participant
        if packet.topic != CHAT_TOPIC or p is None or not _is_agent(p):
            return
        try:
            text = json.loads(packet.data).get("text")
        except (ValueError, AttributeError):
            text = None
        if isinstance(text, str):
            replies.append({"t": now(), "from": p.identity, "name": p.name, "text": text})
            new_reply.set()

    steps_out: list[dict] = []
    try:
        # The open-meeting join of the phone app and web client. We do NOT
        # post /v1/calls/<call>/events, so no chat log goes to the backend.
        joined = await backend.call("POST", f"/v1/calls/{call}/join",
                                    body={"display_name": alias})
        lk = joined["livekit"]
        result["identity"] = lk["identity"]
        result["room"] = lk["room_name"]
        await room.connect(lk["ws_url"], lk["token"])
        result["t_connected"] = now()
        await camera.publish(room)
        camera.show(0, now())
        print(f"chat: joined {lk['room_name']} as {lk['identity']} (alias {alias}); "
              "waiting for an agent participant", flush=True)
        deadline = time.monotonic() + opt.agent_wait_s
        agents: list[str] = []
        while time.monotonic() < deadline:
            agents = [p.identity for p in room.remote_participants.values() if _is_agent(p)]
            if agents:
                break
            await asyncio.sleep(0.5)
        if not agents:
            raise SimError(f"no agent participant joined in {opt.agent_wait_s:.0f} s")
        result["agents"] = agents
        result["t_agent_seen"] = now()
        for idx, message in chat_steps(ex):
            if camera.index != idx:
                camera.show(idx, now())
            await asyncio.sleep(opt.settle_s)  # the receiver needs fresh frames
            before = len(replies)
            new_reply.clear()
            sent_t = now()
            await room.local_participant.publish_data(
                json.dumps({"text": message, "name": alias, "ts": int(time.time() * 1000)}),
                reliable=True, topic=CHAT_TOPIC, destination_identities=agents)
            # Hold the picture through the capture window and wait for a reply.
            reply_by = sent_t + opt.reply_timeout_s
            while now() < reply_by and len(replies) == before:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(new_reply.wait(), 0.5)
            remaining_hold = sent_t + opt.hold_s - now()
            if remaining_hold > 0:
                await asyncio.sleep(remaining_hold)
            got = replies[before:]
            steps_out.append({
                "picture": ex.pictures[idx].name, "message": message, "t_sent": sent_t,
                "replies": got,
                "reply_after_s": round(got[0]["t"] - sent_t, 3) if got else None,
            })
    except SimError as exc:
        result["error"] = str(exc)
    except Exception as exc:
        log.exception("example %s failed", ex.id)
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        await camera.aclose()
        with contextlib.suppress(Exception):
            await room.disconnect()
        await backend.aclose()

    result["steps"] = steps_out
    result["answer_text"] = " | ".join(r["text"] for s in steps_out for r in s["replies"])
    first = next((s["reply_after_s"] for s in steps_out if s["reply_after_s"] is not None), None)
    result["timings"] = {"connect_s": result.get("t_connected"),
                         "agent_seen_s": result.get("t_agent_seen"),
                         "first_reply_after_send_s": first}
    result["picture_switches"] = camera.switches
    result["ok"] = bool("error" not in result and steps_out
                        and all(s["replies"] for s in steps_out))
    result["files"] = {}
    return result


def input_info(ex: Example) -> dict:
    return {
        "pictures": [{"name": p.name, "sha256": sha256_file(p)} for p in ex.pictures],
        "audio": {"name": ex.audio.name, "sha256": sha256_file(ex.audio)} if ex.audio else None,
        "reference_text": ex.text,
        "chat": ex.chat or None,
    }


def llm_info(mode: str) -> dict:
    if mode == "prod":
        return {"llm": "production agent (LiveKit Cloud Inference)"}
    if mode == "chat":
        return {"llm": "the agent participant in the room (not ours)"}
    stack = Path(os.environ.get("SIM_STACK", Path.home() / "rs-sim" / "stack"))
    info: dict[str, Any] = {"stt": "local whisper-large-v3-turbo", "tts": "local kokoro"}
    with contextlib.suppress(OSError):
        for line in (stack / "llm-agent.env").read_text().splitlines():
            if line.startswith("LLM_MODEL="):
                info["llm"] = line.split("=", 1)[1]
            if line.startswith("AGENT_VISION="):
                info["vision"] = line.split("=", 1)[1]
            if line.startswith("SIM_LLM_IMAGE=") and line.split("=", 1)[1]:
                info["llm_image"] = line.split("=", 1)[1]
    return info


async def run_batch(examples: list[Example], opt: RunOptions) -> list[dict]:
    if opt.write:
        opt.out.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(opt.out, 0o700)
    results = []
    for i, ex in enumerate(examples, 1):
        print(f"[{i}/{len(examples)}] {ex.id} ({opt.mode})", flush=True)
        started = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        if opt.mode == "chat":
            res = await run_chat_example(ex, opt)
        else:
            res = await run_agent_example(ex, opt)
        res = {"started_at": started, **res, "inputs": input_info(ex), "models": llm_info(opt.mode)}
        results.append(res)
        status = "ok" if res["ok"] else f"FAILED {res.get('error', 'no answer')}"
        print(f"    {status}; answer: {res.get('answer_text', '')[:160]!r}", flush=True)
        if opt.write:
            folder = opt.out / ex.id
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            (folder / "result.json").write_text(json.dumps(res, indent=2, ensure_ascii=False))
    if opt.write:
        (opt.out / "run.json").write_text(json.dumps({
            "mode": opt.mode, "base_url": opt.base_url, "examples": len(results),
            "ok": sum(r["ok"] for r in results), "ids": [r["id"] for r in results],
        }, indent=2))
    return results


# ---------------------------------------------------------------- share (#2421)
# Give one other OS user read access to one run folder with POSIX ACLs:
# u:USER:rX on the run folder (recursive), u:USER:x (traverse only) on each
# parent folder up to the home folder. Nothing else changes.

SHARES_FILE = Path.home() / "rs-sim" / "shares.json"


def check_share_user(user: str) -> None:
    import pwd

    try:
        pw = pwd.getpwnam(user)
    except KeyError:
        raise SimError(f"no OS user {user!r}") from None
    if pw.pw_uid == 0 or pw.pw_uid == os.getuid():
        raise SimError(f"will not share with {user!r}")


def _share_paths(run_dir: Path, user: str) -> tuple[Path, list[Path]]:
    """Check the request. Return the run folder and its parents up to the home folder."""
    check_share_user(user)
    home = Path.home().resolve()
    run = run_dir.resolve()
    if run_dir.is_symlink() or not run.is_dir():
        raise SimError(f"{run_dir} is not a folder")
    if home not in run.parents:
        raise SimError(f"{run} is not in the home folder {home}")
    if not ((run / "run.json").is_file() or (run / "compare.json").is_file()):
        raise SimError(f"{run} is not a result folder (no run.json or compare.json)")
    parents = []
    p = run.parent
    while True:
        parents.append(p)
        if p == home:
            break
        p = p.parent
    return run, parents


def _setfacl(*args: str) -> None:
    proc = subprocess.run(["setfacl", *args], check=False, capture_output=True, text=True)
    if proc.returncode != 0:
        raise SimError(f"setfacl {' '.join(args)}: {proc.stderr.strip()}")


def _has_user_acl(path: Path, user: str) -> bool:
    proc = subprocess.run(["getfacl", "-p", "--omit-header", str(path)],
                          capture_output=True, text=True, check=True)
    return any(line.startswith(f"user:{user}:") for line in proc.stdout.splitlines())


def _drop_empty_acl(path: Path) -> None:
    """Remove a left-over mask entry when no named entry is left (ls shows no "+" again)."""
    proc = subprocess.run(["getfacl", "-p", "--omit-header", str(path)],
                          capture_output=True, text=True, check=True)
    named = [line for line in proc.stdout.splitlines()
             if re.match(r"(user|group):[^:]+:", line) or line.startswith("default:")]
    if not named:
        _setfacl("-b", str(path))


def _load_shares() -> dict:
    try:
        return json.loads(SHARES_FILE.read_text())
    except (OSError, ValueError):
        return {}


def _save_shares(shares: dict) -> None:
    SHARES_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = SHARES_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(shares, indent=2))
    os.chmod(tmp, 0o600)
    tmp.replace(SHARES_FILE)


def share_run(run_dir: Path, user: str) -> None:
    run, parents = _share_paths(run_dir, user)
    shares = _load_shares()
    entry = shares.setdefault(user, {"runs": [], "parents_added": []})
    for p in parents:
        # Keep an entry that was there before; unshare removes only our entries.
        if str(p) not in entry["parents_added"] and _has_user_acl(p, user):
            continue
        _setfacl("-m", f"u:{user}:x", str(p))
        if str(p) not in entry["parents_added"]:
            entry["parents_added"].append(str(p))
    # -P: do not follow symbolic links.
    _setfacl("-R", "-P", "-m", f"u:{user}:rX", str(run))
    if str(run) not in entry["runs"]:
        entry["runs"].append(str(run))
    _save_shares(shares)
    print(f"shared {run} with {user} (read only; parents: traverse only)")


def unshare_run(run_dir: Path, user: str) -> None:
    run, _ = _share_paths(run_dir, user)
    _setfacl("-R", "-P", "-x", f"u:{user}", str(run))
    for folder, _dirs, files in os.walk(run):
        for name in [".", *files]:
            path = Path(folder) / name
            if not path.is_symlink():
                _drop_empty_acl(path)
    shares = _load_shares()
    entry = shares.get(user, {"runs": [], "parents_added": []})
    entry["runs"] = [r for r in entry["runs"] if r != str(run)]
    # Remove the traverse entries that no other shared run needs.
    needed = set()
    for r in entry["runs"]:
        needed.update(str(p) for p in Path(r).parents)
    keep = []
    for p in entry["parents_added"]:
        if p in needed:
            keep.append(p)
        elif Path(p).is_dir():
            _setfacl("-x", f"u:{user}", p)
            _drop_empty_acl(Path(p))
    entry["parents_added"] = keep
    if entry["runs"] or keep:
        shares[user] = entry
    else:
        shares.pop(user, None)
    _save_shares(shares)
    print(f"removed the access of {user} to {run}")


# ---------------------------------------------------------------- compare


def load_run(folder: Path) -> dict[str, dict]:
    out = {}
    for f in sorted(folder.glob("*/result.json")):
        res = json.loads(f.read_text(encoding="utf-8"))
        out[res["id"]] = res
    return out


def compare_runs(folders: list[Path]) -> dict:
    runs = []
    for folder in folders:
        results = load_run(folder)
        mode = next(iter(results.values()))["mode"] if results else "?"
        runs.append({"folder": str(folder), "mode": mode, "label": f"{mode} ({folder.name})",
                     "results": results})
    ids = sorted({i for r in runs for i in r["results"]})
    rows = []
    for ex_id in ids:
        row: dict[str, Any] = {"id": ex_id, "runs": []}
        for r in runs:
            res = r["results"].get(ex_id)
            if res is None:
                row["runs"].append({"mode": r["mode"], "label": r["label"], "missing": True})
                continue
            t = res.get("timings", {})
            row["runs"].append({
                "mode": r["mode"], "label": r["label"], "ok": res.get("ok"), "error": res.get("error"),
                "answer_text": res.get("answer_text", ""),
                "caller_stt": res.get("caller_stt"),
                "audio_after_clip_s": t.get("answer_audio_after_clip_end_s"),
                "text_after_clip_s": t.get("answer_text_after_clip_end_s"),
                "first_reply_s": t.get("first_reply_after_send_s"),
            })
        rows.append(row)
    return {"runs": [{"folder": r["folder"], "mode": r["mode"], "label": r["label"]} for r in runs],
            "examples": rows}


def compare_markdown(cmp: dict) -> str:
    def cell(v: Any) -> str:
        return "" if v is None else str(v).replace("|", "\\|").replace("\n", " ")

    lines = ["# Simulated call comparison", ""]
    for r in cmp["runs"]:
        lines.append(f"- `{r['label']}`: {r['folder']}")
    lines += ["", "Times are seconds after the end of the voice clip (mode chat: after the message).",
              "Voice: start of the agent answer audio. Text: the agent answer text is complete.",
              "", "| example | run | ok | voice (s) | text (s) | answer |",
              "|---|---|---|---|---|---|"]
    for row in cmp["examples"]:
        for run in row["runs"]:
            if run.get("missing"):
                lines.append(f"| {row['id']} | {run['label']} | missing | | | |")
                continue
            voice = run["audio_after_clip_s"] if run["mode"] != "chat" else run["first_reply_s"]
            answer = run["answer_text"] or (f"ERROR: {run['error']}" if run["error"] else "")
            lines.append(
                f"| {row['id']} | {run['label']} | {'yes' if run['ok'] else 'no'} | {cell(voice)} "
                f"| {cell(run['text_after_clip_s'])} | {cell(answer[:400])} |")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- fixtures


def make_fixtures(out: Path, speech_url: str) -> None:
    """Synthetic examples only: a red triangle and a green square (PIL), and
    a voice clip from the local Kokoro TTS of the stack."""
    import httpx
    from PIL import Image, ImageDraw

    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    tri = Image.new("RGB", (640, 480), "white")
    ImageDraw.Draw(tri).polygon([(320, 60), (560, 420), (80, 420)], fill=(220, 20, 20))
    tri.save(out / "red_triangle.png")
    sq = Image.new("RGB", (640, 480), "white")
    ImageDraw.Draw(sq).rectangle([170, 90, 470, 390], fill=(20, 180, 40))
    sq.save(out / "green_square.png")

    question = "Hello. I am holding something up to the camera. What shape and colour is it?"
    agent = [
        {"id": "synthetic-red-triangle", "pictures": ["red_triangle.png"],
         "audio": "question.wav", "text": question},
        {"id": "synthetic-two-pictures", "pictures": ["red_triangle.png", "green_square.png"],
         "picture_seconds": [2.0], "audio": "question.wav", "text": question},
    ]
    try:
        r = httpx.post(f"{speech_url.rstrip('/')}/v1/audio/speech", timeout=120,
                       json={"model": "kokoro", "input": question, "voice": "am_michael",
                             "response_format": "pcm"})
        r.raise_for_status()
    except httpx.HTTPError as exc:
        print(f"no voice clip (local speech server at {speech_url}: {exc}); "
              "start it with 'stack.sh up speech' for the agent manifest")
    else:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(24000)
            w.writeframes(r.content)
        (out / "question.wav").write_bytes(buf.getvalue())
        (out / "agent_manifest.jsonl").write_text("".join(json.dumps(e) + "\n" for e in agent))
    chat = [{"id": "synthetic-chat", "pictures": ["red_triangle.png", "green_square.png"],
             "chat": ["What shape and colour do you see?",
                      "And now? Did the shape or the colour change?"]}]
    (out / "chat_manifest.jsonl").write_text("".join(json.dumps(e) + "\n" for e in chat))
    for p in out.iterdir():
        os.chmod(p, 0o600)
    print(f"fixtures in {out}: " + ", ".join(sorted(p.name for p in out.glob("*_manifest.jsonl"))))


# ---------------------------------------------------------------- cli


def default_out() -> Path:
    return DEFAULT_OUT / dt.datetime.now().strftime("%y%m%d_%H%M%S")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="run examples")
    run.add_argument("--mode", choices=MODES, default="gemma")
    src = run.add_mutually_exclusive_group(required=True)
    src.add_argument("--manifest", type=Path, help="JSON or JSONL manifest")
    src.add_argument("--example", type=Path, action="append", help="example folder (repeatable)")
    run.add_argument("--out", type=Path, help="result folder (default ~/rs-sim/results/<time>)")
    run.add_argument("--base-url", help=f"backend (default {LOCAL_BASE_URL}; prod {PROD_BASE_URL})")
    run.add_argument("--only", action="append", help="run only this example id (repeatable)")
    run.add_argument("--fps", type=float, default=5.0)
    run.add_argument("--silence", type=float, default=4.0,
                     help="agent modes: stop this many seconds after the agent stops talking")
    run.add_argument("--max-answer", type=float, default=60.0,
                     help="agent modes: stop this many seconds after the clip at the latest")
    run.add_argument("--greeting-wait", type=float, default=20.0,
                     help="agent modes: wait at most this long for the greeting to end")
    run.add_argument("--allow-cloud-inference", action="store_true",
                     help="mode prod only: allow sending the examples to production")
    run.add_argument("--max-examples", type=int, default=3, help="mode prod: limit (default 3)")
    run.add_argument("--alias", help="mode chat: display name (the tester alias)")
    run.add_argument("--call", help="mode chat: meeting code (default: a new random code)")
    run.add_argument("--agent-wait", type=float, default=60.0,
                     help="mode chat: wait this long for an agent participant")
    run.add_argument("--reply-timeout", type=float, default=75.0,
                     help="mode chat: wait this long for each reply")
    run.add_argument("--print-only", action="store_true",
                     help="write no files; print the JSON summary")
    run.add_argument("--share-with", metavar="USER",
                     help="after the run, give this OS user read access to the result folder")
    for name, text in (("share", "give an OS user read access to a result folder"),
                       ("unshare", "remove the access of an OS user")):
        sp = sub.add_parser(name, help=text)
        sp.add_argument("run_dir", type=Path)
        sp.add_argument("--user", required=True)
    cmp = sub.add_parser("compare", help="side-by-side summary of result folders")
    cmp.add_argument("runs", type=Path, nargs="+")
    cmp.add_argument("--out", type=Path, help="folder for compare.json and compare.md")
    fx = sub.add_parser("make-fixtures", help="synthetic test examples")
    fx.add_argument("--out", type=Path, required=True)
    fx.add_argument("--speech-url", default="http://127.0.0.1:8410")
    return ap


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("livekit").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    os.umask(0o077)
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "compare":
            cmp = compare_runs(args.runs)
            out = args.out or args.runs[0]
            out.mkdir(mode=0o700, parents=True, exist_ok=True)
            (out / "compare.json").write_text(json.dumps(cmp, indent=2, ensure_ascii=False))
            (out / "compare.md").write_text(compare_markdown(cmp))
            print(f"wrote {out / 'compare.json'} and {out / 'compare.md'}")
            return 0
        if args.cmd == "make-fixtures":
            make_fixtures(args.out, args.speech_url)
            return 0
        if args.cmd == "share":
            share_run(args.run_dir, args.user)
            return 0
        if args.cmd == "unshare":
            unshare_run(args.run_dir, args.user)
            return 0
        if args.share_with and args.print_only:
            raise SimError("--share-with needs result files (not --print-only)")
        if args.share_with:
            check_share_user(args.share_with)  # refuse a bad user before the run
        examples = (load_manifest(args.manifest) if args.manifest
                    else [load_example_dir(d) for d in args.example])
        if args.only:
            examples = [e for e in examples if e.id in set(args.only)]
        for ex in examples:
            validate(ex, args.mode)
        base_url = args.base_url or (PROD_BASE_URL if args.mode == "prod" else LOCAL_BASE_URL)
        notice = check_mode_guard(args.mode, base_url, len(examples),
                                  allow_cloud=args.allow_cloud_inference,
                                  max_examples=args.max_examples)
        print(notice, flush=True)
        opt = RunOptions(
            mode=args.mode, base_url=base_url, out=args.out or default_out(), fps=args.fps,
            silence_s=args.silence, max_answer_s=args.max_answer,
            greeting_wait_s=args.greeting_wait, alias=args.alias, call=args.call,
            agent_wait_s=args.agent_wait, reply_timeout_s=args.reply_timeout,
            write=not args.print_only,
        )
        results = asyncio.run(run_batch(examples, opt))
        if args.print_only:
            print(json.dumps(results, indent=2, ensure_ascii=False))
        else:
            print(f"results in {opt.out}")
            if args.share_with:
                share_run(opt.out, args.share_with)
        return 0 if all(r["ok"] for r in results) else 1
    except SimError as exc:
        print(f"sim_call: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
