"""A long call stays within the context of the model (#2634)."""

from __future__ import annotations

from livekit.agents import llm

from agent.fit import MAX_TOKENS, SMALL_TOKENS, fit, tokens

SYSTEM = "You are a voice assistant."


def _ctx(*turns: tuple[str, str]) -> llm.ChatContext:
    ctx = llm.ChatContext.empty()
    ctx.add_message(role="system", content=SYSTEM)
    for role, text in turns:
        ctx.add_message(role=role, content=text)
    return ctx


def _texts(ctx: llm.ChatContext) -> list[str]:
    return [i.text_content for i in ctx.items]


def _long(n: int) -> list[tuple[str, str]]:
    turns = [("user", "My lamp is broken, that is my problem.")]
    for i in range(n):
        turns.append(("user", f"Turn {i}. " + "We talk about the garden and the weather. " * 5))
        turns.append(("assistant", f"Answer {i}. " + "I understand. " * 5))
    return turns


def test_a_normal_call_is_not_changed() -> None:
    ctx = _ctx(*_long(30))
    assert fit(ctx) is ctx


def test_a_long_call_fits_and_keeps_what_matters() -> None:
    turns = _long(400)
    turns.insert(5, ("user", "There is a bare wire next to the lamp."))
    ctx = _ctx(*turns, ("user", "What do I do now?"))
    before = _texts(ctx)
    texts = _texts(fit(ctx))
    assert texts[0] == SYSTEM
    assert texts[1] == "My lamp is broken, that is my problem."
    assert texts[2] == "There is a bare wire next to the lamp."
    assert texts[-1] == "What do I do now?"
    assert texts[3:] == before[-len(texts[3:]) :]  # the newest turns, without holes
    assert sum(tokens(i) for i in fit(ctx).items[1:]) <= MAX_TOKENS
    assert _texts(ctx) == before  # the session keeps its history


def test_one_very_long_turn_is_cut_at_its_start() -> None:
    ctx = _ctx(("user", "bla " * 30_000 + "the kettle is on fire"))
    out = fit(ctx)
    assert out.items[-1].text_content.endswith("the kettle is on fire")
    assert tokens(out.items[-1]) <= MAX_TOKENS


def test_other_scripts_count_more() -> None:
    ctx = _ctx(*[("user", "电线" * 200)] * 60)
    assert sum(tokens(i) for i in fit(ctx).items[1:]) <= MAX_TOKENS < sum(tokens(i) for i in ctx.items)


def test_the_second_try_is_much_smaller() -> None:
    out = fit(_ctx(*_long(400)), SMALL_TOKENS)
    assert sum(tokens(i) for i in out.items[1:]) <= SMALL_TOKENS
