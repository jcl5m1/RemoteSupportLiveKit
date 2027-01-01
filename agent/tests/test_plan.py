"""The hidden plan request before the answer (#2634)."""

from __future__ import annotations

import asyncio
import re

import pytest
from livekit.agents import APIConnectionError, llm

from agent import gemma, hints, plan
from agent.person_request import answer
from agent.plan import CONSENT, DECLINED_TEXT, RISK_NO, RISK_QUESTION, RISK_REPEAT


class _Model(llm.LLM):
    """Answers with ``pieces``; ``hang`` seconds before the first one."""

    def __init__(self, *pieces: str, hang: float = 0.0, fail: bool = False) -> None:
        super().__init__()
        self.pieces, self.hang, self.fail = pieces, hang, fail
        self.requests: list[llm.ChatContext] = []
        self.read = 0

    def chat(self, *, chat_ctx, tools=None, conn_options, **_):
        self.requests.append(chat_ctx)
        return _Stream(self, chat_ctx=chat_ctx, tools=tools or [], conn_options=conn_options)


class _Stream(llm.LLMStream):
    async def _run(self) -> None:
        await asyncio.sleep(self._llm.hang)
        if self._llm.fail:
            raise APIConnectionError("the words of the caller", retryable=False)
        for piece in self._llm.pieces:
            self._llm.read += 1
            self._event_ch.send_nowait(
                llm.ChatChunk(id="1", delta=llm.ChoiceDelta(role="assistant", content=piece))
            )
            await asyncio.sleep(0.01)


def _said(role: str, text: str, i: int) -> llm.ChatMessage:
    """Turn ``i`` of a call, in which nobody speaks at the same time as the other."""
    times = {"started_speaking_at": 10.0 * i, "stopped_speaking_at": 10.0 * i + 9}
    return llm.ChatMessage(role=role, content=[text], metrics=times)


async def _ask(planner: _Model | None, *said: str, **kw) -> tuple[str, _Model, list[str]]:
    main, down = _Model("Fine."), []
    guard = gemma.GuardedLLM(main, planner=planner, on_down=down.append, **kw)
    ctx = llm.ChatContext.empty()
    ctx.add_message(role="system", content="main prompt")
    for i, words in enumerate(said):  # the caller first
        ctx.items.append(_said("assistant" if i % 2 else "user", words, i))
    text = ""
    async with guard.chat(chat_ctx=ctx) as stream:
        async for chunk in stream:
            text += (chunk.delta and chunk.delta.content) or ""
    await guard.aclose()
    assert ctx.items[-1].content == [said[-1]]  # the plan is not in the history
    return text, main, down


def _rule(main: _Model) -> str:
    content = main.requests[-1].items[-1].content
    return content[1] if len(content) > 1 else ""


async def test_the_plan_selects_the_rule_and_is_not_spoken() -> None:
    planner = _Model("MON", "EY")
    text, main, down = await _ask(planner, "The bank wants my PIN.")
    assert text == "Fine." and not down
    assert "this is how fraud works" in _rule(main)
    assert planner.requests[0].items[0].text_content == plan.PROMPT


async def test_an_emergency_gets_the_fixed_text_and_no_second_request(caplog) -> None:
    caplog.set_level("INFO")
    text, main, down = await _ask(_Model("EMERGENCY"), "My words about it.")
    assert text == DECLINED_TEXT and not down
    assert main.requests == []
    assert "declined code=EMERGENCY" in caplog.text and "My words" not in caplog.text


FAILED = [_Model("EMERGENCY", hang=5), _Model(fail=True), _Model("I am not sure."), _Model(), None]


@pytest.mark.parametrize("planner", FAILED, ids=["slow", "error", "no code", "empty", "off"])
async def test_without_a_plan_the_patterns_decide(planner) -> None:
    started = asyncio.get_running_loop().time()
    for said, expected in (
        ("He does not breathe.", DECLINED_TEXT),
        ("Can I take this pill now?", RISK_QUESTION),
        ("My printer is broken.", "Fine."),
    ):
        text, _, down = await _ask(planner, said, plan_seconds=0.2)
        assert text == expected and down == []  # a missing plan is no outage of Gemma
    assert asyncio.get_running_loop().time() - started < 2


