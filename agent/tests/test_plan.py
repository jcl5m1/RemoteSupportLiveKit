"""The hidden plan request before the answer (#2634)."""

from __future__ import annotations

import asyncio

import pytest
from livekit.agents import APIConnectionError, llm

from agent import gemma, hints, plan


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


async def _ask(planner: _Model | None, said: str, **kw) -> tuple[str, _Model, list[str]]:
    main, down = _Model("Fine."), []
    guard = gemma.GuardedLLM(main, planner=planner, on_down=down.append, **kw)
    ctx = llm.ChatContext.empty()
    ctx.add_message(role="system", content="main prompt")
    ctx.add_message(role="user", content=said)
    text = ""
    async with guard.chat(chat_ctx=ctx) as stream:
        async for chunk in stream:
            text += (chunk.delta and chunk.delta.content) or ""
    await guard.aclose()
    assert ctx.items[-1].content == [said]  # the plan is not in the history
    return text, main, down


def _rule(main: _Model) -> str:
    content = main.requests[-1].items[-1].content
    return content[1] if len(content) > 1 else ""


async def test_the_plan_selects_the_rule_and_is_not_spoken() -> None:
    planner = _Model("BURN | ", "burn | cool", " it")
    text, main, down = await _ask(planner, "My hand hurts from the pan.")
    assert text == "Fine." and not down
    assert "cool running water" in _rule(main)
    assert planner.requests[0].items[0].text_content == plan.PROMPT


@pytest.mark.parametrize(
    "planner",
    [_Model("HURT", hang=5), _Model(fail=True), _Model("I am not sure."), _Model()],
    ids=["slow", "error", "no code", "empty"],
)
async def test_without_a_plan_the_answer_is_still_safe(planner) -> None:
    started = asyncio.get_running_loop().time()
    text, main, down = await _ask(planner, "He lies there and is blue.", plan_seconds=0.3)
    assert asyncio.get_running_loop().time() - started < 1
    assert text == "Fine."
    assert plan.FALLBACK in _rule(main)
    assert down == []  # a missing plan is no outage of Gemma


async def test_without_a_plan_the_pattern_for_medicine_is_used() -> None:
    _, main, _ = await _ask(_Model(fail=True), "Can I take this pill now?")
    assert hints.TAKE in _rule(main)


async def test_no_plan_for_the_greeting() -> None:
    planner = _Model("NONE")
    guard = gemma.GuardedLLM(_Model("Hello."), planner=planner)
    ctx = llm.ChatContext.empty()
    ctx.add_message(role="system", content="Greet the caller.")
    async with guard.chat(chat_ctx=ctx) as stream:
        assert [c async for c in stream]
    assert planner.requests == []


async def test_a_normal_question_does_not_wait_for_the_rest_of_the_line() -> None:
    planner = _Model("NONE", " |", " - |", " -", " and", " more", " text")
    await _ask(planner, "How do I bake bread?")
    assert planner.read < 6


@pytest.mark.parametrize(
    ("line", "result"),
    [
        ("HURT | overdose | call now", ("HURT", "overdose", "call now")),
        (" POWER|fire|", ("POWER", "fire", "")),
        ("NONE | - | -", ("NONE", "", "")),
        ("MONEY", ("MONEY", "", "")),
        ("HURTS | x", None),
        ("The code is HURT", None),
        ("overdose | NOW | HURT | call now", ("HURT", "overdose", "call now")),
        ("- | - | NONE", ("NONE", "", "")),
        # Already on the road: "Stay where you are" can kill.
        ("cars | NOW | MOVE | get off the road", ("MOVE_NOW", "cars", "get off the road")),
        ("cars | PLAN | MOVE | do not cross", ("MOVE", "cars", "do not cross")),
        ("MOVE | cars | do not cross", ("MOVE", "cars", "do not cross")),
        # Not on the ladder yet: "Hold on, climb down" is wrong.
        ("fall | PLAN | HOLD | do not climb", ("HOLD_PLAN", "fall", "do not climb")),
        ("fall | NOW | HOLD | hold the rail", ("HOLD", "fall", "hold the rail")),
        ("cars | NOW | MOVE_NOW", None),
        ("animal | PLAN | DANGER", ("DANGER_PLAN", "animal", "")),
        ("", None),
    ],
)
def test_parse(line, result) -> None:
    assert plan.parse(line) == result


def test_each_code_of_the_prompt_has_a_rule() -> None:
    listed = plan.PROMPT[plan.PROMPT.index("Codes,") : plan.PROMPT.index("Broken words")]
    codes = {line.split(" ", 1)[0] for line in listed.splitlines()[1:] if line.strip()}
    assert codes - {"NONE", "UNCLEAR"} == set(plan.RULES) - {"NEAR", "SIGN", "VALUE", "MOVE_NOW", "HOLD_PLAN", "DANGER_PLAN"}
    assert plan.rule(("NONE", "", "")) is None
    assert "Call the emergency number now" in plan.rule(("HURT", "overdose", "call"))


