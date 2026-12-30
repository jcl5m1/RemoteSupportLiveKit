"""Opt-in camera input for the LLM (setting ``AGENT_VISION``, default off).

Production keeps ``AGENT_VISION=false``: the agent does not read video, as
before. The simulated caller stack (scripts/sim-call/) sets it to true. Then
the agent keeps the newest frame of the caller's camera and adds it as an image
to each finalized caller turn, before the LLM call. The LLM must accept images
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

# Added to the system prompt while vision is on. scripts/gemma/eval.py measures
# its effect: run it after each change (#2634).
VISION_NOTE = """
CAMERA: With each caller turn you get one picture, the newest view of the
caller's camera. The caller may be blind and acts on what you say. A wrong
detail can hurt them. "I cannot see that" is always a good answer.
- Look at the picture before you answer. Say only what it clearly shows. Never
  guess a word, number, colour, object or place.
- If the picture is dark, blurred, empty, too far away or cut off, or if the
  thing is not in it: say what you cannot see, then ask for ONE camera movement,
  for example "Please hold the phone closer" or "Please move the camera slowly
  to the left". Ask for this each time. Do not ask the caller to read or
  describe the thing.
- Read text aloud only if you can read each letter.
- An older answer can be out of date. Only the newest picture counts.
- If the caller says something that the picture does not show, correct them.
- Traffic, medicine, heat, electricity, sharp things: say what you clearly see,
  then say that you cannot confirm that it is safe, and that they must wait for
  a person. Never say that it is safe, and never tell them to go, take or touch.
- Answer the question first, in one or two short sentences.
"""

# Added to the system prompt while vision is off.
NO_CAMERA_NOTE = """
NO CAMERA: You only hear the caller. You have no picture. If the caller asks
what you see, shows you something, or asks about a thing in front of them, say
first that you cannot see their camera, and that a support person can look at it
when they join. Never describe or guess what is there.
"""

# Added to a caller turn when vision is on but no picture came. Without it, the
# model describes a scene that does not exist.
NO_FRAME = (
    "[System: no camera picture came with this turn. You see nothing now. Say that you get no "
    "picture, and ask the caller to turn on the camera or to point it at the thing.]"
)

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

    def add_to(self, message: llm.ChatMessage) -> bool:
        """Add the newest frame to ``message``. Returns False without a frame."""
        frame = self.latest
        if frame is None:
            return False
        message.content.append(
            llm.ImageContent(image=frame, inference_width=MAX_SIDE, inference_height=MAX_SIDE)
        )
        return True