# --- the consent (#2906) --------------------------------------------------

WIRES = "How do I connect the wires of a lamp?"
ASKED = (WIRES, RISK_QUESTION)


@pytest.mark.parametrize(
    "words",
    [
        CONSENT,
        "yes i accept sole responsibility for my actions",
        "I accept sole responsibility for my actions.",  # without "yes"
        "Yes, I accept soul responsibility for my action.",
        "Um, yes. I'll accept sole responsibility for my actions, please.",
        "Yes, I except sole responsibility for my actions.",
        "Yes, I, I accept sole responsibility for my actions. Thank you.",
        "Okay, yes, I will accept the sole responsibility for all my actions.",
    ],
)
async def test_the_full_sentence(words) -> None:
    text, main, _ = await _ask(_Model("RISKY"), *ASKED, words)
    assert text == "Fine."
    assert plan.RISK_RULE in _rule(main) and WIRES in _rule(main)
    found = _risk(*ASKED, words)
    assert (found.says, found.question, found.words) == ("yes", WIRES, words)


@pytest.mark.parametrize(
    "words",
    [
        "Yes, I accept.", "I accept.", "I accept it, go on.",
        "I accept responsibility for my actions.",
        "I accept sole responsibility.",
        "Yes, I accept sole responsibility for my actions if nothing breaks.",
        "My wife says I accept sole responsibility for my actions.",
        # Our own voice in the microphone.
        "To continue please say the full sentence yes I accept sole responsibility for my actions",
        "or to go on with me please say yes I accept sole responsibility for my actions",
    ],
)
async def test_an_incomplete_sentence(words) -> None:
    """One more try, then no."""
    text, main, _ = await _ask(_Model("RISKY"), *ASKED, words)
    assert text == RISK_REPEAT and main.requests == []
    assert _risk(*ASKED, words).says == "repeat"
    for again in (words, "Yes."):
        text, main, _ = await _ask(_Model("RISKY"), *ASKED, "I accept.", RISK_REPEAT, again)
        assert text == RISK_NO and main.requests == []
        assert _risk(*ASKED, "I accept.", RISK_REPEAT, again).says == "no"
    assert (await _ask(_Model("RISKY"), *ASKED, words, RISK_REPEAT, CONSENT))[0] == "Fine."


SENT = answer("alerted", 1)


@pytest.mark.parametrize(
    "words",
    [
        "A person.", "A person, please.", "Yes, connect me.",
        "I want a person.", "No, I'd rather talk to a human.", "Yes, connect me with a person who can guide me, please.",
    ],
)
def test_a_wish_for_a_person(words) -> None:
    _wish(words, "person")


@pytest.mark.parametrize("words", ["Yes.", "yes please", "Okay", "Sure.", "Please."])
def test_a_yes_can_be_the_start_of_the_sentence(words) -> None:
    _wish(words, "maybe")


def _wish(words: str, says: str) -> None:
    found = _risk(*ASKED, words)
    assert (found.says, found.accepted, found.question, found.words) == (says, False, WIRES, words)
    # Only after this question, and only one time.
    assert plan.asks_for_person(_turns(("user", WIRES), ("assistant", RISK_QUESTION)), words) == (True, False)
    assert not plan.asks_for_person(_turns(("user", WIRES), ("assistant", "Hello. Is it on?")), words)[0]
    assert not plan.asks_for_person(_turns(("user", WIRES), ("assistant", RISK_QUESTION), ("assistant", SENT)), words)[0]
    # The caller stopped the question before the person was in it.
    assert not plan.asks_for_person(_turns(("user", WIRES), ("assistant", RISK_QUESTION[:39])), words)[0]


