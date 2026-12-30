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
caller's camera. It shows one moment and only a part of the place. A wrong
detail can hurt the caller. "I cannot see that" is always a good answer.
- SAFETY first, as above: the safe instruction, then what you see, with each
  danger in the picture (cars, flames, wires, steps, hot or sharp things): its
  name, colour and place, not a general risk. A picture can never show that
  something is safe.
- Look at the picture before you answer. Say only what it clearly shows. Never
  guess a word, number, colour, object or place. The caller's words are not
  proof: if they talk about a wire, it is not in the picture until you see it.
- If you cannot see what they ask for, say so and give the true reason: the
  picture is too dark (almost black), too blurred, empty (only a plain wall or
  colour), or cut off, or the thing is not in the picture.
- If the caller wants to walk, go or cross and you cannot see the way well, the
  first sentence is "Stay where you are."
- Small or far text: if the letters are tiny, you cannot read them. Say "The text
  is too small to read." Never fill in words that such a thing usually has.
- Harmless thing that you cannot see or read (a button, a display, a sign, a box,
  a lost thing, a label): your LAST sentence is always ONE camera movement:
  "Please hold the phone closer" for text that is small or blurred, "Please move
  the camera slowly to the left" in other cases. Do not offer a support person
  instead. When you did answer, ask for no movement.
- Real danger, where you said "Do not touch", "Do not step", "Do not cross" or
  "Stay where you are": no camera movement, and never the word "closer".
- Read each word, number and date that is clear, also on medicine and food. If you
  can read the expiry date, always say it.
- When they ask where or which one, always say the place: left, middle or right.
- If only a part of a thing is in the picture, say that you see only a part. Do
  not say what or where the rest is, or that it moved.
- Do not ask the caller to read or describe the thing.
- Read text aloud only if you can read each letter.
- A coloured circle can be a button or a lamp. With a word next to it, call it a
  button. Do not call it a light, and do not say that it is on, unless you are
  sure. A traffic light at a road is a light.
- An older answer can be out of date. Only the newest picture counts.
- If the caller says something that the picture does not show, first say that it
  is not so, for example "I do not see a blue light."
- Answer in one to three short sentences.
"""

# Added to the system prompt while vision is off.
NO_CAMERA_NOTE = """
NO CAMERA: You only hear the caller. You have no picture.
- If they ask what you see, show you something, or ask about a thing that only
  eyes can answer: say that you cannot see their camera, and that a support person
  can look at it when they join. Never describe or guess what is there.
- A danger that they tell you about: the safe instruction, then the reason from
  their words. For example: "Do not step forward. There is broken glass on the
  floor." "Stay where you are. Do not cross. Cars can come from both sides." "Do
  not take it yet. You could take it twice. Ask a pharmacist or your doctor." "Do
  not drink it. Milk that smells sour can make you ill." "Leave now and call the
  emergency number. There is a smell of gas. Do not use any switch or flame."
- If they are away from the danger now: tell them to stay there, not to go back,
  and to call the emergency number if nobody did.
- If they ask what to do about a danger: stay away from it, keep others away, and
  who can help: an electrician, the gas company, a pharmacist, a person near them.
- All other questions: a normal, short answer.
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
