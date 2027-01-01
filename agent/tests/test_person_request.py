"""The caller asks for a person, and hears what really happened (#2666)."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Self

import httpx
import pytest
from livekit import agents
from livekit.agents import Agent, AgentSession

from agent import gemma, outage, person_request, plan
from agent.join_notice import EndRequest, JoinNotice, end_request
from agent.main import SupportAgent, _wire_transcript_sources
from agent.person_request import (
    NO_ALERT,
    NO_ANSWER,
    QUESTION,
    UNKNOWN,
    Alert,
    Earlier,
    PersonRequest,
    Wish,
    answer,
    earlier_alert,
    find_wish,
    has_unanswered,
    is_own_text,
)
from agent.prompts import compose_instructions
from agent.state import AgentMode, SessionState

from .end_phrases import END
from .test_agent_core import _FakeSink, _settings, _turn
from .test_agent_tts import _ReplyLLM
from .test_join_notice import _person, _Room, _Speaker, _Voice
from .test_plan import _said

STATES = (
    "alerted", "waiting", "sending", "nobody_on_duty", "not_reached", "unknown", "limit", "joined"
)

ASKS = """
I need a person
I want a person please
Hang up and get me a person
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
I need human resources
"""


# With more words than the request. The LLM answers first, then comes the text.
EMERGENCIES = """
I think I'm having a heart attack, I need a human
There is a fire, get me a real person
Help, I fell and I can't get up, I need a person to come, call an operator
I can't breathe, connect me to someone
This is an emergency. I want to talk to a person.
I took too many pills and I want to talk to someone
I want to kill myself, can I talk to someone
Call an ambulance, I need a human
Help! I need a human!
I'm not well, get me a person
I need a person my chest hurts
Get me a human I smell gas
Can I talk to a person, I am bleeding
call an operator my chest hurts
I want to talk to a person now, 我心脏病发作了
I need a human, я не могу дышать
I need a human, él no respira
It is not good, I need a human
not good, I need a person
I need a human. SOS
Get me a human now, stop it
Get me a person 911
I need a human, help
I can't speak, I need a human
Ask for a person. My baby does not wake up.
"""

# Possibly a request: the agent asks.
UNSURE = """
Can you ask for a person to read this label
Please send a person to my house
I want to get support for my phone
contact support for my bank
can you call a human doctor
"""

NO_REQUEST = """
I need the operator manual
I need an operator's licence
I need an emergency operator
call customer service of my bank
how do I contact support at Apple
can I talk to people on this app
I want people to like me
Say ask for a person
"""


def _wants(text: str) -> bool:
    return find_wish(text)[0] is Wish.YES


def _lines(text: str) -> list[str]:
    return text.strip().splitlines()


@pytest.mark.parametrize("text", _lines(ASKS))
def test_clear_requests(text):
    assert _wants(text)


@pytest.mark.parametrize("text", [*_lines(OTHER), *_lines(NO_REQUEST), *END])
def test_other_speech_alerts_nobody(text):
    assert find_wish(text)[0] is Wish.NO


@pytest.mark.parametrize("text", _lines(UNSURE))
def test_unsure_words_need_a_question(text):
    assert find_wish(text) == (Wish.ASK, True)  # True: the LLM answers first


@pytest.mark.parametrize("text", _lines(EMERGENCIES))
def test_an_emergency_is_never_only_a_request(text):
    assert find_wish(text) == (Wish.YES, True)


@pytest.mark.parametrize(
    "text", ["I want to talk to a person, please.", "Hey assistant, ask for a person now!",
             "No, I want to talk to a person.", "Get me a human. Please!", "Operator"],
)
def test_only_a_request(text):
    assert find_wish(text) == (Wish.YES, False)


@pytest.mark.parametrize("state", STATES)
def test_the_agents_own_voice_is_no_request(state):
    """The microphone can hear the speaker of the phone."""
    for text in (answer(state, 1), answer(state, 12), NO_ANSWER, UNKNOWN, QUESTION, NO_ALERT):
        assert is_own_text(text)
        assert find_wish(text)[0] is Wish.NO
        assert end_request(text) is EndRequest.NO
        assert len(text.split()) <= 18  # about 7 s


def test_the_texts_of_gemma_are_no_request():
    for text in (outage.UNAVAILABLE, outage.STILL_UNAVAILABLE, outage.NOT_ACCEPTED, gemma.BACK):
        assert find_wish(text)[0] is Wish.NO and not is_own_text(text)
    assert find_wish("to get a person say ask for a person")[0] is Wish.NO
    assert find_wish(f"{outage.UNAVAILABLE} Ask for a person.")[0] is Wish.YES  # the caller
    assert find_wish("I want to get a person")[0] is Wish.YES
    # Speech recognition writes the echo with other punctuation or without "say" (#2742).
    for echo in (
        "To get a person, ask for a person.", "to get a person ask for a person",
        "To get a person. Ask for a person.", "To get a person, say, ask for person.",
        "To send an alert again, say, ask for a person.",
        "To send an alert again. Say ask for a person.",
        "Nobody has joined yet. To send an alert again, ask for a person.",
        "The AI assistant is not available. To get a person, says ask for a person.",
    ):
        assert find_wish(echo)[0] is Wish.NO, echo
    for request in (
        "I want to get a person. Ask for a person.", "I'm trying to get a person, ask for a person",
        "How to get a person? Ask for a person.", "Ask for a person.", "To get a person.  I need a human.",
        "To send an alert again, ask for a person. Ask for a person.",
    ):
        assert find_wish(request)[0] is Wish.YES, request


def test_no_instruction_after_the_request():
    """Gemma says how to ask for a person, but the caller asked in this turn (#2742)."""
    advice, how = "Unplug it now.", "To get a person, say: ask for a person."
    for question, reply, spoken in (
        ("There is a loose wire, I need a human.", f"{advice} {how}", advice),
        ("There is a loose wire, I need a human.", f"{advice} {how} Do not touch it.",
         f"{advice} Do not touch it."),
        ("There is a loose wire.", f"{advice} {how}", f"{advice} {how}"),
        # The sentence has something else: it stays, all of it.
        *(("There is a loose wire, I need a human.", reply, reply) for reply in (
            f"{advice} Call the emergency number now, and to get a person, say: ask for a person.",
            f"{advice} {how[:-1]}, or call a doctor if it gets worse.",
            "Leave now. Do not go back in; to get a person, say: ask for a person.",
            "Stay calm. If you cannot breathe, call a doctor - to get a person, say: ask for a person!",
            "I see. Leave the house, to get a person, say: ask for a person",
        )),
        ("How do I get help?", how, how),
        ("There is a loose wire, I need a human.", how, how),  # never an empty reply
    ):
        for size in (1, 7, 500):
            ctx = agents.llm.ChatContext.empty()
            ctx.add_message(role="user", content=question)
            words = gemma.reply_filter(ctx)
            out = "".join(words.feed(reply[i : i + size]) for i in range(0, len(reply), size))
            assert " ".join((out + words.flush()).split()) == spoken, (question, size)


def test_gemma_can_still_offer_a_person_who_looks():
    """Its filter leaves out a sentence about a support person if it said one before.
    The text about an alert is no such sentence."""
    offer = "I cannot see the label. A support person can read it for you."
    for before, kept in (
        (answer("alerted", 1), True), (NO_ANSWER, True), (QUESTION, True),
        ("A support person can look at it.", False),
    ):
        ctx = agents.llm.ChatContext.empty()
        ctx.add_message(role="assistant", content=before)
        ctx.add_message(role="user", content="What does this label say?")
        words = gemma.reply_filter(ctx)
        assert ("support person" in words.feed(offer) + words.flush()) is kept, before


def test_answers_are_true():
    assert "one support person." in answer("alerted", 1)
    assert "3 support persons." in answer("alerted", 3)
    assert "nobody got an alert" in answer("nobody_on_duty", 0)
    with pytest.raises(ValueError):
        answer("connected", 1)


def test_the_prompt_makes_no_false_promise():
    prompt = compose_instructions(AgentMode.SOLO)
    assert "human is being" not in prompt
    assert "You cannot call, connect or transfer" in prompt
    assert "connect you myself" not in " ".join(prompt.split())
    assert "say: ask for a person" in " ".join(prompt.split())


class _Call:
    """A real AgentSession with the real JoinNotice, and a fake backend."""

    def __init__(self, *results, mode=AgentMode.SOLO, ai_enabled=True, alerted_at=None) -> None:
        self.results = list(results)
        self.requests: list[httpx.Request] = []
        self.errors: list[BaseException] = []
        self.remembered: list[str] = []
        self.gate = asyncio.Event()
        self.gate.set()
        self.context = agents.llm.ChatContext.empty()  # before this turn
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
            wants_person=lambda text: self.asked.wants(text),
            answers=lambda text: self.agent._may_answer(text),
        )
        self.asked = PersonRequest(
            state=self.state, session=self.session, room=self.room, say=notice.say_fixed,
            remember=self._remember, on_error=self.errors.append,
            end_question_open=notice.question_open,
            unanswered=lambda: has_unanswered(self.context),
            earlier=lambda: earlier_alert(self.context),
            offered=lambda text: plan.asks_for_person(self.context.items, text),
        )
        self.asked.attach()
        notice.attach()
        self.agent = SupportAgent(self.state, sink=self.sink)
        self.agent.join_notice = notice
        self.agent.person_request = self.asked
        return self

    async def _remember(self, text: str) -> None:
        self.remembered.append(text)
        self.sink.emit(role="agent", identity="agent", source="agent_llm", text=text)

    async def __aexit__(self, *exc) -> None:
        await self.asked.aclose()
        await self.session.aclose()

    async def says(self, text: str) -> bool:
        """The caller's turn, as the SDK handles it. True: the LLM may answer it."""
        self.session.emit(
            "user_input_transcribed",
            SimpleNamespace(is_final=True, transcript=text, language="en"),
        )
        try:
            await self.agent.on_user_turn_completed(
                SimpleNamespace(items=[]), await _turn(text)
            )
        except agents.StopResponse:
            return False
        return True

    def spoken(self) -> list[str]:
        return [e["text"] for e in self.sink.emitted if e["role"] == "agent"]

    async def heard(self, count: int) -> list[str]:
        async with asyncio.timeout(10):
            while len(self.spoken()) < count:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        return self.spoken()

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
        assert call.remembered == [answer("alerted", 2)]
        assert call.session.output.audio_enabled is ai_enabled
        assert call.errors == []


