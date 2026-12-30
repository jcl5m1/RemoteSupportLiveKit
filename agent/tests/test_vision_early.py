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
    def __init__(self, *, mode=AgentMode.SOLO, ai=True, frame=True) -> None:
        self.state = SimpleNamespace(mode=mode, ai_enabled=ai, caller_identity="caller")
        self.camera = CallerCamera("caller")
        self.camera.latest = _frame() if frame else None
        self.llm = _Recorder()
        self.session = AgentSession(llm=self.llm)
        self.agent = SupportAgent(
            self.state, sink=SimpleNamespace(emit=lambda **_: None), camera=self.camera
        )

    async def __aenter__(self) -> Self:
        await self.session.start(agent=self.agent)
        return self

    async def __aexit__(self, *_) -> None:
        await self.session.aclose()

    async def turn(self, text: str, *, early: bool) -> None:
        """What the SDK does with one spoken turn."""
        activity = self.session._activity
        if early:
            activity.on_preemptive_generation(
                _PreemptiveGenerationInfo(
                    new_transcript=text, transcript_confidence=1.0, started_speaking_at=None
                )
            )
            await asyncio.sleep(0.05)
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


async def test_no_frame_is_said_in_the_early_request_too() -> None:
    async with _Call(frame=False) as call:
        await call.turn("What do you see?", early=True)
        assert len(call.llm.requests) == 1
        assert NO_FRAME in call.llm.requests[0].items[-1].content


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
