"""The LLM request with early answer generation: the picture and the gate (#2668).

livekit-agents starts the LLM request when the caller's words are final, before
``on_user_turn_completed``. A picture that is added there comes too late: the SDK
compares only the text and uses the early answer.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Self

import pytest
from livekit import rtc
from livekit.agents import AgentSession, llm
from livekit.agents.voice.audio_recognition import (
    _compute_end_of_turn_metrics,
    _EndOfTurnInfo,
    _PreemptiveGenerationInfo,
)

from agent import vision_input
from agent.main import SupportAgent
from agent.state import AgentMode
from agent.vision_input import NO_FRAME, CallerCamera


class _Recorder(llm.LLM):
    """Keeps what each request had at the time of the request."""

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[llm.ChatContext] = []

    def chat(self, *, chat_ctx, tools=None, conn_options, **kwargs):
        # A snapshot: the SDK changes the message object after the early request,
        # and the picture then seems to be in a request that never had it.
        self.requests.append(
            llm.ChatContext(
                [
                    i.model_copy(update={"content": list(i.content)})
                    if isinstance(i, llm.ChatMessage)
                    else i
                    for i in chat_ctx.items
                ]
            )
        )
        return _Reply(self, chat_ctx=chat_ctx, tools=tools or [], conn_options=conn_options)


class _Reply(llm.LLMStream):
    async def _run(self) -> None:
        self._event_ch.send_nowait(
            llm.ChatChunk(id="1", delta=llm.ChoiceDelta(role="assistant", content="I see it."))
        )


@pytest.fixture(autouse=True)
def _wake_phrase(monkeypatch) -> None:
    settings = SimpleNamespace(wake_phrases=("hey assistant",))
    monkeypatch.setattr("agent.main.get_agent_settings", lambda: settings)


def _frame() -> rtc.VideoFrame:
    return rtc.VideoFrame(8, 8, rtc.VideoBufferType.RGBA, bytes(8 * 8 * 4))


def _pictures(ctx: llm.ChatContext) -> int:
    return sum(
        isinstance(c, llm.ImageContent)
        for item in ctx.items
        if isinstance(item, llm.ChatMessage)
        for c in item.content
    )


class _Call:
    def __init__(self, *, mode=AgentMode.SOLO, ai=True, vision=True) -> None:
        self.state = SimpleNamespace(
            mode=mode, supporter_waits=False, ai_enabled=ai, caller_identity="caller", support_unverified=False
        )
        self.camera = CallerCamera("caller")
        self.camera.latest = _frame()
        self.llm = _Recorder()
        self.session = AgentSession(llm=self.llm)
        self.agent = SupportAgent(
            self.state,
            sink=SimpleNamespace(emit=lambda **_: None),
            camera=self.camera if vision else None,
        )

    async def __aenter__(self) -> Self:
        await self.session.start(agent=self.agent)
        return self

    async def __aexit__(self, *_) -> None:
        await self.session.aclose()

    def answers(self) -> int:
        items = self.agent.chat_ctx.items
        return sum(getattr(i, "role", "") == "assistant" for i in items)

    async def turn(self, text: str, *, early: bool, between=None) -> None:
        """What the SDK does with one spoken turn. ``between`` runs after the
        early request and before the end of the turn."""
        activity = self.session._activity
        if early:
            activity.on_preemptive_generation(
                _PreemptiveGenerationInfo(
                    new_transcript=text, transcript_confidence=1.0, started_speaking_at=None
                )
            )
            await asyncio.sleep(0.05)
        if between is not None:
            between()
        activity.on_end_of_turn(_end_of_turn(text))
        await asyncio.sleep(0.2)


def _end_of_turn(text: str) -> _EndOfTurnInfo:
    return _EndOfTurnInfo(
        skip_reply=False,
        new_transcript=text,
        transcript_confidence=1.0,
        metrics=_compute_end_of_turn_metrics(
            speech_start_time=None,
            last_speaking_time=None,
            last_final_transcript_time=None,
            now=time.time(),
        ),
    )


@pytest.mark.parametrize("early", [False, True])
async def test_the_used_answer_has_the_picture(early) -> None:
    async with _Call() as call:
        await call.turn("Which button is it?", early=early)
        assert len(call.llm.requests) == 1  # the early answer is used, not made again
        assert _pictures(call.llm.requests[0]) == 1


async def test_without_vision_the_early_answer_is_used() -> None:
    async with _Call(vision=False) as call:
        await call.turn("Which button is it?", early=True)
        assert [_pictures(r) for r in call.llm.requests] == [0]
        assert call.answers() == 1


async def test_only_the_newest_turn_gets_a_picture_and_the_history_keeps_none() -> None:
    async with _Call() as call:
        await call.turn("Which button is it?", early=True)
        await call.turn("And now?", early=True)
        assert [_pictures(r) for r in call.llm.requests] == [1, 1]
        users = [i for i in call.llm.requests[1].items if getattr(i, "role", "") == "user"]
        assert [i.text_content for i in users] == ["Which button is it?", "And now?"]
        assert isinstance(users[1].content[-1], llm.ImageContent)
        assert _pictures(call.agent.chat_ctx) == 0


@pytest.mark.parametrize("early", [False, True])
@pytest.mark.parametrize("setup", [{"ai": False}, {"mode": AgentMode.ASSISTED}])
async def test_no_request_when_the_agent_must_not_answer(setup, early) -> None:
    """AI off, or a support person leads and the caller did not ask the agent:
    the caller's words must not go to the LLM."""
    async with _Call(**setup) as call:
        await call.turn("Which button is it?", early=early)
        assert call.llm.requests == []