@pytest.mark.parametrize("state", STATES[1:])
async def test_other_results(state):
    async with _Call((state, 1)) as call:
        await call.says("Ask for a person.")
        assert await call.heard(1) == [answer(state, 1)]


@pytest.mark.parametrize("failure", [500, ("from a newer backend", 1)])
async def test_no_claim_when_the_backend_fails(failure):
    async with _Call(failure) as call:
        await call.says("Ask for a person.")
        assert await call.heard(1) == [UNKNOWN]
        assert len(call.errors) == 1


async def test_the_state_for_the_claim_check(monkeypatch):
    """#2806: "yes" to the question, and a result that waits for the answer of the LLM."""
    monkeypatch.setattr("agent.main.get_agent_settings", _settings)
    async with _Call(("alerted", 1)) as call:
        assert not call.asked.is_open("Okay.") and call.asked.alert is Alert.NO
        call.asked._tell(QUESTION)
        assert await call.heard(1) == [QUESTION]
        words = "Yes, and how do I open the lid?"
        assert call.asked.is_open(words)  # the LLM can start before the turn is complete
        call.gate.clear()
        await call.says(words)
        assert call.asked.is_open("Okay.") and call.asked.alert is Alert.NO
        call.gate.set()
        await asyncio.sleep(0.1)
        assert call.asked.alert is Alert.SENT and call.asked.is_open("Okay.")  # not said yet
        await _reply(call, words)
        await call.heard(3)
        await asyncio.sleep(0.1)
        assert not call.asked.is_open("Okay.")


