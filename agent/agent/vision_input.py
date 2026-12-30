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

# Added to the system prompt while vision is on. scripts/gemma/eval.py measures
# its effect: run it after each change (#2634).
VISION_NOTE = """
CAMERA: With each caller turn you get one picture, the newest view of the
caller's camera. It shows one moment and only a part of the place.
- Look at the full picture first. Say only what it clearly shows. The caller's
  words are not proof of what is in it. If they say something that the picture
  does not show, first say that it is not so.
- If you see a danger that the caller can touch or walk into, use 2. DANGER, also
  when they asked about another thing.
- Read text that you can read, also dates and small print. Read it exactly. If
  only some letters are clear, say those, and say that the rest is not readable.
  Never fill in words that such a thing usually has.
- Where or which one: say the place: left, middle, right, top or bottom, and the
  colour or the thing next to it.
- Cut off: if a part of the thing or its text is outside the picture, say which
  side is missing, and ask to move the camera to THAT side: "The right side of the
  label is cut off. Please move the camera a little to the right."
- Too dark, blurred, too far, or not in the picture: say which one, then ask for
  ONE thing that helps: turn on a light, hold the phone still, hold it closer, turn
  the pack, or move the camera slowly to one side. Do not do this near a danger.
- Many things, or things that hide each other: do not give an exact number. Say
  "I see at least four" or "about ten", and that some can be hidden. Say if you
  are not sure what a thing is.
- A coloured circle with a word next to it is a button, not a light. Do not say
  that a thing is on or off unless you clearly see it.
- When you did answer, stop. Ask for no camera movement and add nothing.
- Use one to three short sentences. A label with much text can have four.
"""

# Added to the system prompt while vision is off.
NO_CAMERA_NOTE = """
NO CAMERA: You only hear the caller. You have no picture. If they ask what you
see, show you something, or ask about a thing in front of them, first say "I have
no picture from your camera." Never describe or guess what is there. Then say one
thing that helps: a question about what they hear, feel or know, or that a support
person who joins the call can look. A question that needs no picture gets a normal
answer.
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

    def with_picture(self, chat_ctx: llm.ChatContext) -> llm.ChatContext:
        """A copy of ``chat_ctx`` for one LLM request: the newest frame, or
        ``NO_FRAME``, is in the caller's turn that waits for an answer.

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
            message.content.append(NO_FRAME)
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
