"""What is stored about a declined and a risky question (#2906)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import httpx
import pytest
from livekit.agents import (
    Agent,
    AgentSession,
    StopResponse,
    UserInputTranscribedEvent,
    UserStateChangedEvent,
    llm,
)

from agent import gemma, main, outage, plan, transcript_sink
from agent.main import SupportAgent, _wire_transcript_sources
from agent.plan import CONSENT, DECLINED_TEXT, RISK_NO, RISK_QUESTION, RISK_REPEAT
from agent.state import AgentMode, SessionState
from agent.transcript_sink import TranscriptSink
from tests.test_gemma import _settings
from tests.test_plan import WIRES, _Model, _said


class _Backend:
    """``fail``: so many requests get no answer."""

    def __init__(self, fail: int = 0) -> None:
        self.fail, self.posts = fail, []

    async def post(self, url: str, json: dict, timeout: float) -> httpx.Response:
        self.posts.append((url, json))
        if self.fail:
            self.fail -= 1
            raise httpx.ConnectError("the words of the caller")
        return httpx.Response(200, request=httpx.Request("POST", "http://test" + url))

    def records(self) -> list[dict]:
        return [body for url, body in self.posts if url == "/v1/sessions/s1/responsibility"]

    def said(self) -> list[tuple[str, str]]:
        return [(u["role"], u["text"]) for url, body in self.posts if url.endswith("/utterances") for u in body["utterances"]]


def _state(backend: _Backend, mode: AgentMode = AgentMode.SOLO) -> SessionState:
    return SessionState(
        session_id="s1", caller_identity="caller-1", mode=mode, ai_enabled=True,
        started_at=datetime.now(UTC), _http=backend,
    )


class _Timed(Agent):
    """A session with text only has no times of the speech."""

    async def llm_node(self, chat_ctx, tools, model_settings):
        for i, item in enumerate(chat_ctx.items):
            if isinstance(item, llm.ChatMessage):
                item.metrics = _said(item.role, "", i).metrics
        async for chunk in Agent.default.llm_node(self, chat_ctx, tools, model_settings):
            yield chunk


async def _stored(*turns: str, planner: _Model | None, answer: str = "Fine.", down: bool = False) -> list[tuple[str, str]]:
    """The transcript of a call with these turns of the caller."""
    backend = _Backend()
    state = _state(backend)
    sink = TranscriptSink(state=state, settings=None)
    guard = gemma.GuardedLLM(None if down else _Model(answer), planner=planner)
    session = AgentSession(llm=guard)
    _wire_transcript_sources(session, state, sink)
    await session.start(agent=_Timed(instructions="x"))
    for words in turns:
        session.emit("user_input_transcribed", UserInputTranscribedEvent(transcript=words, is_final=True, language="en"))
        await asyncio.wait_for(session.generate_reply(user_input=words), timeout=10)
    await session.aclose()
    await guard.aclose()
    await sink.flush_and_close()
    return backend.said()


async def test_a_declined_question_is_in_the_transcript() -> None:
    """The question, and exactly the fixed text as one utterance."""
    words = "He does not breathe."
    expected = [("caller", words), ("agent", DECLINED_TEXT)]
    assert await _stored(words, planner=_Model("EMERGENCY")) == expected
    assert await _stored(words, planner=None, down=True) == expected  # Gemma does not answer
    number = "What is the emergency number?"
    assert await _stored(number, planner=_Model("NONE"), answer="It is 112. Call it now.") == [
        ("caller", number), ("agent", DECLINED_TEXT),
    ]
    assert outage.UNAVAILABLE != DECLINED_TEXT


async def test_the_consent_is_in_the_transcript() -> None:
    assert await _stored(WIRES, "I accept.", CONSENT, planner=_Model("RISKY")) == [
        ("caller", WIRES), ("agent", RISK_QUESTION),
        ("caller", "I accept."), ("agent", RISK_REPEAT),
        ("caller", CONSENT), ("agent", "Fine."),
    ]
    assert (await _stored(WIRES, "I accept.", "Okay.", planner=_Model("RISKY")))[-1] == ("agent", RISK_NO)


async def _turn(backend: _Backend, sink: TranscriptSink, *said: str, mode=AgentMode.SOLO) -> None:
    ctx = llm.ChatContext.empty()
    for i, words in enumerate(said[:-1]):
        ctx.items.append(_said("assistant" if i % 2 else "user", words, i))
    agent = SupportAgent(_state(backend, mode), sink=sink)
    await agent.on_user_turn_completed(ctx, _said("user", said[-1], len(said) - 1))


async def test_the_start_of_the_turn_is_the_first_speech_with_words() -> None:
    agent = SupportAgent(_state(_Backend()), sink=None)

    def speech(began: float, ended: float, words: str = "") -> None:
        agent.on_user_state(UserStateChangedEvent(old_state="listening", new_state="speaking", created_at=began))
        if words:
            agent.on_user_words(UserInputTranscribedEvent(transcript=words, is_final=False))
        agent.on_user_state(UserStateChangedEvent(old_state="speaking", new_state="listening", created_at=ended))

    async def began(sdk: float) -> float:
        message = llm.ChatMessage(role="user", content=["My words."], metrics={"started_speaking_at": sdk})
        await agent.on_user_turn_completed(llm.ChatContext.empty(), message)
        return message.metrics["started_speaking_at"]

    speech(100, 102, "Yes, I accept")  # LiveKit gives the start of the last part
    speech(105, 106, "sole responsibility")
    assert await began(105) == 100
    speech(110, 111)  # a cough
    speech(120, 122, "My words.")
    assert await began(120) == 120
    speech(130, 131)  # its words can still come
    speech(132, 133, "My words.")
    assert await began(132) == 130
    speech(140, 141, "Yes.")
    speech(142, 145)
    assert await began(140) == 140
    # The words of the second part come after this turn. LiveKit gives no start.
    agent.on_user_words(UserInputTranscribedEvent(transcript="I accept it.", is_final=True))
    message = llm.ChatMessage(role="user", content=["I accept it."])
    await agent.on_user_turn_completed(llm.ChatContext.empty(), message)
    assert message.metrics["started_speaking_at"] == 142


@pytest.mark.parametrize("before", [(), ("I accept.", RISK_REPEAT)])
async def test_an_early_request_does_not_answer_the_sentence(before) -> None:
    backend = _Backend()
    agent = SupportAgent(_state(backend), sink=TranscriptSink(state=_state(backend), settings=None))
    ctx = llm.ChatContext.empty()
    said = (WIRES, RISK_QUESTION, *before)
    ctx.items += [_said("assistant" if i % 2 else "user", words, i) for i, words in enumerate(said)]
    for words in (CONSENT, "Yes, I accept."):
        early = ctx.copy()
        early.add_message(role="user", content=words)  # without times
        assert [c async for c in agent.llm_node(early, [], None)] == []
        turn = ctx.copy()
        ids = [i.id for i in turn.items]
        await agent.on_user_turn_completed(turn, _said("user", words, len(said)))
        assert [i.id for i in turn.items] != ids  # so the SDK makes a new request


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(main, "get_agent_settings", _settings)


@pytest.mark.parametrize(
    ("said", "accepted"),
    [
        ((CONSENT,), True),
        (("No, thanks.",), False),
        (("I accept.", RISK_REPEAT, "Yes."), False),
        (("I accept.", RISK_REPEAT, CONSENT), True),
        (("I accept.",), None),
        (("My printer does not print.",), None),
        ((CONSENT, "Switch off the breaker.", "Can I climb on my roof?"), None),
    ],
)
async def test_the_record(said, accepted) -> None:
    backend = _Backend()
    sink = TranscriptSink(state=_state(backend), settings=None)
    await _turn(backend, sink, WIRES, RISK_QUESTION, *said)
    await sink.flush_and_close()
    if accepted is None:
        assert backend.records() == []
        return
    (record,) = backend.records()
    assert record.pop("client_event_id") and datetime.fromisoformat(record.pop("occurred_at")).tzinfo
    assert record == {
        "accepted": accepted, "text_version": plan.RISK_TEXT_VERSION, "asked": RISK_QUESTION,
        "question": WIRES, "words": said[-1],
    }


async def test_with_a_supporter_in_the_lead_nothing_is_spoken_or_recorded() -> None:
    backend = _Backend()
    sink = TranscriptSink(state=_state(backend), settings=None)
    for said in ((WIRES,), (WIRES, RISK_QUESTION, CONSENT)):
        with pytest.raises(StopResponse):
            await _turn(backend, sink, *said, mode=AgentMode.ASSISTED)
    await sink.flush_and_close()
    assert backend.posts == []


async def test_a_record_is_sent_again_or_reported(caplog, monkeypatch) -> None:
    async def send(backend: _Backend) -> None:
        sink = TranscriptSink(state=_state(backend), settings=None)
        await _turn(backend, sink, WIRES, RISK_QUESTION, CONSENT)
        await sink.flush_and_close()  # no long wait at the end of the call

    backend = _Backend(fail=2)
    await asyncio.wait_for(send(backend), timeout=2)
    assert len(backend.records()) == 3
    assert len({r["client_event_id"] for r in backend.records()}) == 1
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    await asyncio.wait_for(send(_Backend(fail=99)), timeout=2)
    assert "responsibility record lost" in caplog.text
    assert WIRES not in caplog.text and "the words of the caller" not in caplog.text
    assert transcript_sink.MAX_RETRIES > 1
