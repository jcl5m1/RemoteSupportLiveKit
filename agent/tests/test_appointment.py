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
    NOT_SENT,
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
from agent.claims import Claims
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
        ("It's oh seven nine double one, one two three, four five six.", "07911123456"),
        ("oh seven nine one one one two three four five six", "07911123456"),
        ("nought seven nine one one one two three four five six", "07911123456"),
        ("Oh, four one five five five five two six seven one", "4155552671"),
        ("415 555 2671, sorry, the last digit is 2", "4155552672"),
        ("mary at gmail com", "mary@gmail.com"),
        ("maryj at hotmail dot com, and my phone is 415 555 2671", "maryj@hotmail.com / 4155552671"),
        ("anderson and sons at gmail dot com", "andersonandsons@gmail.com"),
        ("mary at gmail dot com, not at yahoo dot com", "mary@gmail.com"),
        ("not 415 555 2671, 415 555 2672", "4155552672"),
        ("not 415 555 2671", None),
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
            yes=plan.says_yes, emergency=outage.is_emergency,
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
async def test_other_words_at_each_step(before) -> None:
    """Gemma answers, and the question comes again, two times at most."""
    flow = _Flow()
    if before:
        flow.hears(*before)
    step, prompt = flow._step, flow._prompt
    for words in ("How do I switch off my printer now?", plan.CONSENT):
        said = len(flow.said)
        assert not flow.takes(words) and not flow.on_turn(words), words
        assert flow.said[said:] == [prompt] and flow._step is step
    assert not flow.on_turn("How do I bake a cake?")
    assert flow.said[-1] == NOT_SENT and not flow.busy and flow.sent == []
    for words in ("My wife does not breathe.", "There is a fire in my kitchen!"):
        flow = _Flow()
        if before:
            flow.hears(*before)
        said = list(flow.said)
        assert not flow.takes(words) and not flow.on_turn(words), words
        assert not flow.busy and flow.said[: len(said)] == said and flow.sent == []
    flow = _Flow()
    if before:
        flow.hears(*before)
    assert flow.hears("Never mind.") == CANCELLED and not flow.busy


@pytest.mark.parametrize(
    "words",
    [
        "Yes, go ahead.", "Sure, why not.", "I guess so.", "Yes, schedule someone please.", "Uh-huh.",
        "Yes, that would be great.", "I want to talk to a person.",
    ],
)  # fmt: skip
async def test_a_natural_yes(words) -> None:
    assert _Flow().hears(words) == TIME
    assert _Flow().hears("Yes.", words) == TIME  # no answer to this question


@pytest.mark.parametrize("words", ["Yes, that's my number.", "Yep, you got it.", "That's correct, thank you so much.", "Okay.", "Yes, dear, that's right.", "Ah, yes."])
async def test_a_natural_yes_to_the_contact(words) -> None:
    flow = _Flow()
    flow.hears("Yes.", "Monday at ten.", "415 555 2671", words)
    assert await flow.result() == SENT and flow.sent[0]["contact"] == "4155552671"


async def test_questions_about_the_request() -> None:
    for before in TO_STEP:
        flow = _Flow()
        if before:
            flow.hears(*before)
        for words, text in (("Why do you need that?", appointment.WHY), ("How long does it take?", appointment.HOW_LONG)):
            prompt = flow._prompt
            assert flow.hears(words) == f"{text} {prompt}" and flow._prompt == prompt
            assert person_request.is_own_text(flow.said[-1])


@pytest.mark.parametrize(
    ("words", "value"),
    [
        ("No, 555 2672.", "4155552672"), ("No, it ends with 72.", "4155552672"),
        ("No, sorry, the last digit is 2.", "4155552672"), ("No, 415 555 2672.", "4155552672"),
        ("No, seven two at the end, not seven one.", "4155552672"), ("No, not seven one, seven two.", "4155552672"),
        ("No, seven two instead of seven one.", "4155552672"), ("No, not 2671, 2672.", "4155552672"),
        ("No, that's not right, it ends with 2672.", "4155552672"), ("No, 415 555 2672, not 2671.", "4155552672"),
        ("No, that's not my number, it's 415 555 2672.", "4155552672"), ("No, 555 2672, not 555 2671.", "4155552672"),
        ("No, not 7 1 7 2.", None), ("No, not 7, 1, 7, 2.", None), ("No, not 555 2671, 72.", None),
        ("No, the first digits are 416.", None), ("No, the area code is 416.", None),
    ],
)  # fmt: skip
async def test_a_part_of_the_number_is_corrected(words, value) -> None:
    flow = _Flow()
    text = flow.hears("Yes.", "Monday at ten.", "415 555 2671", words)
    assert (text == CONTACT_AGAIN) if value is None else (flow._contact.value == value and "4 1 5, 5 5 5" in text)


async def test_the_contact_in_two_parts() -> None:
    for first, rest, value in (
        ("It's john smith.", "At gmail dot com.", "johnsmith@gmail.com"), ("415 555 2", "671", "4155552671"),
        ("plus 44 7911 123", "456", "+447911123456"),
    ):  # fmt: skip
        flow = _Flow()
        flow.hears("Yes.", "Monday at ten.", first)
        await asyncio.sleep(0.3)
        flow.hears(rest)
        assert flow._contact.value == value


async def test_a_new_time_before_the_request_is_sent() -> None:
    flow = _Flow()
    flow.hears("Yes.", "Monday at ten.", "415 555 2671")
    assert flow.hears("No, better on Friday at four.") == f"{appointment.NEW_TIME} {READ}"
    flow.hears("Yes, but only in the morning.", "Actually, can we make it four?", "Yes.")
    assert await flow.result() == SENT
    assert flow.sent[0]["preferred_time"] == (
        "Monday at ten. No, better on Friday at four. Yes, but only in the morning. Actually, can we make it four?"
    )