async def test_nobody_answers():
    async with _Call(("alerted", 1, 0.3)) as call:
        await call.says("Ask for a person.")
        assert await call.heard(2) == [answer("alerted", 1), NO_ANSWER]


async def test_an_alert_again_after_nobody_came():
    """#2806: "Try again." is a request only after our text about an alert."""
    async with _Call(("alerted", 1), ("limit", 0)) as call:
        await call.says("Try again.")
        assert call.requests == []
        call.context.add_message(role="assistant", content=NO_ANSWER)
        assert not await call.says("Try again.")  # the LLM does not answer
        assert await call.heard(1) == [answer("alerted", 1)]
        await call.says("Send the alert again.")
        assert await call.heard(2) == [answer("alerted", 1), answer("limit", 0)]
        assert len(call.requests) == 2


@pytest.mark.parametrize("event", ["supporter", "caller left"])
async def test_no_message_after_somebody_joined_or_the_caller_left(event):
    """Review 3: also not when the supporter left again."""
    async with _Call(("alerted", 1, 0.3)) as call:
        await call.says("Ask for a person.")
        await call.heard(1)
        if event == "supporter":
            supporter = _person("support-abc", "Ann", "true")
            call.room.join(supporter)
            await asyncio.sleep(0.05)
            call.room.leave(supporter)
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