async def test_the_greeting_needs_no_caller_turn() -> None:
    async with _Call() as call:
        await asyncio.wait_for(call.session.generate_reply(instructions="Greet."), timeout=5)
        assert [_pictures(r) for r in call.llm.requests] == [0]


async def test_a_direct_question_with_a_support_person_has_the_picture() -> None:
    async with _Call(mode=AgentMode.ASSISTED) as call:
        await call.turn("Hey assistant, which button is it?", early=True)
        assert [_pictures(r) for r in call.llm.requests] == [1]


def _set(call, **values):
    return lambda: call.state.__dict__.update(values)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ({"ai_enabled": False}, {"ai_enabled": True}),
        ({"mode": AgentMode.ASSISTED}, {"mode": AgentMode.SOLO}),
    ],
)
async def test_the_agent_may_answer_from_the_middle_of_a_turn(before, after) -> None:
    """Nothing is sent before the change. The turn then gets a real answer, not
    the empty early one."""
    async with _Call() as call:
        call.state.__dict__.update(before)
        seen = []

        def change() -> None:
            seen.append(len(call.llm.requests))
            call.state.__dict__.update(after)

        await call.turn("Which button is it?", early=True, between=change)
        assert seen == [0]
        assert len(call.llm.requests) == 1
        assert _pictures(call.llm.requests[0]) == 1
        assert call.answers() == 1
        # The next turn is normal again: its early answer is used.
        await call.turn("And now?", early=True)
        assert len(call.llm.requests) == 2 and call.answers() == 2


@pytest.mark.parametrize("after", [{"ai_enabled": False}, {"mode": AgentMode.ASSISTED}])
async def test_the_agent_must_be_silent_from_the_middle_of_a_turn(after) -> None:
    """The early request was made while the AI answered. No other one follows."""
    async with _Call() as call:
        await call.turn("Which button is it?", early=True, between=_set(call, **after))
        assert len(call.llm.requests) == 1
        assert call.answers() == 0
        await call.turn("Is it the red one?", early=True)
        assert len(call.llm.requests) == 1
        assert call.answers() == 0


async def test_ai_off_stops_a_greeting_too() -> None:
    async with _Call(ai=False) as call:
        await asyncio.wait_for(call.session.generate_reply(instructions="Greet."), timeout=5)
        assert call.llm.requests == []


async def test_no_frame_is_said_in_the_early_request_too() -> None:
    async with _Call() as call:
        call.camera.latest = None
        await call.turn("What do you see?", early=True)
        assert len(call.llm.requests) == 1
        assert NO_FRAME in call.llm.requests[0].items[-1].content


# --- spoken feedback (#2684) ------------------------------------------------


def _with_feedback(call) -> None:
    from agent.feedback import FeedbackFlow

    async def saved(item) -> bool:
        return True

    store = SimpleNamespace(save=saved, add=lambda item: None)
    settings = SimpleNamespace(
        feedback_enabled=True,
        feedback_silence_seconds=5.0,
        feedback_no_speech_seconds=5.0,
        feedback_more_seconds=5.0,
        feedback_max_seconds=60.0,
    )
    call.state.session_id = "s1"
    call.state.now_offset_ms = lambda: 0
    flow = FeedbackFlow(
        session=call.session,
        state=call.state,
        sink=SimpleNamespace(emit=lambda **_: None),
        settings=settings,
        store=store,
    )

    async def silent(text) -> None:
        return None

    flow._say = silent
    call.agent.feedback = flow


@pytest.mark.parametrize("early", [False, True])
async def test_feedback_makes_no_request(early) -> None:
    async with _Call(vision=False) as call:
        _with_feedback(call)
        for text in ("Feedback, it is too slow.", "It is also too loud.", "No."):
            await call.turn(text, early=early)
        assert call.llm.requests == []
        call.agent.feedback._reset()
        call.agent.feedback = None  # its close needs a real session


