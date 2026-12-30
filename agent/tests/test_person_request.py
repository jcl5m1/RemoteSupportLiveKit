"""The caller asks for a person, and hears what really happened (#2666)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Self

import httpx
import pytest
from livekit import agents
from livekit.agents import Agent, AgentSession

from agent import person_request
from agent.join_notice import EndRequest, JoinNotice, end_request
from agent.main import SupportAgent, _wire_transcript_sources
from agent.person_request import FAILED, NO_ANSWER, PersonRequest, answer, wants_person
from agent.prompts import compose_instructions
from agent.state import AgentMode, SessionState

from .end_phrases import END
from .test_agent_core import _FakeSink, _settings, _turn
from .test_agent_tts import _ReplyLLM
from .test_join_notice import _person, _Room, _Speaker, _Voice

STATES = ("alerted", "waiting", "nobody_on_duty", "not_reached", "limit", "joined")

ASKS = """
ask for a person
Ask for a person.
Please ask for a person
I want to talk to a person.
I want to talk to a real person
I'd like to speak with a human please
can I speak to someone
Can I please talk to somebody?
I need to speak to a representative
let me talk to a human
Can't I talk to a real human?
Why can't I talk to a person
Connect me with a support person
connect me to support
transfer me to an agent
Put me through to an operator
Get me a human
get me a real person now
give me a human
I want a human
I need a human
I want a real person
I just want a real person, not a robot
I need a support person
I would like a human
Operator
operator please
Representative!
Real person please.
a human please
human agent
Could you please connect me to a human being?
Can you get me a support person?
call support
Please call customer service
alert the support team
Contact support please
Talk to a person
speak to a human
Is there a real person I can talk to?
Is there somebody I can speak with
How do I talk to a person?
Um, I want to, uh, talk to a person
I don't want to talk to you, I want a human
I don't know, call support
No, I want to talk to a human about my router
I want to talk to someone who can see
I want to talk to somebody from support
I need to talk to someone on the phone
I still want to talk to a person
Hello, I'd rather talk to a human
I want to talk to a person because this does not work
I want to talk to someone else
Can you ask for a person
I'm asking for a person
yes please ask for a person
"""

OTHER = """
There is a person in front of me
I see a person
Is that a person?
A person.
What does this person want
I don't want to talk to a person
I do not need a human
don't call support
do not ask for a person
never mind, don't get me a human
I talked to a person yesterday
I need support with my router
I need help
Can you help me?
Is anybody there?
I want to talk to someone at my bank, can you read the number
I need to speak to somebody at the pharmacy
What is the support number on this letter?
call the support hotline number for me
Is this a human voice?
Are you a human?
Are you a real person?
Am I talking to a person?
Hey agent, what is this
hey assistant what do you see
I want to talk to you
If I want to talk to a person, what do I say?
Did you call support?
He said I should talk to a person
My wife told me to call support
I need someone to read this
Can someone read this for me
I want to talk to my wife
The human body needs water
Who can I talk to about my bill at the bank
find the person in the picture
I lost my agent's card
The operator manual says press start
Read the operator manual
The support person was nice
give the person his coat
I need human resources
I want to get a person a gift
"""


def _lines(text: str) -> list[str]:
    return text.strip().splitlines()


@pytest.mark.parametrize("text", _lines(ASKS))
def test_clear_requests(text):
    assert wants_person(text)
    assert end_request(text) is EndRequest.NO


@pytest.mark.parametrize("text", [*_lines(OTHER), *END])
def test_other_speech_alerts_nobody(text):
    assert not wants_person(text)


@pytest.mark.parametrize("state", STATES)
def test_the_agents_own_voice_is_no_request(state):
    """The microphone can hear the speaker of the phone."""
    for text in (answer(state, 1), answer(state, 2), NO_ANSWER, FAILED):
        assert not wants_person(text)


def test_answers_are_true():
    assert "one support person." in answer("alerted", 1)
    assert "3 support persons." in answer("alerted", 3)
    assert "nobody got an alert" in answer("nobody_on_duty", 0)
    with pytest.raises(ValueError):
        answer("connected", 1)


def test_the_prompt_makes_no_false_promise():
    prompt = compose_instructions(AgentMode.SOLO)
    assert "human is being" not in prompt
    assert "cannot call or connect a human" in prompt
    assert wants_person("Ask for a person.") and "Ask for a person." in prompt


class _Call:
    """A real AgentSession with the real JoinNotice, and a fake backend."""

    def __init__(self, *results, mode=AgentMode.SOLO, ai_enabled=True, alerted_at=None) -> None:
        self.results = list(results)
        self.requests: list[httpx.Request] = []
        self.errors: list[BaseException] = []
        self.gate = asyncio.Event()
        self.gate.set()
        self.room = _Room()
        self.sink = _FakeSink()
        self.state = SessionState(
            session_id="s1", caller_identity="caller-1", mode=mode, ai_enabled=ai_enabled,
            support_alerted_at=alerted_at,
            _http=httpx.AsyncClient(
                transport=httpx.MockTransport(self._backend), base_url="http://backend"
            ),
        )

    async def _backend(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        await self.gate.wait()
        result = self.results.pop(0)
        if isinstance(result, int):
            return httpx.Response(result)
        return httpx.Response(200, json=_result(*result))

    async def __aenter__(self) -> Self:
        self.llm = _ReplyLLM()
        self.session = AgentSession(llm=self.llm, tts=_Voice())
        self.session.output.audio = _Speaker()
        await self.session.start(agent=Agent(instructions="x"))
        self.session.output.set_audio_enabled(self.state.ai_enabled)
        _wire_transcript_sources(self.session, self.state, self.sink)
        notice = JoinNotice(
            session=self.session, state=self.state, sink=self.sink, room=self.room, speech=None,
            permit_speech=None, remove_supporter=None, delete_room=None,
            on_error=self.errors.append, delay=0,
        )
        self.asked = PersonRequest(
            state=self.state, room=self.room, say=notice.say_fixed, on_error=self.errors.append
        )
        self.asked.attach()
        self.agent = SupportAgent(self.state, sink=self.sink)
        self.agent.person_request = self.asked
        return self

    async def __aexit__(self, *exc) -> None:
        await self.asked.aclose()
        await self.session.aclose()

    async def says(self, text: str) -> bool:
        """The caller's turn. True: the LLM may answer it."""
        try:
            await self.agent.on_user_turn_completed(
                SimpleNamespace(items=[]), await _turn(text)
            )
        except agents.StopResponse:
            return False
        return True

    async def heard(self, count: int) -> list[str]:
        async with asyncio.timeout(10):
            while len(self.sink.emitted) < count:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        return [e["text"] for e in self.sink.emitted]

    def button(self, state: str, people: int = 0, at: str = "2026-12-30T12:00:00", **more) -> None:
        asked = _result(state, people) | {"source": "button", "at": at} | more
        self.room.emit("room_metadata_changed", "{}", json.dumps({"support_request": asked}))


