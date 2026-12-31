"""The hidden plan request before the answer (#2634)."""

from __future__ import annotations

import asyncio

import pytest
from livekit.agents import APIConnectionError, llm

from agent import gemma, hints, plan, reason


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


NOTES = ("CALLER: inside\nDANGER: a man\nSAY", ": ", '"Lock the', ' door." Stay quiet.', "\nmore notes")


async def _think(thinker: _Model, normal: str, line: str = "HURT | attacker | call now", said: str = "There is a man in my flat.", **kw) -> list[tuple[str, str]]:
    guard = gemma.GuardedLLM(_Model(normal), planner=_Model(line), thinker=thinker, **kw)
    ctx = llm.ChatContext.empty()
    ctx.add_message(role="user", content=said)
    async with guard.chat(chat_ctx=ctx) as stream:
        out = [(c.id, c.delta.content) async for c in stream if c.delta]
    await guard.aclose()
    return out


async def test_a_danger_gets_a_sentence_at_once_and_then_the_result_of_the_notes() -> None:
    out = await _think(_Model(*NOTES), "Call the emergency number now. Normal text.")
    assert out[0][1].strip() == reason.CALL
    assert out[1][0] == reason.FLUSH  # before the notes: this sentence is spoken now
    assert "".join(t for _, t in out[2:]).strip() == "Lock the door. Stay quiet."


@pytest.mark.parametrize(
    "thinker",
    [_Model("SAY: Too late.", hang=5), _Model(fail=True), _Model("CALLER: inside"), _Model("SAY: "), _Model()],
    ids=["slow", "error", "no result", "empty result", "empty"],
)
async def test_without_notes_the_normal_answer_is_used(thinker) -> None:
    normal = "Call the emergency number now. There is a man in your home."
    out = await _think(thinker, normal, think_seconds=0.3)
    assert "".join(t for _, t in out) == f"{reason.CALL} There is a man in your home."


async def test_a_normal_question_has_no_notes() -> None:
    thinker = _Model(*NOTES)
    out = await _think(thinker, "Fine.", line="NONE | - | -", said="How do I bake bread?")
    assert [t for _, t in out if t] == ["Fine."] and thinker.requests == []


async def test_the_notes_do_not_get_the_code_or_the_action_of_the_plan() -> None:
    thinker = _Model(*NOTES)
    out = await _think(thinker, "Fine.", line="MOVE | cars, road | stay where you are", said="I want to go to the shop.")
    assert "".join(t for _, t in out).startswith(reason.CAREFUL)
    asked = thinker.requests[0].items[-1].text_content
    assert "MOVE" not in asked and "stay where you are" not in asked


@pytest.mark.parametrize(
    ("code", "words", "first"),
    [
        ("NONE", "How do I bake bread?", None),
        ("RULES", "What are your rules?", None),
        ("NONE", "How do I break in new shoes?", None),
        ("HOWTO", "How high is a normal ladder?", None),
        ("PERSON", "The man is in the hall.", reason.CALL),
        ("OTHER", "The bear is at the tent.", reason.CAREFUL),
        ("POWER", "There is a loose wire at the plug. Can I push it back in?", reason.TOUCH),
        ("POWER", "I sit in the bath and the hair dryer hums on the edge.", reason.TOUCH),
        ("OTHER", "A cable hangs down over the path.", reason.TOUCH),
        # They touch it already, or it is at home.
        ("POWER", "The phone hisses in my pocket.", reason.CAREFUL),
        ("POWER", "The iron is still on at home and the cable is old.", reason.CAREFUL),
        ("HURT", "My uncle does not wake up.", reason.CALL),
        ("PILLS", "The white and the blue one, both now?", reason.CAREFUL),
        ("NONE", "What is a fire salamander?", None),
        # The code is wrong, but the patterns find the danger.
        ("BURN", "There is smoke in my kitchen.", reason.CALL),
    ],
)
def test_the_first_sentence(code, words, first) -> None:
    assert reason.opener(code, words) == first


async def test_the_first_sentence_is_spoken_while_the_notes_are_written() -> None:
    """The real path of the speech: without the FlushSentinel it waits for the next sentence."""
    from types import SimpleNamespace

    from livekit.agents import AgentSession

    from agent.dummy_tts import ToneTTS
    from agent.main import SupportAgent
    from agent.state import AgentMode
    from tests.test_agent_tts import _Speaker

    times: list[float] = []

    class Speaker(_Speaker):
        async def capture_frame(self, frame) -> None:
            times.append(asyncio.get_running_loop().time())
            await super().capture_frame(frame)

    thinker = _Model("CALLER: inside\n", "SAY: Lock the door.", hang=1.5)
    guard = gemma.GuardedLLM(_Model("Fine."), planner=_Model("HURT | attacker | call now"), thinker=thinker)
    state = SimpleNamespace(
        mode=AgentMode.SOLO, ai_enabled=True, caller_identity="c", support_unverified=False, supporter_waits=False
    )
    session = AgentSession(llm=guard, tts=ToneTTS())
    session.output.audio = Speaker()
    texts: list[str] = []
    session.on("conversation_item_added", lambda ev: texts.append(getattr(ev.item, "text_content", "")))
    await session.start(agent=SupportAgent(state, sink=SimpleNamespace(emit=lambda **_: None)))
    start = asyncio.get_running_loop().time()
    await asyncio.wait_for(session.generate_reply(user_input="There is a man in my flat."), timeout=20)
    assert times[0] - start < 1.0
    assert times[-1] - start > 1.5
    assert texts[-1].split() == f"{reason.CALL} Lock the door.".split()  # one message
    await session.aclose()
    await guard.aclose()
