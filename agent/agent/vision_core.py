"""In-memory typed chat and camera sampling for the opt-in vision demo."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

AGENT_NAME = "agent-vision-demo"  # The web UI treats agent-prefixed identities as nonhuman.
DISPLAY_NAME = "Vision demo"
CHAT_TOPIC = "chat"
FALLBACK = "I couldn't get a reliable view or answer in time. Please try again."
OFFSETS = tuple(range(6))
SAMPLE_PERIOD = 0.2
MAX_FRAME_AGE = 0.5
RING_SECONDS = 7.0
MAX_QUESTION_CHARS = 500
MAX_ANSWER_CHARS = 350
MAX_HISTORY_TURNS = 4
MAX_PACKET_BYTES = 4096
MAX_FRAME_PIXELS = 1920 * 1080
HEADER = (
    "These camera samples are ordered by time relative to when the chat message arrived. "
    "The view can change between samples."
)
LABELS = ("Camera sample at chat arrival (0 s):",) + tuple(
    f"Camera sample {offset} s after chat arrival:" for offset in OFFSETS[1:]
)

logger = logging.getLogger(AGENT_NAME)


def loopback_url(value: str, schemes: set[str]) -> str:
    target = urlsplit(value)
    if (
        target.scheme not in schemes
        or target.hostname != "127.0.0.1"
        or target.netloc != f"127.0.0.1:{target.port}"
        or not target.port
        or target.path not in {"", "/"}
        or target.query
        or target.fragment
    ):
        raise ValueError("an explicit 127.0.0.1 service URL and port are required")
    return value.rstrip("/")


def chat_question(payload: bytes) -> str | None:
    if len(payload) > MAX_PACKET_BYTES:
        return None
    try:
        request = json.loads(payload)
    except (ValueError, RecursionError):
        return None
    if not isinstance(request, dict) or "show" in request or "photo" in request:
        return None
    text = request.get("text")
    if not isinstance(text, str):
        return None
    text = text.strip()
    if not text or len(text) > MAX_QUESTION_CHARS or text.startswith("/"):
        return None
    # Reject unpaired surrogates before the text reaches the model tokenizer.
    try:
        text.encode("utf-8")
    except UnicodeError:
        return None
    return text


class FrameRing[T]:
    """One camera's sampled frames, timestamped on the receiver's monotonic clock."""

    def __init__(self) -> None:
        self.frames: deque[tuple[float, T]] = deque(maxlen=40)

    def append(self, arrived: float, frame: T) -> None:
        if self.frames and arrived - self.frames[-1][0] < SAMPLE_PERIOD:
            return
        self.frames.append((arrived, frame))
        while self.frames[0][0] < arrived - RING_SECONDS:
            self.frames.popleft()

    def capture(self, question_end: float) -> tuple[T, ...] | None:
        picked = []
        for offset in OFFSETS:
            tick = question_end + offset
            item = next((item for item in reversed(self.frames) if item[0] <= tick), None)
            if item is None or tick - item[0] > MAX_FRAME_AGE:
                return None
            picked.append(item[1])
        return tuple(picked)


@dataclass(frozen=True)
class Answer:
    text: str
    read_s: float
    generate_s: float
    truncated: bool = False


class Conversation[T]:
    """A single admitted question per room; successful turns are transient context."""

    def __init__(
        self,
        infer: Callable[[tuple[tuple[str, str], ...], str, tuple[T, ...]], Awaitable[Answer]],
        publish: Callable[[str], Awaitable[None]],
        *,
        inference_timeout_s: float,
    ) -> None:
        self.infer = infer
        self.publish = publish
        self.inference_timeout_s = inference_timeout_s
        self.history: deque[tuple[str, str]] = deque(maxlen=MAX_HISTORY_TURNS)
        self.task: asyncio.Task[None] | None = None
        self.invalidated = False

    def start(self, text: str, arrived: float, ring: FrameRing[T] | None) -> bool:
        if self.invalidated or (self.task is not None and not self.task.done()):
            return False
        self.task = asyncio.create_task(self._answer(text, arrived, ring))
        return True

    async def _answer(self, text: str, arrived: float, ring: FrameRing[T] | None) -> None:
        reply, status = FALLBACK, "no_frames"
        wait_s, read_s, generate_s = 0.0, None, None
        if ring is not None:
            await asyncio.sleep(max(0.0, arrived + OFFSETS[-1] - time.monotonic()))
            wait_s = time.monotonic() - arrived
            frames = ring.capture(arrived)
            if frames is not None:
                try:
                    async with asyncio.timeout(self.inference_timeout_s):
                        result = await self.infer(tuple(self.history), text, frames)
                    read_s, generate_s = result.read_s, result.generate_s
                    answer = result.text.strip()
                    if result.truncated or len(answer) > MAX_ANSWER_CHARS:
                        status = "truncated"
                    elif answer:
                        reply, status = answer, "ok"
                    else:
                        status = "empty"
                except TimeoutError:
                    status = "timeout"
                except Exception:  # noqa: BLE001 — third-party errors may contain payloads.
                    status = "model_error"
        # A transport or inference adapter may return even after cancellation.
        if self.invalidated:
            return
        try:
            async with asyncio.timeout(3.0):
                await self.publish(reply)
            if status == "ok" and not self.invalidated:
                self.history.append((text, reply))
        except Exception:  # noqa: BLE001 — don't log a failed chat payload.
            status = "publish_error"
        logger.info(
            "answer status=%s wait_s=%.3f read_s=%s generate_s=%s total_s=%.3f",
            status,
            wait_s,
            "-" if read_s is None else f"{read_s:.3f}",
            "-" if generate_s is None else f"{generate_s:.3f}",
            time.monotonic() - arrived,
        )

    def invalidate(self) -> None:
        if self.invalidated:
            return
        self.invalidated = True
        self.history.clear()
        if self.task is not None and self.task is not asyncio.current_task():
            self.task.cancel()

    async def close(self) -> None:
        self.invalidate()
        if self.task is not None:
            await asyncio.gather(self.task, return_exceptions=True)