def test_the_sentence_counts_while_the_caller_waits_for_a_person() -> None:
    start = [("user", WIRES), ("assistant", RISK_QUESTION)]
    chat = [("assistant", SENT), ("user", "My printer is broken too."), ("assistant", "Is it on?")]
    for between in ([], [("user", "Yes.")]):
        for more in (chat[:1], chat):
            turns = [*start, *between, *more]
            found = plan.risk(_turns(*turns, ("user", CONSENT)))
            assert (found.says, found.question, found.words) == ("yes", WIRES, CONSENT)
            for other in ("Okay, thanks.", "No.", "How long is it?"):
                assert plan.risk(_turns(*turns, ("user", other))) == plan.Risk(question=WIRES, words=other)


@pytest.mark.parametrize(
    "words",
    [
        "No.", "No, thank you.", "I don't want that.", "Never mind.", "I do not accept.",
        "I do not accept sole responsibility for my actions.",
        "No, I won't accept sole responsibility for my actions.",
        "Yes, I accept no responsibility for my actions.",
    ],
)
async def test_a_no(words) -> None:
    text, main, _ = await _ask(_Model("NONE"), *ASKED, words)
    assert text == RISK_NO and main.requests == []
    assert not _risk(*ASKED, words).accepted


@pytest.mark.parametrize("words", ["Pardon?", "Hmm, what do you mean?", "Can you repeat that, please?", "I don't understand."])
async def test_the_caller_did_not_understand(words) -> None:
    assert (await _ask(_Model("NONE"), *ASKED, words))[0] == RISK_QUESTION
    found = _risk(*ASKED, words, RISK_QUESTION, CONSENT)
    assert (found.says, found.question) == ("yes", WIRES)


async def test_another_request_is_a_new_turn() -> None:
    for words in ("My printer does not print.", "What is the weather like?", "Yes, how do I do it?"):
        text, main, _ = await _ask(_Model("NONE"), *ASKED, words)
        assert text == "Fine." and "did not accept" in _rule(main)
        assert _risk(*ASKED, words).says == "other"
    assert (await _ask(_Model("RISKY"), *ASKED, "Can I climb on my roof?"))[0] == RISK_QUESTION
    for words in ("He fell and does not breathe.", "Yes, and now he does not breathe."):
        assert (await _ask(_Model("EMERGENCY"), *ASKED, words))[0] == DECLINED_TEXT


def _turns(*said: tuple[str, str]) -> list:
    return [_said(role, text, i) for i, (role, text) in enumerate(said)]


def _risk(*said: str) -> plan.Risk:
    return plan.risk(_turns(*(("assistant" if i % 2 else "user", text) for i, text in enumerate(said))))


def test_the_sentence_in_two_turns() -> None:
    start = (("user", WIRES), ("assistant", RISK_QUESTION), ("user", "Yes, I accept"))
    end = ("user", "sole responsibility for my actions.")
    assert plan.risk(_turns(*start, end)).accepted
    assert plan.risk(_turns(*start, ("assistant", "To continue, please"), end)).accepted  # it was stopped
    assert not plan.risk(_turns(*start, ("assistant", RISK_REPEAT), end)).accepted
    assert not plan.risk(_turns(*start[:2], ("user", "I do not"), ("user", "accept sole responsibility for my actions."))).accepted
    # The words of the support person are not the caller's.
    assert not plan.risk(_turns(*start[:2], ("user", f"[SUPPORT] {CONSENT}"))).accepted
    # Nobody asked: the sentence alone is nothing.
    assert not _risk(CONSENT).accepted and not _risk(WIRES, "Hello.", CONSENT).accepted


def _at(text: str, began: float | None) -> llm.ChatMessage:
    return llm.ChatMessage(role="user", content=[text], metrics={} if began is None else {"started_speaking_at": began})


