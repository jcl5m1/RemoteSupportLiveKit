"""The hidden plan request before the answer (#2634)."""

from __future__ import annotations

import asyncio
import hashlib

import pytest
from livekit.agents import APIConnectionError, llm

from agent import gemma, hints, plan
from agent.prompts import compose_instructions
from agent.state import AgentMode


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
        ("", None),
    ],
)
def test_parse(line, result) -> None:
    assert plan.parse(line) == result


def test_each_code_of_the_prompt_has_a_rule() -> None:
    listed = plan.PROMPT[plan.PROMPT.index("Codes,") : plan.PROMPT.index("Broken words")]
    codes = {line.split(" ", 1)[0] for line in listed.splitlines()[1:] if line.strip()}
    assert codes - {"NONE", "UNCLEAR"} == set(plan.RULES) - {"NEAR", "SIGN", "VALUE"}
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


def test_first_aid_for_a_person_who_does_not_breathe() -> None:
    """Compressions, and the side position only for a person who breathes (#2788)."""
    rule = plan.RULES["HURT"]
    assert "Push hard and fast on the middle of the chest" in rule
    assert "check the breathing, turn them on the side" not in rule
    assert "Do not go to them before it is safe for you." in rule


def test_the_first_order_fits_the_place_of_the_caller() -> None:
    """In the dangerous place: the way out. Beside it: stay (#2788)."""
    inside, beside = plan.RULES["MOVE"].split("B) BESIDE")
    assert "Get off the road now." in inside and "Get off the rails now." in inside
    assert "Stay where you are" not in inside and "Do not step forward" not in inside
    assert "Stay where you are. Do not cross." in beside and "Stop. Do not step forward." in beside
    assert plan.RULES["MOVE"] in plan.FALLBACK and plan.RULES["HOLD"] in plan.FALLBACK


def test_the_other_prompts_did_not_change() -> None:
    """Gemma mixes up rules easily: a change of one text must not change another one by accident."""
    texts = {"PROMPT": plan.PROMPT, "PICTURE": plan.PICTURE, "ANSWER": plan.ANSWER}
    texts |= {k: v for k, v in plan.RULES.items() if k not in ("MOVE", "HOLD")}
    texts |= {k: getattr(hints, k) for k in ("TAKE", "EAT", "TOUCH", "EMERGENCY", "READ", "READ_MEDICINE", "COUNT", "FIND")}
    texts["SYSTEM"] = compose_instructions(AgentMode.SOLO)
    found = hashlib.sha256("\0".join(f"{k}={texts[k]}" for k in sorted(texts)).encode()).hexdigest()
    assert found == "c5625043269911c77d6d54afa1296c78874b1db5808a0978399bc7c33cf69372"
