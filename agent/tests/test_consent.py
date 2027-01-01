"""What is stored about a declined and a risky question (#2906)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import httpx
import pytest
from livekit.agents import Agent, AgentSession, StopResponse, UserInputTranscribedEvent, llm

from agent import gemma, main, outage, plan, transcript_sink
from agent.main import SupportAgent, _wire_transcript_sources
from agent.plan import CONSENT, DECLINED_TEXT, RISK_NO, RISK_QUESTION, RISK_REPEAT
from agent.state import AgentMode, SessionState
from agent.transcript_sink import TranscriptSink
from tests.test_gemma import _settings
from tests.test_plan import WIRES, _Model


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


async def _stored(*turns: str, planner: _Model | None, answer: str = "Fine.", down: bool = False) -> list[tuple[str, str]]:
    """The transcript of a call with these turns of the caller."""
    backend = _Backend()
    state = _state(backend)
    sink = TranscriptSink(state=state, settings=None)
    guard = gemma.GuardedLLM(None if down else _Model(answer), planner=planner)
    session = AgentSession(llm=guard)
    _wire_transcript_sources(session, state, sink)
    await session.start(agent=Agent(instructions="x"))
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
        ctx.add_message(role="assistant" if i % 2 else "user", content=words)
    agent = SupportAgent(_state(backend, mode), sink=sink)
    await agent.on_user_turn_completed(ctx, llm.ChatMessage(role="user", content=[said[-1]]))


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(main, "get_agent_settings", _settings)


@pytest.mark.parametrize(
    ("said", "accepted"),
    [
        ((CONSENT,), True),
        (("No, thanks.",), False),
        (("Yes.",), False),  # a wish for a person
        (("A person, please.",), False),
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