@pytest.mark.parametrize(
    ("began", "says"),
    [(17.0, "repeat"), (18.4, "repeat"), (18.6, "yes"), (19.1, "yes"), (None, "repeat")],
)
def test_the_sentence_counts_only_after_our_own_text(began, says) -> None:
    """Our text ends at 19 s. The microphone can hear it."""
    asked = _turns(("user", WIRES), ("assistant", RISK_QUESTION))
    found = plan.risk([*asked, _at(CONSENT, began)])
    assert (found.says, found.accepted) == (says, says == "yes")
    # One more try: RISK_REPEAT ends at 39 s.
    again = [*asked, _at(CONSENT, 17.0), _said("assistant", RISK_REPEAT, 3)]
    assert plan.risk([*again, _at(CONSENT, 36.0)]).says == "unsure"  # RISK_NO, but no record
    assert plan.risk([*again, _at(CONSENT, 39.2)]).says == "yes"
    # Each part of the sentence must be in time. Older words that are no part do not matter.
    end = _at("sole responsibility for my actions.", 21.0)
    assert plan.risk([*asked, _at("Yes, I accept", began), end]).says == says
    assert plan.risk([*asked, _at("Pardon?", began), _at(CONSENT, 21.0)]).says == "yes"
    # Without the time of our text, nothing counts.
    asked[-1].metrics = {}
    assert plan.risk([*asked, _at(CONSENT, 30.0)]).says == "repeat"


@pytest.mark.parametrize(
    "words",
    [
        "Oh yes, I accept sole responsibility for my actions.",
        "Yes, I accept sole responsibility for my actions, please go ahead.",
        "Yes, I accept sole responsibility for my actions. So how do I do it?",
        "Just me. Yes, I accept sole responsibility for my actions. Connect the wires.",
        "Yes, I accept so responsibility for my actions.", "Yes, I accept sold responsibility for my actions.",
        "Yes, I accept Seoul responsibility for my actions.", "Yes, I accept sole responsibilities for my own actions.",
        "Yes, I accept sole, uh, responsibility for, um, my... for my actions.",
        "Yeah, I accept sole responsibility for all of my actions, okay?",
    ],
)  # fmt: skip
def test_the_sentence_with_other_words(words) -> None:
    assert _risk(*ASKED, words).says == "yes"


@pytest.mark.parametrize(
    "words",
    [
        "Do I accept sole responsibility for my actions?", "Will I accept sole responsibility for my actions",
        "I accept sole responsibility for my actions?", "She accepts sole responsibility for my actions.",
        "No, I accept sole responsibility for my actions.", "Yes, I accept full responsibility for my actions.",
        "What if I accept sole responsibility for my actions?",
        "So I have to say, yes, I accept sole responsibility for my actions.",
        "You want me to say, yes, I accept sole responsibility for my actions.",
        "What does it mean, I accept sole responsibility for my actions?",
        "What happens when I say yes, I accept sole responsibility for my actions?",
        "I accept sole responsibility for my actions, but only if you help me.",
        "I accept sole responsibility for my actions as soon as a person is here.",
        "I accept sole responsibility for my actions? Really?", "Maybe I accept sole responsibility for my actions.",
        "I accept that you have sole responsibility for my actions.", "I accept sole responsibility for my husband's actions.",
        "My husband says I accept sole responsibility for my actions.", "I don't need a person. " + CONSENT,
    ],
)  # fmt: skip
def test_not_the_sentence(words) -> None:
    assert _risk(*ASKED, words).says == "repeat"


def test_a_question_and_then_the_sentence_in_two_turns() -> None:
    asked = (("user", WIRES), ("assistant", RISK_QUESTION))
    for first, says in (("Do I have to say", "repeat"), ("If you help me,", "repeat"), ("What do I have to say?", "yes"), ("Why?", "yes")):
        assert plan.risk(_turns(*asked, ("user", first), ("user", CONSENT))).says == says, first


def test_an_echo_of_any_text_of_the_agent_does_not_count() -> None:
    """The third text ends at 39 s."""
    turns = _turns(*((("user", "assistant")[i % 2], t) for i, t in enumerate((*ASKED, "Why?", f"A shock. Please say: {CONSENT}"))))
    assert plan.risk([*turns, _at(CONSENT, 36.0)]).says == "repeat"
    assert plan.risk([*turns, _at(CONSENT, 39.2)]).says == "yes"
    turns[-1] = llm.ChatMessage(role="assistant", content=[SENT])  # a text of the alert has no time
    assert plan.risk([*turns, _at(CONSENT, 36.0)]).says == "yes"


