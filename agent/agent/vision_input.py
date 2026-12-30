"""Opt-in camera input for the LLM (setting ``AGENT_VISION``, default off).

Production keeps ``AGENT_VISION=false``: the agent does not read video, as
before. The simulated caller stack (scripts/sim-call/) sets it to true. Then
the agent keeps the newest frame of the caller's camera and adds it as an image
to the caller's turn in each LLM request. The LLM must accept images
(OpenAI-compatible ``image_url`` content).

Only the caller's camera is read, for the same reason the input pipeline is
bound to the caller (agent/main.py).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

from livekit import rtc
from livekit.agents import llm

logger = logging.getLogger("support-agent.vision")

# Added to the system prompt while vision is on.
VISION_NOTE = """
CAMERA: You can see the caller's camera. Each caller turn has an image of the
current camera view. Use it when the caller asks about what they show you.
Describe what you see in short spoken sentences.
"""

# Send a frame at most this size to the LLM (pixels on the longer side).
MAX_SIDE = 1024


class CallerCamera:
    """The newest frame of one participant's camera track."""

    def __init__(self, identity: str) -> None:
        self._identity = identity
        self._task: asyncio.Task | None = None
        self.latest: rtc.VideoFrame | None = None

    def attach(self, room: rtc.Room) -> None:
        @room.on("track_subscribed")
        def _on_subscribed(track, _publication, participant) -> None:
            self._maybe_watch(track, participant)

        @room.on("track_unsubscribed")
        def _on_unsubscribed(track, _publication, participant) -> None:
            if participant.identity == self._identity and track.kind == rtc.TrackKind.KIND_VIDEO:
                self._stop()
                self.latest = None

        for participant in room.remote_participants.values():
            for publication in participant.track_publications.values():
                if publication.track is not None:
                    self._maybe_watch(publication.track, participant)

    def _maybe_watch(self, track, participant) -> None:
        if participant.identity != self._identity or track.kind != rtc.TrackKind.KIND_VIDEO:
            return
        self._stop()
        self._task = asyncio.create_task(self._read(track))

    def _stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def _read(self, track) -> None:
        stream = rtc.VideoStream(track)
        try:
            async for event in stream:
                self.latest = event.frame
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("caller camera stream failed")
        finally:
            with contextlib.suppress(Exception):
                await stream.aclose()

    async def aclose(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def with_picture(self, chat_ctx: llm.ChatContext) -> llm.ChatContext:
        """A copy of ``chat_ctx`` for one LLM request: the newest frame is in the
        caller's turn that waits for an answer.

        Call this when the request is made, not in ``on_user_turn_completed``:
        livekit-agents can make the request before that hook (#2668). The
        history of the session gets no picture.
        """
        copy = chat_ctx.copy()
        turn = next(
            (
                i
                for i in range(len(copy.items) - 1, -1, -1)
                if isinstance(copy.items[i], llm.ChatMessage)
                and copy.items[i].role in ("user", "assistant")
            ),
            None,
        )
        if turn is None or copy.items[turn].role != "user":
            return copy  # for example the greeting: no caller turn waits
        message = copy.items[turn].model_copy(
            update={"content": list(copy.items[turn].content)}
        )
        if not self.add_to(message):
            logger.info("vision on, but no caller camera frame for this turn")
        copy.items[turn] = message
        return copy

    def add_to(self, message: llm.ChatMessage) -> bool:
        """Add the newest frame to ``message``. Returns False without a frame."""
        frame = self.latest
        if frame is None:
            return False
        message.content.append(
            llm.ImageContent(image=frame, inference_width=MAX_SIDE, inference_height=MAX_SIDE)
        )
        return True