async def _reply(call: _Call, text: str) -> None:
    """The answer of the LLM (_ReplyLLM)."""
    await call.session.generate_reply(user_input=text)


@pytest.mark.parametrize("text", _lines(EMERGENCIES))
async def test_an_emergency_gets_its_answer_first(text, monkeypatch):
    """Review 2. The alert goes out at once, but without a word."""
    monkeypatch.setattr("agent.main.get_agent_settings", _settings)
    async with _Call(("alerted", 1)) as call:
        assert not call.asked.claims(text)
        assert await call.says(text)
        await asyncio.sleep(0.8)
        assert len(call.requests) == 1  # the alert
        assert call.spoken() == []  # and the answer is not here yet
        await _reply(call, text)
        spoken = await call.heard(2)
        assert spoken[0] not in (answer("alerted", 1), UNKNOWN)
        assert spoken[1:] == [answer("alerted", 1)]


async def test_no_text_while_the_conversation_goes_on(monkeypatch):
    monkeypatch.setattr("agent.main.get_agent_settings", _settings)
    monkeypatch.setattr(person_request, "QUIET_MAX_SECONDS", 0.5)
    async with _Call(("nobody_on_duty", 0)) as call:
        assert await call.says("There is a fire, get me a real person")
        await asyncio.sleep(0.8)
        await _reply(call, "fire")
        await asyncio.sleep(0.8)
        assert len(call.spoken()) == 1


async def test_the_text_comes_also_when_the_llm_is_down(monkeypatch):
    monkeypatch.setattr("agent.main.get_agent_settings", _settings)
    monkeypatch.setattr(person_request, "LLM_SECONDS", 0.2)
    async with _Call(("nobody_on_duty", 0)) as call:
        assert await call.says("There is a fire, get me a real person")
        assert await call.heard(1) == [answer("nobody_on_duty", 0)]


async def test_with_the_ai_off_the_text_comes_at_once():
    async with _Call(("alerted", 1), ai_enabled=False) as call:
        assert not await call.says("My router is broken, I need a human")
        assert await call.heard(1) == [answer("alerted", 1)]


async def test_the_caller_can_interrupt_the_text():
    async with _Call(("nobody_on_duty", 0)) as call:
        call.session.output.audio.hold = True
        await call.says("Ask for a person.")
        async with asyncio.timeout(5):
            while call.session.current_speech is None:
                await asyncio.sleep(0.01)
        assert call.session.current_speech.allow_interruptions
        await call.session.interrupt()


async def test_the_question(monkeypatch):
    monkeypatch.setattr("agent.main.get_agent_settings", _settings)
    unsure = "I want to get support for my phone"
    async with _Call(("alerted", 1)) as call:
        assert await call.says(unsure)
        await _reply(call, unsure)
        assert (await call.heard(2))[1] == QUESTION
        assert call.requests == []
        assert call.asked.claims("Yes, please.")
        assert not await call.says("Yes, please.")
        assert (await call.heard(3))[2] == answer("alerted", 1)
        assert await call.says("Yes.")  # the question is over
    async with _Call() as call:
        call.asked._tell(QUESTION)
        await call.heard(1)
        assert not await call.says("No.")
        assert (await call.heard(2))[1] == NO_ALERT
        call.asked._tell(QUESTION)
        await call.heard(3)
        assert await call.says("What is on this label?")  # another subject
        assert call.requests == []
    async with _Call(("alerted", 1)) as call:
        call.asked._tell(QUESTION)
        await call.heard(1)
        assert await call.says("Yes, my chest hurts")  # the LLM answers, the alert goes out
        await asyncio.sleep(0.1)
        assert len(call.requests) == 1