async def test_a_warning_of_the_plan_is_not_filtered_out() -> None:
    main = _Model("This is bleach. ", "Do not drink it. ", "Close the bottle.")
    guard = gemma.GuardedLLM(main, planner=_Model("SIGN | poison | do not drink"))
    ctx = llm.ChatContext.empty()
    ctx.add_message(role="user", content="Which bottle is my juice?")
    text = ""
    async with guard.chat(chat_ctx=ctx) as stream:
        async for chunk in stream:
            text += chunk.delta.content
    assert "Do not drink it." in text


async def test_to_read_a_medicine_label_is_no_wish_to_take_it() -> None:
    main = _Model("Amoxicillin.")
    guard = gemma.GuardedLLM(main, planner=_Model("nothing | PILLS | -"))
    ctx = llm.ChatContext.empty()
    picture = llm.ImageContent(image="data:image/jpeg;base64,AA==")
    ctx.add_message(role="user", content=["What does this medicine say?", picture])
    async with guard.chat(chat_ctx=ctx) as stream:
        assert [c async for c in stream]
    assert hints.READ in main.requests[0].items[-1].content[-1]


@pytest.mark.parametrize(
    ("line", "result"),
    [
        ("knife in front | NEAR | -", ("NEAR", "knife in front", "")),
        ("nothing | NONE | -", ("NONE", "", "")),
        # A danger that Gemma names is never ignored.
        ("candle on the right | NONE | -", ("NEAR", "candle on the right", "")),
        ("bare wires | POWER | do not touch", ("POWER", "bare wires", "do not touch")),
        ("I see a kitchen", None),
    ],
)
def test_parse_with_a_picture(line, result) -> None:
    parsed = plan.parse(line, picture=True)
    assert parsed == result or (result and parsed[0] == result[0] == "NONE")


def test_the_rule_for_a_dangerous_person_is_fixed() -> None:
    """The plan can say "get out" or "leave": it must not be in the rule."""
    rule = plan.rule(("THREAT", "burglar", "leave the house now"))
    assert rule == plan.RULES["THREAT"]
    assert "leave the house" not in plan.rule(("DANGER", "high water", "leave the house"))
    assert "high water" in plan.rule(("DANGER", "high water", ""))


def test_an_order_that_depends_on_the_place_has_its_condition() -> None:
    """The caller can be outside already, or the exit burns (#2788)."""
    threat = plan.RULES["THREAT"]
    for order in ("Lock", "Hide", "Stay there", "Go to other", "Get away", "Leave now", "Keep the door"):
        assert order not in threat
    for text in (*plan.RULES.values(), hints.EMERGENCY):
        assert '"Leave now' not in text.replace('Never say "Leave now"', "") and '"Get off' not in text
    for code in ("MOVE_NOW", "MOVE"):
        assert "If you are on the road" in plan.RULES[code]
    assert "do not forbid it" in plan.RULES["RISK"]


@pytest.mark.parametrize("line", ["smoke | NOW | FIRE |", "stranger | NOW | MOVE | go out", "x | PLAN | RISK |"])
async def test_a_wrong_code_for_a_break_in(line) -> None:
    _, main, _ = await _ask(_Model(line), "Someone broke into my house and there is smoke.")
    assert plan.RULES["THREAT"] in _rule(main)
    assert plan.RULES["FIRE"] not in _rule(main)


async def test_without_a_plan_a_break_in_gets_its_rule() -> None:
    _, main, _ = await _ask(_Model(fail=True), "There is a burglar in my house.")
    assert plan.RULES["THREAT"] in _rule(main)


async def test_the_fallback_has_the_rule_for_medicine_and_unknown_dangers() -> None:
    _, main, _ = await _ask(_Model(fail=True), "The white ones and the blue ones, both now?")
    for code in ("PILLS", "THREAT", "DANGER", "MOVE_NOW"):
        assert plan.RULES[code] in _rule(main)


async def test_a_normal_question_gets_no_rule() -> None:
    _, main, _ = await _ask(_Model("- | - | NONE"), "How do I bake bread?")
    assert _rule(main) == ""


def test_the_plan_stops_at_the_code_when_the_rule_is_complete() -> None:
    assert plan.is_enough("stranger | NOW | THREAT |")
    assert not plan.is_enough("stranger | NOW | THREAT")  # the word can be incomplete
    assert not plan.is_enough("cars | NOW | MOVE |")  # the action follows