def _result(state: str, people: int = 0, answer_seconds: float = 120) -> dict:
    return {"state": state, "people": people, "answer_seconds": answer_seconds}


@pytest.mark.parametrize("ai_enabled", [True, False])
async def test_the_caller_hears_the_result(ai_enabled):
    async with _Call(("alerted", 2), ai_enabled=ai_enabled) as call:
        assert not await call.says("I want to talk to a person.")
        assert await call.heard(1) == [answer("alerted", 2)]
        [request] = call.requests
        assert request.url.path == "/v1/sessions/s1/support-request"
        # The LLM knows it too, so it does not promise something else.
        assert answer("alerted", 2) in json.dumps(call.session.history.to_dict())
        assert call.session.output.audio_enabled is ai_enabled
        assert call.errors == []


@pytest.mark.parametrize("state", STATES[1:])
async def test_other_results(state):
    async with _Call((state, 1)) as call:
        await call.says("Ask for a person.")
        assert await call.heard(1) == [answer(state, 1)]


@pytest.mark.parametrize("failure", [500, ("from a newer backend", 1)])
async def test_no_promise_when_the_backend_fails(failure):
    async with _Call(failure) as call:
        await call.says("Ask for a person.")
        assert await call.heard(1) == [FAILED]
        assert len(call.errors) == 1