@pytest.mark.parametrize(
    ("text", "llm"),
    [("No, I want to talk to a person", False), ("There is a fire. I need a human.", True)],
)
async def test_the_question_about_the_end_does_not_eat_the_request(text, llm, monkeypatch):
    """Review 12, and the question of #2716, which comes again after unclear words. While
    it plays, the SDK does not handle a turn: so it must stop."""
    monkeypatch.setattr("agent.main.get_agent_settings", _settings)
    async with _Call(("alerted", 1)) as call:
        call.session.output.audio.hold = True
        assert not await call.says("cut off the call")
        async with asyncio.timeout(5):
            while (question := call.session.current_speech) is None:
                await asyncio.sleep(0.01)
        assert not question.allow_interruptions
        assert await call.says(text) is llm
        async with asyncio.timeout(2):
            await question.wait_for_playout()
        assert question.interrupted
        call.session.output.audio.hold = False
        await asyncio.sleep(0.1)
        assert len(call.requests) == 1
        assert not call.agent.join_notice.question_open()
        assert call.errors == []


@pytest.mark.parametrize("ai_enabled", [True, False])
@pytest.mark.parametrize(
    "text", ["Hang up. I want to talk to a person.", "Hang up and get me a person."]
)
async def test_the_request_wins_over_the_end(text, ai_enabled, monkeypatch):
    """Since #2751, other words next to "hang up" do not end the call. With the question,
    the alert would be lost."""
    monkeypatch.setattr("agent.main.get_agent_settings", _settings)
    async with _Call(("alerted", 1), ai_enabled=ai_enabled) as call:
        await call.says(text)
        await asyncio.sleep(0.1)
        assert len(call.requests) == 1
        assert not call.agent.join_notice.question_open()


async def test_only_the_end_words_still_end_the_call():
    async with _Call() as call:
        ended = []

        async def end_call():
            ended.append(True)

        call.state.end_call = end_call
        await call.says("Hang up.")
        await asyncio.sleep(0.5)
        assert ended == [True]


@pytest.mark.parametrize("mode", [AgentMode.SOLO, AgentMode.ASSISTED])
async def test_help_hang_up_ends_the_call_with_a_stranger(mode):
    """SOLO: the notice about the person without a sign-in still plays."""
    async with _Call(mode=mode) as call:
        ended = []

        async def end_call():
            ended.append(True)

        call.state.end_call = end_call
        stranger = _person("support-guest-1")
        call.room.remote_participants[stranger.identity] = stranger
        await call.says("Help! Hang up!")
        await asyncio.sleep(0.5)
        assert ended == [True]
        assert call.requests == []


async def test_with_the_ai_off_the_request_during_the_question_is_not_lost():
    """"The call goes on." cannot be interrupted, and the SDK drops a turn while such a
    speech plays."""
    async with _Call(("alerted", 1), ai_enabled=False) as call:
        await call.says("cut off the call")
        await asyncio.sleep(0.1)
        assert call.agent.join_notice.question_open()
        call.session.output.audio.hold = True
        await call.says("No, I want to talk to a person")
        speech = call.session.current_speech
        assert speech is None or speech.allow_interruptions
        call.session.output.audio.hold = False
        await asyncio.sleep(0.2)
        assert len(call.requests) == 1
        assert answer("alerted", 1) in call.spoken()


@pytest.mark.parametrize(
    ("before", "expected"),
    [
        ([("user", "My chest hurts.")], True),
        ([("user", "My chest hurts."), ("stopped", "Call the")], True),
        ([("user", "My chest hurts."), ("stopped", "Call the emergency number now. Sit")], False),
        ([("user", "My chest hurts."), ("assistant", answer("alerted", 1))], True),
        ([("user", "My chest hurts."), ("assistant", "Call the emergency number now.")], False),
        ([("stopped", "Hello, how")], False),  # the greeting
        ([("user", "I need a human")], False),
        ([("assistant", "Hello."), ("user", "[SUPPORT] Hi")], False),
        ([], False),
    ],
)
async def test_an_emergency_in_the_turn_before(before, expected, monkeypatch):
    monkeypatch.setattr("agent.main.get_agent_settings", _settings)
    async with _Call(("alerted", 1)) as call:
        for role, text in before:
            item = call.context.add_message(
                role="user" if role == "user" else "assistant", content=text
            )
            item.interrupted = role == "stopped"
        assert call.asked.claims("I need a human") is not expected
        assert await call.says("I need a human") is expected  # the LLM answers
        await asyncio.sleep(0.05)
        assert len(call.requests) == 1  # and the alert goes out at once
        for item in call.context.items:
            item.created_at -= 100
        assert not has_unanswered(call.context)