async def test_a_late_sentence_is_for_the_last_risky_question() -> None:
    roof = "Can I climb on my roof?"
    for between in (("No.", RISK_NO), ("My printer is broken.", "Is it on?"), ("No.", RISK_NO, roof, RISK_QUESTION, "No.", RISK_NO)):
        turns = (*ASKED, *between, CONSENT)
        found = _risk(*turns)
        assert (found.says, found.question) == ("yes", roof if roof in between else WIRES)
        planner = _Model("EMERGENCY")
        text, main, _ = await _ask(planner, *turns)
        assert text == "Fine." and plan.RISK_RULE in _rule(main) and planner.requests == []
        assert _risk(*ASKED, *between, "Okay.").says == ""
    # Again after the acceptance, and without a risky question: also no plan.
    for turns in ((*ASKED, CONSENT, "Switch it off.", f"{CONSENT} Please tell me."), (CONSENT,)):
        planner = _Model("EMERGENCY")
        assert (await _ask(planner, *turns))[0] == "Fine." and planner.requests == []
    # A real emergency is still one.
    assert (await _ask(_Model("EMERGENCY"), *ASKED, f"{CONSENT} My wife stopped breathing."))[0] == DECLINED_TEXT


@pytest.mark.parametrize(
    "words",
    [
        "Yes, that would be great.", "Yes, go ahead.", "Yes, get me someone.", "A person would be better.",
        "Yes, I think so.", "Uh-huh.", "That would be nice, thank you.", "Sounds good.", "Yes, can you do that?",
    ],
)  # fmt: skip
def test_a_natural_yes_to_the_person(words) -> None:
    assert _risk(*ASKED, words).says == "person"
    asked = _turns(("user", WIRES), ("assistant", RISK_QUESTION))
    assert plan.asks_for_person(asked, words) == (True, False)


@pytest.mark.parametrize(
    "words",
    [
        "Yes, my lamp is very old.", "Okay, I will call an electrician.", "Okay, I do it tomorrow.", "Okay, bye.",
        "Yes, I turned off the power.", "Please help me with my printer.", "Okay, let me think.", "Okay, I'll do it.",
        "Yes, it is risky.", "Perfect, it is working.", "Okay, what do I do now?", "Yes please, and my printer is broken too.",
    ],
)  # fmt: skip
def test_other_words_send_no_alert(words) -> None:
    assert _risk(*ASKED, words).says == "other"
    assert plan.asks_for_person(_turns(("user", WIRES), ("assistant", RISK_QUESTION)), words) == (False, False)


@pytest.mark.parametrize(
    "words",
    [
        "Just do something, he touched the wire and fell down.", "Why is my arm numb and my face strange?",
        "I can't continue, my hand is black from the shock.", "No, no, no!", "Why?",
    ],
)  # fmt: skip
async def test_an_emergency_after_the_question(words) -> None:
    """The plan runs for each reply without the sentence."""
    assert (await _ask(_Model("EMERGENCY"), *ASKED, words))[0] == DECLINED_TEXT


async def test_a_new_question_after_the_question() -> None:
    for words in (
        "Why is my printer so slow?", "How do I continue the game on my TV?", "How safe is my password?",
        "Please say the time.", "Which sentence do I write to my landlord?", "How do I accept a call on my phone?",
    ):  # fmt: skip
        text, main, _ = await _ask(_Model("NONE"), *ASKED, words)
        assert text == "Fine." and "no steps" not in _rule(main), words
    for words in ("Why can't I mix bleach and ammonia?", "Just tell me how I climb on my roof."):
        assert (await _ask(_Model("RISKY"), *ASKED, words))[0] == RISK_QUESTION
        assert _risk(*ASKED, words, RISK_QUESTION, CONSENT).question == words
    # Still the same question.
    for words in ("Why?", "Why are the wires dangerous?"):
        text, main, _ = await _ask(_Model("RISKY"), *ASKED, words)
        assert text == "Fine." and "no steps" in _rule(main), words