async def test_nobody_answers():
    async with _Call(("alerted", 1, 0.3)) as call:
        await call.says("Ask for a person.")
        assert await call.heard(2) == [answer("alerted", 1), NO_ANSWER]


@pytest.mark.parametrize("event", ["supporter", "caller left"])
async def test_no_message_after_somebody_joined_or_the_caller_left(event):
    async with _Call(("alerted", 1, 0.3)) as call:
        await call.says("Ask for a person.")
        await call.heard(1)
        if event == "supporter":
            call.room.join(_person("support-abc", "Ann", "true"))
        else:
            call.room.remote_participants.clear()
        await asyncio.sleep(0.5)
        assert NO_ANSWER not in await call.heard(1)


async def test_a_second_request_while_the_first_runs():
    async with _Call(("alerted", 1), ("waiting", 1)) as call:
        call.gate.clear()
        assert not await call.says("Ask for a person.")
        await asyncio.sleep(0.05)
        assert not await call.says("I want a human!")
        call.gate.set()
        assert await call.heard(1) == [answer("alerted", 1)]
        assert len(call.requests) == 1
        await call.says("I want a human!")
        assert (await call.heard(2))[1] == answer("waiting", 1)


async def test_a_supporter_in_the_call_is_the_person(monkeypatch):
    monkeypatch.setattr("agent.main.get_agent_settings", _settings)
    async with _Call(mode=AgentMode.ASSISTED) as call:
        await call.says("Can I talk to someone who knows this?")
        assert not call.asked.claims("Can I talk to someone who knows this?")
        assert call.requests == []


async def test_a_caller_who_was_away_can_ask():
    """The mode stays WRAP_UP after the caller lost the connection and came back."""
    async with _Call(("alerted", 1), mode=AgentMode.WRAP_UP) as call:
        assert not await call.says("Ask for a person.")
        assert await call.heard(1) == [answer("alerted", 1)]


async def test_normal_words_go_to_the_llm():
    async with _Call() as call:
        assert await call.says("There is a person in front of me.")
        assert call.requests == []


async def test_the_button_gets_the_same_answer_once():
    async with _Call() as call:
        call.button("alerted", 1, answer_seconds=0.3)
        call.button("alerted", 1, answer_seconds=0.3)  # the same event again
        assert await call.heard(2) == [answer("alerted", 1), NO_ANSWER]
        call.button("limit", at="2026-12-30T12:03:00")
        assert (await call.heard(3))[2] == answer("limit", 0)
        assert call.requests == [] and call.errors == []


async def test_metadata_without_a_button_request_is_silent():
    async with _Call() as call:
        call.button("alerted", 1, source="voice")  # _ask says this
        for raw in ("", "{}", "[]", "null", '{"support_request": 1}',
                    '{"support_request": {"source": "button"}}'):
            call.room.emit("room_metadata_changed", "", raw)
        await asyncio.sleep(0.1)
        assert call.sink.emitted == []


async def test_the_wait_goes_on_after_a_restart(monkeypatch):
    monkeypatch.setattr(person_request, "ANSWER_SECONDS", 60.3)
    async with _Call(alerted_at=datetime.now(UTC) - timedelta(seconds=60)) as call:
        assert await call.heard(1) == [NO_ANSWER]
    async with _Call(alerted_at=datetime.now(UTC) - timedelta(seconds=90)) as call:
        await asyncio.sleep(0.1)
        assert call.sink.emitted == []


async def test_the_llm_does_not_get_the_request():
    """The SDK can ask the LLM before the end of the turn."""
    async with _Call() as call:
        ctx = agents.llm.ChatContext()
        ctx.items.append(await _turn("I want to talk to a person"))
        chunks = [c async for c in call.agent.llm_node(ctx, [], None)]
        assert chunks == []