async def test_words_that_are_no_feedback_get_an_answer() -> None:
    async with _Call(vision=False) as call:
        _with_feedback(call)
        await call.turn("I got no feedback from the shop.", early=True)
        assert (len(call.llm.requests), call.answers()) == (1, 1)
        # "Do you want to leave feedback?" Another question is no answer to that.
        await call.turn("How do I give feedback?", early=True)
        assert len(call.llm.requests) == 1
        await call.turn("What is the red light?", early=True)
        assert (len(call.llm.requests), call.answers()) == (2, 2)
        # "No": the AI answers the first words.
        await call.turn("How do I give feedback?", early=True)
        await call.turn("No.", early=True)
        assert (len(call.llm.requests), call.answers()) == (3, 3)
        call.agent.feedback = None


# --- the caller asks before the first frame (#2691) -------------------------


def _camera_on(call, *, muted=False) -> None:
    publication = SimpleNamespace(kind=rtc.TrackKind.KIND_VIDEO, muted=muted)
    caller = SimpleNamespace(track_publications={"TR": publication})
    call.camera._room = SimpleNamespace(remote_participants={"caller": caller})


def _no_picture(ctx: llm.ChatContext) -> bool:
    return NO_FRAME in ctx.items[-1].content


def _frame_arrives(call, seconds: float) -> None:
    asyncio.get_running_loop().call_later(
        seconds, lambda: setattr(call.camera, "latest", _frame())
    )


@pytest.mark.parametrize("early", [False, True])
async def test_the_request_waits_for_the_first_frame(early) -> None:
    async with _Call() as call:
        call.camera.latest = None
        _camera_on(call)
        _frame_arrives(call, 0.1)
        await call.turn("What is this?", early=early)
        assert [_pictures(r) for r in call.llm.requests] == [1]
        assert call.answers() == 1


@pytest.mark.parametrize("early", [False, True])
async def test_no_frame_in_time_is_said(early, monkeypatch) -> None:
    monkeypatch.setattr(vision_input, "FIRST_FRAME_SECONDS", 0.1)
    async with _Call() as call:
        call.camera.latest = None
        _camera_on(call)
        await call.turn("What is this?", early=early)
        assert [_no_picture(r) for r in call.llm.requests] == [True]
        assert call.answers() == 1


@pytest.mark.parametrize("muted", [None, True])
async def test_no_wait_with_the_camera_off(muted) -> None:
    async with _Call() as call:
        call.camera.latest = None
        if muted:
            _camera_on(call, muted=True)
        start = time.monotonic()
        await call.camera.wait_for_frame()
        assert time.monotonic() - start < 0.05
        await call.turn("What is this?", early=True)
        assert [_no_picture(r) for r in call.llm.requests] == [True]


@pytest.mark.parametrize(
    ("before", "after", "pictures"),
    [
        (None, _frame, [0, 1]),  # the camera starts after the early request
        (_frame, lambda: None, [1, 0]),  # the caller switches it off
        (_frame, _frame, [1]),  # normal video: the early answer is good
    ],
)
async def test_an_answer_with_another_picture_is_not_used(before, after, pictures) -> None:
    async with _Call() as call:
        call.camera.latest = before() if before else None

        def change() -> None:
            call.camera.latest = after()

        await call.turn("What is this?", early=True, between=change)
        assert [_pictures(r) for r in call.llm.requests] == pictures
        assert call.answers() == 1


async def test_a_picture_that_became_old_is_replaced(monkeypatch) -> None:
    monkeypatch.setattr(vision_input, "MAX_EARLY_AGE", 0.01)
    async with _Call() as call:

        def change() -> None:
            call.camera.latest = _frame()

        await call.turn("What is this?", early=True, between=change)
        assert [_pictures(r) for r in call.llm.requests] == [1, 1]
        assert call.answers() == 1


async def test_a_stopped_video_is_no_picture(monkeypatch) -> None:
    async with _Call() as call:
        call.camera._frame_at -= vision_input.MAX_FRAME_AGE + 1
        await call.turn("What is this?", early=True)
        assert [_no_picture(r) for r in call.llm.requests] == [True]


async def test_nothing_is_sent_if_the_ai_goes_off_during_the_wait() -> None:
    async with _Call() as call:
        call.camera.latest = None
        _camera_on(call)
        _frame_arrives(call, 0.15)
        await call.turn("What is this?", early=True, between=_set(call, ai_enabled=False))
        assert call.llm.requests == []


def test_a_muted_camera_has_no_picture() -> None:
    camera = CallerCamera("caller")
    handlers = {}
    camera.attach(
        SimpleNamespace(
            on=lambda name: lambda f: handlers.setdefault(name, f), remote_participants={}
        )
    )
    camera.latest = _frame()
    video = SimpleNamespace(kind=rtc.TrackKind.KIND_VIDEO)
    handlers["track_muted"](SimpleNamespace(identity="support-1"), video)
    assert camera.latest is not None
    handlers["track_muted"](SimpleNamespace(identity="caller"), video)
    assert camera.latest is None
