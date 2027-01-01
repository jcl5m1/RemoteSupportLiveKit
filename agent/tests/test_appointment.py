"""Nobody is available: a time, a contact, and a request to the support team (#2909)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from agent import appointment, outage, person_request, plan
from agent.appointment import (
    CANCELLED,
    CONTACT,
    CONTACT_AGAIN,
    DAY,
    FAILED,
    HELP,
    NO_CONTACT,
    NOT_CONFIRMED,
    OFFER,
    OFFER_AGAIN,
    SENT,
    TIME,
    TIME_OF_DAY,
    TOO_MANY,
    Appointment,
    read_contact,
    read_time,
)
from agent.person_request import NO_ANSWER, answer

from .test_person_request import _Call, _person
from .test_plan import _turns


@pytest.mark.parametrize(
    ("words", "value"),
    [
        ("415-555-2671.", "4155552671"),
        ("My number is (415) 555 2671, thanks.", "4155552671"),
        ("It's four one five, double five five, twenty six seventy one.", "4155552671"),
        ("Plus one 415 555 2671", "+14155552671"),
        ("Oh, 415 555 2671.", "4155552671"),
        ("I have one. It's 415 555 2671.", "4155552671"),
        ("415 no sorry 416 555 2671", "4165552671"),
        ("eight hundred five five five one two double oh", "8005551200"),
        ("415 555 2671 extension 12", "4155552671 ext. 12"),
        ("John.Smith@gmail.com.", "john.smith@gmail.com"),
        ("My email address is john dot smith at gmail dot com", "john.smith@gmail.com"),
        ("j o h n underscore smith at yahoo dot co dot uk, thanks", "john_smith@yahoo.co.uk"),
        ("You can reach me at john at gmail dot com", "john@gmail.com"),
        ("john dot smith@gmail.com", "john.smith@gmail.com"),
        ("415 555", None),
        ("At three in the afternoon.", None),
        ("My printer does not print.", None),
    ],
)
def test_read_contact(words, value) -> None:
    found = read_contact(words)
    assert (found and found.value) == value


def test_the_contact_is_read_back() -> None:
    assert read_contact("4155552671").spoken == "4 1 5, 5 5 5, 2 6 7 1"
    assert read_contact("1 415 555 2671").spoken == "1, 4 1 5, 5 5 5, 2 6 7 1"
    assert read_contact("jo_b2@gmail.com").spoken == "J, O, underscore, B, 2, at, gmail dot com"


@pytest.mark.parametrize(
    ("words", "day", "time"),
    [
        ("Tomorrow.", True, False), ("At three.", False, True), ("Tomorrow at 3 p.m.", True, True),
        ("Next Tuesday in the afternoon.", True, True), ("As soon as possible.", True, True),
        ("The 5th of January at 14:30.", True, True), ("Can someone call me tomorrow at ten?", True, True),
        ("What about Monday at noon?", True, True), ("Hmm.", False, False), ("After work.", False, False),
    ],
)  # fmt: skip
def test_read_time(words, day, time) -> None:
    assert read_time(words) == (day, time)


@pytest.mark.parametrize(
    "words",
    ["How do I set the time?", "My printer stopped working this morning.", "What is the weather tomorrow?",
     "I need help with my lamp wires."],
)  # fmt: skip
def test_other_words_are_no_time(words) -> None:
    assert read_time(words) is None


class _Flow(Appointment):
    """``errors``: what the backend does before it stores the request."""

    def __init__(self, *errors, topic: str = "How do I change a lamp?") -> None:
        self.errors, self.sent, self.said = list(errors), [], []
        super().__init__(
            session=SimpleNamespace(agent_state="listening", user_state="listening"),
            post=self._backend, tell=lambda text, **_: self.said.append(text), topic=lambda: topic,
            emergency=outage.is_emergency,
        )  # fmt: skip
        self.open()

    async def _backend(self, body: dict) -> None:
        self.sent.append(body)
        if self.errors:
            error = self.errors.pop(0)
            if isinstance(error, int):
                request = httpx.Request("POST", "http://backend")
                raise httpx.HTTPStatusError("x", request=request, response=httpx.Response(error))
            raise error

    def hears(self, *turns: str) -> str:
        """The last text of the agent after these turns."""
        for text in turns:
            takes = self.takes(text)
            assert self.on_turn(text) is takes, text
            assert takes, text
        return self.said[-1]

    async def result(self) -> str:
        async with asyncio.timeout(3):
            while self.busy:
                await asyncio.sleep(0.01)
        return self.said[-1]


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(appointment, "RETRY_SECONDS", 0.01)
    monkeypatch.setattr(appointment, "REST_SECONDS", 0.1)
    monkeypatch.setattr(appointment, "SHORT_SECONDS", 0.1)


READ = "I have this phone number: 4 1 5, 5 5 5, 2 6 7 1. Is that correct?"


async def test_the_request(caplog) -> None:
    caplog.set_level("DEBUG")
    flow = _Flow()
    assert flow.hears("Yes, please.") == TIME
    assert flow.hears("Tomorrow.") == TIME_OF_DAY
    assert flow.hears("At three in the afternoon.") == CONTACT
    assert flow.hears("It's 415 555 2671.") == READ
    flow.hears("Yes, that's correct.")
    assert await flow.result() == SENT
    [body] = flow.sent
    assert body.pop("client_event_id") and body.pop("occurred_at").endswith("+00:00")
    assert body == {
        "preferred_time": "Tomorrow. At three in the afternoon.", "contact": "4155552671",
        "question": "How do I change a lamp?",
    }  # fmt: skip
    assert "415" not in caplog.text and "2671" not in caplog.text


async def test_the_time() -> None:
    assert _Flow().hears("Yes.", "Monday at ten.") == CONTACT
    assert _Flow().hears("Yes, tomorrow at ten.") == CONTACT
    assert _Flow().hears("Yes.", "At ten.") == DAY
    assert _Flow().hears("Yes.", "Hmm.") == TIME
    flow = _Flow()
    assert flow.hears("Sure.", "Tomorrow.", "I don't know.") == CONTACT  # only one question
    assert flow._time == ["Tomorrow.", "I don't know."]


async def test_a_number_in_parts() -> None:
    flow = _Flow()
    assert flow.hears("Yes.", "Monday at ten.", "It's 415") == CONTACT
    assert flow.hears("555 2671.") == READ
    flow = _Flow()
    flow.hears("Yes.", "Monday at ten.", "415 555")
    await asyncio.sleep(0.3)
    assert flow.said[-1] == "I have 4 1 5, 5 5 5 so far. Please say the rest."
    assert flow.hears("2671") == READ
    flow = _Flow()
    flow.hears("Yes.", "Monday at ten.", "555 2671")
    await asyncio.sleep(0.3)
    assert flow.said[-1] == "I have this phone number: 5 5 5, 2 6 7 1. Is that correct?"


async def test_two_corrections_at_most() -> None:
    flow = _Flow()
    assert flow.hears("Yes.", "Monday at ten.", "415 555 2671", "No.") == CONTACT_AGAIN
    assert "2 6 7 2" in flow.hears("415 555 2672")
    assert "2 6 7 3" in flow.hears("No, 415 555 2673.")
    flow.hears("No, that is wrong.")
    assert await flow.result() == SENT
    assert flow.sent[0]["contact"] == "4155552673" + NOT_CONFIRMED


async def test_no_question_before_the_wish() -> None:
    flow = _Flow(topic="")
    assert flow.hears("Yes.", "Monday at ten.", "a@gmail.com", "Correct.") == HELP
    flow.hears("My gas stove is broken. What do I do?")
    assert await flow.result() == SENT
    assert flow.sent[0]["question"] == "My gas stove is broken. What do I do?"


TO_STEP = [(), ("Yes.",), ("Yes.", "Monday at ten."), ("Yes.", "Monday at ten.", "415 555 2671")]


@pytest.mark.parametrize("before", TO_STEP)
async def test_the_caller_can_leave_at_each_step(before) -> None:
    for words in (
        "How do I switch off my printer now?", "My wife does not breathe.", "There is a fire in my kitchen!",
        plan.CONSENT,
    ):  # fmt: skip
        flow = _Flow()
        if before:
            flow.hears(*before)
        said = list(flow.said)
        assert not flow.takes(words) and not flow.on_turn(words), words
        assert not flow.busy and flow.said == said and flow.sent == []
    flow = _Flow()
    if before:
        flow.hears(*before)
    assert flow.hears("Never mind.") == CANCELLED and not flow.busy


async def test_other_answers() -> None:
    assert _Flow().hears("No, thank you.") == CANCELLED
    assert _Flow().hears("Pardon?") == OFFER_AGAIN
    assert _Flow().hears("Yes.", "Monday at ten.", "Can you repeat that?") == CONTACT
    assert _Flow().hears("Yes.", "Monday at ten.", "I don't have a phone.") == NO_CONTACT
    assert _Flow().hears("Yes.", "Monday at ten.", "This number.") == appointment.NO_NUMBER_HERE
    assert _Flow().hears("Yes.", "Monday at ten.", "Wait, let me look.") == appointment.TAKE_TIME


async def test_silence(monkeypatch) -> None:
    monkeypatch.setattr(appointment, "AGAIN_SECONDS", 0.1)
    flow = _Flow()
    assert await flow.result() == CANCELLED
    assert flow.said == [OFFER_AGAIN, CANCELLED]  # one time, no loop
    flow = _Flow()
    flow.hears("Yes.", "Monday at ten.", "415 555 2671")
    assert await flow.result() == SENT
    assert flow.said[-3:] == [READ, READ, SENT]
    assert flow.sent[0]["contact"] == "4155552671" + NOT_CONFIRMED


async def test_the_backend_does_not_answer() -> None:
    answers = ("Yes.", "Monday at ten.", "415 555 2671", "Yes.")
    for errors, text, tries in (
        ([httpx.ReadTimeout("x"), 503], SENT, 3), ([500] * 9, FAILED, 3), ([404], FAILED, 1), ([429], TOO_MANY, 1),
    ):  # fmt: skip
        flow = _Flow(*errors)
        flow.hears(*answers)
        assert await flow.result() == text
        assert len(flow.sent) == tries and len({b["client_event_id"] for b in flow.sent}) == 1


async def test_the_caller_leaves_after_the_contact() -> None:
    flow = _Flow()
    flow.hears("Yes.", "Monday at ten.", "415 555 2671")
    await flow.aclose()
    assert flow.sent[0]["contact"] == "4155552671" + NOT_CONFIRMED
    flow = _Flow()
    flow.hears("Yes.", "Monday at ten.")
    await flow.aclose()
    assert flow.sent == []


def test_what_the_caller_needs_help_with() -> None:
    lamp = "How do I change a lamp?"
    before = [("user", lamp), ("assistant", plan.RISK_QUESTION)]
    for after in ([], [("user", "Yes.")], [("user", "I want to talk to a person.")], [("user", "Okay, thank you.")]):
        assert plan.last_question(_turns(*before, *after)) == lamp
    assert plan.last_question(_turns(("user", "Hello."), ("user", "I want to talk to a person."))) == ""


class _Nobody(_Call):
    """The setting is on."""

    async def __aenter__(self):
        await super().__aenter__()
        self.bodies: list[dict] = []

        async def post(body: dict) -> None:
            self.bodies.append(body)

        self.asked.appointment = Appointment(
            session=self.session, post=post, tell=self.asked.tell, topic=lambda: "My lamp."
        )
        self.asked._after_emergency = lambda: outage.after_emergency(self.context.items)
        return self


@pytest.mark.parametrize("state", ["nobody_on_duty", "not_reached"])
async def test_the_offer_in_a_call(state) -> None:
    async with _Nobody((state, 0)) as call:
        assert not await call.says("I want to talk to a person.")
        assert await call.heard(1) == [OFFER]
        for count, words in enumerate(("Yes.", "Tomorrow at ten.", "415 555 2671", "Yes."), 2):
            assert call.asked.claims(words)  # no early answer of the LLM
            assert not await call.says(words)
            await call.heard(count)
        assert call.spoken() == [OFFER, TIME, CONTACT, READ, SENT]
        assert call.remembered == call.spoken() and len(call.bodies) == len(call.requests) == 1
        assert await call.says("My printer does not print.")


async def test_nobody_joined_in_time() -> None:
    async with _Nobody(("alerted", 1, 0.1)) as call:
        await call.says("I want to talk to a person.")
        assert await call.heard(2) == [answer("alerted", 1), OFFER]


async def test_a_supporter_joins_during_the_dialog() -> None:
    async with _Nobody(("nobody_on_duty", 0)) as call:
        await call.says("I want to talk to a person.")
        await call.heard(1)
        supporter = _person("support-1")
        call.room.remote_participants[supporter.identity] = supporter
        call.room.emit("participant_connected", supporter)
        assert not call.asked.appointment.busy and not call.asked.claims("Yes.")


async def test_no_offer_after_an_emergency() -> None:
    async with _Nobody(("nobody_on_duty", 0), ("alerted", 1, 0.1)) as call:
        call.context.add_message(role="user", content="My wife does not breathe.")
        call.context.add_message(role="assistant", content=plan.DECLINED_TEXT)
        await call.says("I want to talk to a person.")
        assert await call.heard(1) == [answer("nobody_on_duty", 0)]
        await call.says("I want to talk to a person.")
        assert (await call.heard(3))[-1] == NO_ANSWER


def test_the_texts_are_no_answers_of_the_llm() -> None:
    for text in (OFFER, SENT, READ, "I have 4 1 5 so far. Please say the rest."):
        assert person_request.is_own_text(text)
    asked = [("user", "How do I connect wires?"), ("assistant", plan.RISK_QUESTION), ("assistant", OFFER)]
    assert plan.risk(_turns(*asked, ("user", "Yes."))).says == ""  # no second record, no second alert
    assert plan.risk(_turns(*asked, ("user", plan.CONSENT))).says == "yes"