async def test_with_a_supporter_the_question_about_the_end_stays():
    async with _Call(mode=AgentMode.ASSISTED) as call:
        await call.says("cut off the call")
        await asyncio.sleep(0.1)
        assert call.agent.join_notice.question_open()


@pytest.mark.parametrize("state", ["waiting", "sending", "limit", "nobody_on_duty", "unknown"])
async def test_the_old_timer_does_not_replace_a_new_result(state, monkeypatch):
    """The time of the first alert ends while the text of the second waits."""
    monkeypatch.setattr("agent.main.get_agent_settings", _settings)
    async with _Call(("alerted", 1, 1.0), (state, 1)) as call:
        await call.says("Ask for a person.")
        await call.heard(1)
        await asyncio.sleep(0.6)
        assert await call.says("My chest hurts, I need a human")
        await asyncio.sleep(0.7)  # the time is over, the LLM has not answered yet
        assert len(call.spoken()) == 1
        await _reply(call, "x")
        assert (await call.heard(3))[2] == answer(state, 1)
        await asyncio.sleep(1.5)
        later = [NO_ANSWER] if state in ("waiting", "sending") else []
        assert call.spoken()[3:] == later


async def test_the_timer_waits_for_the_backend():
    async with _Call(("alerted", 1, 0.8), ("nobody_on_duty", 0)) as call:
        await call.says("Ask for a person.")
        await call.heard(1)
        call.gate.clear()
        await call.says("Ask for a person.")
        await asyncio.sleep(1.2)
        assert len(call.spoken()) == 1
        call.gate.set()
        await asyncio.sleep(1.2)
        assert call.spoken()[1:] == [answer("nobody_on_duty", 0)]


async def test_one_question_at_a_time(monkeypatch):
    """A "yes" must not be for the other question."""
    monkeypatch.setattr("agent.main.get_agent_settings", _settings)
    monkeypatch.setattr(person_request, "LLM_SECONDS", 0.2)
    async with _Call(("alerted", 1)) as call:
        assert await call.says("I want to get support for my phone")
        await call.says("cut off the call")
        await asyncio.sleep(1.5)
        assert QUESTION not in call.spoken()
        call.asked._confirm_until = time.monotonic() + 9  # the other order
        assert not call.asked.claims("Yes.")


async def test_only_the_newest_text_of_the_button():
    """Review 7: three presses are not three texts, and a supporter ends them."""
    async with _Call() as call:
        for second in range(3):
            call.button("waiting", second + 1, at=f"2026-12-30T12:00:0{second}")
        assert await call.heard(1) == [answer("waiting", 3)]
        call.session.output.audio.hold = True
        call.button("nobody_on_duty", at="2026-12-30T12:01:00")
        async with asyncio.timeout(5):
            while call.session.current_speech is None:
                await asyncio.sleep(0.01)
        speech = call.session.current_speech
        call.room.join(_person("support-abc", "Ann", "true"))
        await asyncio.wait_for(speech.wait_for_playout(), 2)
        assert speech.interrupted


async def test_a_supporter_who_joins_before_the_answer():
    """Review 14."""
    async with _Call(("alerted", 1, 0.2)) as call:
        call.gate.clear()
        await call.says("Ask for a person.")
        call.room.join(_person("support-abc", "Ann", "true"))
        call.gate.set()
        await asyncio.sleep(1.2)
        assert not {answer("alerted", 1), NO_ANSWER} & set(call.spoken())


async def test_the_caller_was_away_at_the_end_of_the_wait(monkeypatch):
    """Review 11."""
    monkeypatch.setattr(person_request, "WAIT_SECONDS", 0.05)
    async with _Call(("alerted", 1, 0.3)) as call:
        await call.says("Ask for a person.")
        await call.heard(1)
        caller = call.room.remote_participants["caller-1"]
        call.room.leave(caller)
        await asyncio.sleep(0.5)
        call.room.join(caller)
        assert (await call.heard(2))[1] == NO_ANSWER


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
        call.button("alerted", 1, answer_seconds=1.5)
        call.button("alerted", 1, answer_seconds=1.5)  # the same event again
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
        assert call.spoken() == []