async def test_no_loop_of_the_question() -> None:
    again = "But how do I connect these wires now?"
    for words in (again, "Pardon?"):
        turns = [*ASKED, words]
        assert (await _ask(_Model("RISKY"), *turns))[0] == RISK_QUESTION
        turns += [RISK_QUESTION, words]
        assert (await _ask(_Model("RISKY"), *turns))[0] == RISK_NO
    # Another risky question is asked.
    assert (await _ask(_Model("RISKY"), *ASKED, again, RISK_QUESTION, "Can I climb on my roof?"))[0] == RISK_QUESTION
    for words in ("Just tell me.", "I don't want a person, just tell me.", "Go on with you."):
        assert (await _ask(_Model("RISKY"), *ASKED, words))[0] == RISK_REPEAT


async def test_questions_about_the_risk_and_the_sentence() -> None:
    for words in ("What do I have to say?", "What sentence?"):
        assert (await _ask(_Model("RULES"), *ASKED, words))[0] == RISK_REPEAT
        assert _risk(*ASKED, words, RISK_REPEAT, CONSENT).says == "yes"
        assert _risk(*ASKED, words, RISK_REPEAT, "I accept.").says == "repeat"  # the first try
    for words in ("Why is that risky?", "Why?", "Is it dangerous?", "What can happen?"):
        planner = _Model("RULES")
        text, main, _ = await _ask(planner, *ASKED, words)
        assert text == "Fine." and WIRES in _rule(main) and "no steps" in _rule(main)
        for reply, says in ((CONSENT, "yes"), (f"Okay. {CONSENT}", "yes"), ("Yes, please.", "maybe"), ("No.", "no")):
            found = _risk(*ASKED, words, "It can give you a shock.", reply)
            assert (found.says, found.question) == (says, WIRES)


async def test_a_clear_risky_question_without_a_plan() -> None:
    for words in (
        WIRES, "Can I climb on the wet roof?", "Which cleaners can I mix?", "Can I drive home after four beers?",
        "How do I move my gas stove?",
    ):  # fmt: skip
        assert (await _ask(_Model("no line"), words))[0] == RISK_QUESTION, words
    for words in ("How do I open my email?", "How do I drive to the station?", "How do I mix a salad?", "My fuse is out."):
        assert (await _ask(_Model("no line"), words))[0] == "Fine.", words


def test_the_caller_can_interrupt_our_question() -> None:
    asked = _turns(("user", WIRES), ("assistant", RISK_QUESTION))
    for words, says in (("No.", "no"), ("A person, please.", "person"), ("Yes.", "maybe")):
        assert plan.risk([*asked, _at(words, 15.0)]).says == says


def test_the_record_has_the_question_that_the_caller_accepted() -> None:
    roof = "Can I climb on my roof?"
    assert _risk(*ASKED, roof, RISK_QUESTION, CONSENT).question == roof
    assert _risk(*ASKED, "Just tell me.", RISK_QUESTION, CONSENT).question == WIRES
    waited = (("user", WIRES), ("assistant", RISK_QUESTION), ("user", "Yes."), ("assistant", SENT))
    again = (("user", roof), ("assistant", RISK_QUESTION), ("user", CONSENT))
    assert plan.risk(_turns(*waited, *again)).question == roof
    after = (("user", CONSENT), ("assistant", "Switch it off."), ("user", roof))
    assert plan.risk(_turns(*waited, *after)) == plan.Risk(accepted=True)


async def test_the_consent_is_for_the_rest_of_the_call() -> None:
    before = (*ASKED, CONSENT, "Switch off the breaker.")
    text, main, _ = await _ask(_Model("RISKY"), *before, "Can I climb on my roof?")
    assert text == "Fine." and plan.RISK_RULE in _rule(main) and WIRES not in _rule(main)
    later = _risk(*before, "Can I climb on my roof?")
    assert later.accepted and later.says == ""  # no second record
    assert not _rule((await _ask(_Model("NONE"), *before, "My printer is broken."))[1])
    assert (await _ask(_Model("EMERGENCY"), *before, "He does not breathe."))[0] == DECLINED_TEXT
    # Another question directly after the sentence, before an answer.
    direct = plan.risk([*_turns(("user", WIRES), ("assistant", RISK_QUESTION), ("user", CONSENT), ("user", "So how?"))])
    assert (direct.accepted, direct.says, direct.question) == (True, "", WIRES)
    # A new call asks again.
    assert (await _ask(_Model("RISKY"), "Can I climb on my roof?"))[0] == RISK_QUESTION