@pytest.mark.parametrize("before", TO_STEP[2:])
@pytest.mark.parametrize(
    "words",
    [
        "Oh wait, now the printer makes a noise, is that normal?", "I'm at work now.", "Do you need that now?",
        "Yes, but I'm in a meeting right now.", "The water comes out again now.", "I told you this an hour ago.",
        "Yes, that's right, I have it with me always.", "It rang this morning, so yes, it works.",
        "Can I wash it again on Friday?", "How do I set the clock to four o'clock?",
    ],
)  # fmt: skip
async def test_other_words_do_not_change_the_time(before, words) -> None:
    flow = _Flow()
    flow.hears(*before)
    flow.on_turn(words)
    assert flow._time == ["Monday at ten."] and flow.active


async def test_the_help_topic_is_from_before_the_offer() -> None:
    topics = ["My printer is broken."]
    flow = _Flow()
    flow._topic = lambda: topics[-1]
    flow.open()
    topics.append("How much does it cost?")
    flow.hears("Yes.")
    assert flow._question == "My printer is broken."


async def test_the_caller_does_not_know_a_time() -> None:
    flow = _Flow()
    assert flow.hears("Yes.", "I don't know.") == appointment.ANY_TIME
    assert flow.hears("Yes.") == CONTACT and flow._time == ["Any time."]
    assert _Flow().hears("Yes.", "I don't know.", "No.") == TIME
    assert _Flow().hears("Yes.", "I'm not sure.", "Tomorrow at ten.") == CONTACT


async def test_an_answer_with_other_words_needs_the_plan() -> None:
    for before, words in (
        ((), "Yes, now, he is shaking on the floor."), (TO_STEP[1], "Now! My wife lies on the floor and is grey."),
        (TO_STEP[2], "He is so still."), (TO_STEP[3], "My father lies on the floor since ten this morning."),
    ):  # fmt: skip
        flow = _Flow()
        if before:
            flow.hears(*before)
        assert flow.is_unclear(words), words
    for before, words in (((), "Yes, please."), (TO_STEP[1], "Tomorrow at three."), (TO_STEP[2], "My number is 415 555 2671."), (TO_STEP[3], "Yes, that is right.")):
        flow = _Flow()
        if before:
            flow.hears(*before)
        assert not flow.is_unclear(words), words


def test_the_rule_for_gemma() -> None:
    asked = [("user", "I want to talk to a person."), ("assistant", OFFER), ("user", "Yes."), ("assistant", CONTACT)]
    opened = appointment.rule(_turns(*asked, ("user", "Is my data safe?")))
    assert "do not warn" in opened
    assert appointment.asks_contact(_turns(*asked), "It is 415 555 2671")
    assert appointment.asks_contact(_turns(*asked, ("assistant", SENT)), "No, it is 415 555 9999")
    assert not appointment.asks_contact(_turns(*asked), "He wants my card number")
    sent = [*asked, ("user", "415 555 2671"), ("assistant", SENT)]
    after = appointment.rule(_turns(*sent, ("user", "Hello"), ("assistant", "Yes?"), ("user", "Can you change it?")))
    for requested, more in ((True, ""), (False, " Correction: ")):
        text = "The support team will contact you, and you can tell them."
        assert (more in (said := Claims(requested=requested).check(text, ""))) and (said == text) is requested
        assert "Correction" in Claims(requested=requested).check("I have alerted the team, and they come.", "")
    assert "cannot change" in after and after != opened
    assert appointment.rule(_turns(*asked, ("assistant", CANCELLED), ("user", "My lamp is broken."))) is None
    assert appointment.rule(_turns(("user", "My lamp is broken."))) is None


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
            session=self.session, post=post, tell=self.asked.tell, topic=lambda: "My lamp.",
            yes=plan.says_yes, emergency=outage.is_emergency,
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


async def test_other_words_in_a_call() -> None:
    """The question comes again after the answer of Gemma, but not after an emergency."""
    for reply, again in (("It is ten.", [TIME]), (plan.DECLINED_TEXT, []), (plan.RISK_QUESTION, [])):
        async with _Nobody(("nobody_on_duty", 0)) as call:
            call.asked._risk_open = lambda items=call.context.items: plan.question_open(items)
            await call.says("I want to talk to a person.")
            await call.heard(1)
            await call.says("Yes.")
            await call.heard(2)
            assert await call.says("How late is it in Paris?")
            call.context.add_message(role="assistant", content=reply)
            item = SimpleNamespace(role="assistant", text_content=reply)
            call.session.emit("conversation_item_added", SimpleNamespace(item=item))
            await asyncio.sleep(person_request.QUIET_SECONDS + 0.4)
            assert call.spoken() == [OFFER, TIME, *again]
            assert call.asked.appointment.busy is bool(again)


async def test_an_emergency_in_an_answer() -> None:
    for emergency in (True, False):
        async with _Nobody(("nobody_on_duty", 0)) as call:
            asked: list[str] = []

            async def found(turns, emergency=emergency, asked=asked) -> bool:
                asked.append(turns[-1].text_content)
                return emergency

            call.agent.emergency = found
            await call.says("I want to talk to a person.")
            await call.heard(1)
            words = "Yes, now, he is shaking on the floor."
            assert await call.says(words) is emergency  # True: for the LLM
            assert asked == [words] and call.asked.appointment.busy is not emergency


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