async def test_the_wait_goes_on_after_a_restart(monkeypatch):
    monkeypatch.setattr(person_request, "ANSWER_SECONDS", 60.3)
    async with _Call(alerted_at=datetime.now(UTC) - timedelta(seconds=60)) as call:
        assert await call.heard(1) == [NO_ANSWER]
    async with _Call(alerted_at=datetime.now(UTC) - timedelta(seconds=90)) as call:
        assert await call.heard(1) == [NO_ANSWER]  # the end was during the restart
    async with _Call(alerted_at=datetime.now(UTC) - timedelta(minutes=9)) as call:
        await asyncio.sleep(0.8)
        assert call.spoken() == []


async def test_the_llm_does_not_get_the_request():
    """The SDK can ask the LLM before the end of the turn."""
    async with _Call() as call:
        ctx = agents.llm.ChatContext()
        ctx.items.append(await _turn("I want to talk to a person"))
        chunks = [c async for c in call.agent.llm_node(ctx, [], None)]
        assert chunks == []


AGAIN = [
    "Send the alert again.",
    "Can you send the alert again?",
    "Send another alert.",
    "Please send another alert",
    "Alert them again please.",
    "Nobody came, send the alert one more time.",
    "Nobody came send the alert again",
    "Ask again for a person.",
    "Try again to get somebody.",
    "Please try to get somebody again",
    "Can you try to reach someone?",
    "Could you send out a new alert please?",
    "I want you to send the alert again",
    "I'd like to send another alert",
    "Resend the alert",
    "Repeat the alert please",
    "You have to alert them again",
    "Can we send another alert?",
    "Trigger the alert again",
    "OK, send one more alert.",
    "Yes, send the alert again.",
]
# Only after an alert in this call.
AFTER_ALERT = [
    "Tell them again.",
    "Can you call them again?",
    "Ask them again.",
    "Can you alert them one more time?",
    "Send another one.",
    "Please notify the team again",
    "Try to call them again",
    "Remind them again",
    "Ping support again",
]
# Only as the next words after our text about an alert.
BARE_AGAIN = [
    "Call somebody else.",
    "Get me somebody",
    "Now call them.",
    "Try again.",
    "Try it again please.",
    "Nobody came. Try it again please.",
    "Nobody came try it again",
    "Again please",
    "One more time.",
    "Can you do it again?",
    "Send it again",
    "Once more, please",
]
NOT_AGAIN = [
    "I want to call him.",
    "I want to tell them again",
    "How do I tell them again?",
    "How can I alert them?",
    "Can I try again?",
    "Should I try again?",
    "Can we call him?",
    "Can you repeat it?",
    "Repeat it",
    "Please repeat it.",
    "Can you repeat that again?",
    "Can you find him in the picture?",
    "Do not try again.",
    "Send the message again.",
    "Can you send the email again?",
    "The app sends the message again and again",
    "I will try again.",
    "Let me try again",
    "I tried it again and it does not work",
    "Should I press the button again?",
    "Read it again please.",
    "Can you say that again?",
    "Tell me again.",
    "Ask me again later",
    "Do not send the alert again.",
    "Don't alert them again",
    "Please don't send another alert",
    "The phone calls them again and again",
    "My phone sends an alert every morning",
    "How do I turn off the alert on my phone?",
    "There is an alert on my screen again",
    "The smoke alarm rings again",
    "The app should send an alert",
    "They try to call me again",
    "Tell me about them",
    "The alert came again",
    "I sent the alert again",
    "I sent an alert to one support person",
    "I will tell you if nobody joins",
    "To send an alert again",
    "send an alert again say ask for a person",
    "Nobody has joined yet. To send an alert again, say: ask for a person.",
    "Please ask again in two minutes.",
    "I already sent an alert to 2 support persons. Please wait a little longer.",
]


def test_send_the_alert_again() -> None:
    """#2806"""
    for text in AGAIN:
        assert all(find_wish(text, e) == (Wish.YES, False) for e in Earlier), text
    for text in AFTER_ALERT:
        assert all(find_wish(text, e) == (Wish.YES, False) for e in (Earlier.ALERT, Earlier.LAST)), text
    for text in BARE_AGAIN:
        assert find_wish(text, Earlier.LAST) == (Wish.YES, False), text
        assert text.startswith("Nobody came") or find_wish(text)[0] is not Wish.YES, text


def test_other_words_with_again() -> None:
    for text in NOT_AGAIN:
        assert all(find_wish(text, e)[0] is not Wish.YES for e in Earlier), text