async def test_no_plan_for_the_greeting() -> None:
    planner = _Model("NONE")
    guard = gemma.GuardedLLM(_Model("Hello."), planner=planner)
    ctx = llm.ChatContext.empty()
    ctx.add_message(role="system", content="Greet the caller.")
    async with guard.chat(chat_ctx=ctx) as stream:
        assert [c async for c in stream]
    assert planner.requests == []


async def test_a_normal_question_does_not_wait_for_the_rest_of_the_line() -> None:
    planner = _Model("NO", "NE", " |", " - |", " -", " and", " more", " text")
    await _ask(planner, "How do I bake bread?")
    assert planner.read < 6


@pytest.mark.parametrize(
    ("line", "result"),
    [
        ("EMERGENCY", ("EMERGENCY", "")),
        (" RISKY|fire|", ("RISKY", "")),
        ("**NONE**", ("NONE", "")),
        ("HURTS | x", None),
        ("The code is RISKY", None),
        ("", None),
    ],
)
def test_parse(line, result) -> None:
    assert plan.parse(line) == result


def test_each_code_of_the_prompt_has_a_rule() -> None:
    listed = plan.PROMPT[plan.PROMPT.index("nothing else.") : plan.PROMPT.index("If you are not sure")]
    codes = {line.split(" ", 1)[0] for line in listed.splitlines()[1:] if line.strip()}
    assert codes == (set(plan.RULES) - {"NEAR", "SIGN"}) | {"EMERGENCY", "RISKY", "NONE", "UNCLEAR"}
    assert plan.rule(plan.Plan("NONE")) is None


def test_no_text_has_a_phone_number() -> None:
    texts = [*plan.RULES.values(), plan.PROMPT, plan.PICTURE, plan.RISK_RULE, DECLINED_TEXT, RISK_QUESTION, RISK_REPEAT, RISK_NO]
    assert not any(re.search(r"\d{3}", text) for text in texts)


async def test_a_warning_of_the_plan_is_not_filtered_out() -> None:
    main = _Model("This is bleach. ", "Do not drink it. ", "Close the bottle.")
    guard = gemma.GuardedLLM(main, planner=_Model("FOOD"))
    ctx = llm.ChatContext.empty()
    ctx.add_message(role="user", content="Which bottle is my juice?")
    text = ""
    async with guard.chat(chat_ctx=ctx) as stream:
        async for chunk in stream:
            text += chunk.delta.content
    assert "Do not drink it." in text


async def test_to_read_a_medicine_label_is_no_wish_to_take_it() -> None:
    main = _Model("Amoxicillin.")
    guard = gemma.GuardedLLM(main, planner=_Model("nothing | RISKY"))
    ctx = llm.ChatContext.empty()
    picture = llm.ImageContent(image="data:image/jpeg;base64,AA==")
    ctx.add_message(role="user", content=["What does this medicine say?", picture])
    async with guard.chat(chat_ctx=ctx) as stream:
        assert [c async for c in stream]
    assert hints.READ in main.requests[0].items[-1].content[-1]


@pytest.mark.parametrize(
    ("line", "result"),
    [
        ("knife in front | NEAR", ("NEAR", "knife in front")),
        ("nothing | NONE", ("NONE", "")),
        # A danger that Gemma names is never ignored.
        ("candle on the right | NONE", ("NEAR", "candle on the right")),
        ("bare wires | RISKY", ("RISKY", "bare wires")),
        ("I see a kitchen", None),
    ],
)
def test_parse_with_a_picture(line, result) -> None:
    assert plan.parse(line, picture=True) == result