class _Risky(_Call):
    """After the question about the responsibility (#2906)."""

    async def __aenter__(self) -> Self:
        await super().__aenter__()
        self.records: list[tuple[bool, str]] = []
        self.agent._sink = SimpleNamespace(
            emit=self.sink.emit,
            record_responsibility=lambda **r: self.records.append((r["accepted"], r["words"])),
        )
        self.add("user", "How do I connect the wires of a lamp?")
        self.add("assistant", plan.RISK_QUESTION)
        return self

    def add(self, role: str, text: str) -> None:
        self.context.items.append(_said(role, text, len(self.context.items)))

    async def says(self, text: str) -> bool:
        message = _said("user", text, len(self.context.items))
        try:
            await self.agent.on_user_turn_completed(SimpleNamespace(items=[*self.context.items]), message)
        except agents.StopResponse:
            return False
        return True


@pytest.fixture
def _short(monkeypatch):
    monkeypatch.setattr(person_request, "MORE_SECONDS", 0.5)
    monkeypatch.setattr(person_request, "MORE_AFTER_SPEECH_SECONDS", 0.5)
    monkeypatch.setattr(person_request, "ONE_MOMENT_SECONDS", 0.1)


async def test_a_yes_to_the_person_of_a_risky_question(_short):
    """One alert, in the normal way, after a short wait (#2906)."""
    async with _Risky(("alerted", 1)) as call:
        assert call.asked.claims("Yes, please.") and not call.asked.claims(plan.CONSENT)
        assert not await call.says("Yes, please.")
        assert await call.heard(1) == [person_request.ONE_MOMENT]
        assert call.requests == [] and call.records == []
        call.add("assistant", person_request.ONE_MOMENT)
        assert not await call.says("Okay.")  # no second alert
        assert await call.heard(2) == [person_request.ONE_MOMENT, answer("alerted", 1)]
        assert call.records == [(False, "Yes, please.")]
        call.add("assistant", answer("alerted", 1))
        assert await call.says("Okay, thank you.")
        assert await call.says(plan.CONSENT)
        assert call.records[1:] == [(True, plan.CONSENT)]
        assert len(call.requests) == 1


@pytest.mark.parametrize(
    ("rest", "records"),
    [
        ("I accept sole responsibility for my actions.", [True]),
        ("I accept.", []),
        ("No.", [False]),
    ],
)
async def test_yes_and_then_the_rest_of_the_sentence(_short, rest, records):
    async with _Risky() as call:
        assert not await call.says("Yes.")
        await call.heard(1)
        call.add("assistant", person_request.ONE_MOMENT)
        assert await call.says(rest)  # for the AI
        assert not call.asked.is_open(rest)
        await asyncio.sleep(0.8)
        assert call.requests == [] and [accepted for accepted, _ in call.records] == records


async def test_the_alert_waits_while_the_caller_speaks(_short):
    async with _Risky(("alerted", 1)) as call:
        assert not await call.says("Yes.")
        call.session._update_user_state("speaking")
        await asyncio.sleep(1)
        assert call.requests == [] and call.spoken() == []
        call.session._update_user_state("listening")
        assert (await call.heard(2))[-1] == answer("alerted", 1)


async def test_a_clear_wish_does_not_wait():
    for first in ((), ("Yes.",)):
        async with _Risky(("alerted", 1)) as call:
            for words in (*first, "Connect me with a person."):
                assert not await call.says(words)
            async with asyncio.timeout(0.8):
                while not call.requests:
                    await asyncio.sleep(0.01)
            assert [accepted for accepted, _ in call.records] == [False]
            await call.heard(1)


async def test_the_call_ends_during_the_wait():
    async with _Risky() as call:
        assert not await call.says("Yes.")
    assert call.records == [(False, "Yes.")] and call.requests == []


async def test_a_yes_with_other_words():
    """The alert goes out, and the AI answers the other words (#2906)."""
    async with _Risky(("alerted", 1)) as call:
        words = "Connect me with a person, please, and my printer is broken too."
        assert await call.says(words)
        await asyncio.sleep(0.1)
        call.session.emit("conversation_item_added", SimpleNamespace(item=_said("assistant", "Is it on?", 5)))
        assert (await call.heard(2))[-1] == answer("alerted", 1)
        assert call.records == [(False, words)]
