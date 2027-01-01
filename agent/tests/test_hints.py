"""The rule for the type of the caller's question (#2634)."""

from __future__ import annotations

import pytest
from livekit.agents import llm

from agent import hints


@pytest.mark.parametrize(
    "question",
    [
        "Can I take this one? I have a headache.",
        "Is it safe to take two of these tablets?",
        "I forgot if I took my pill. Shall I take another one?",
        "My doctor said one pill of the blue box. Is this it?",
        "Is this medicine still good to use?",
        "How many of these sleeping pills can I take?",
    ],
)
def test_questions_about_taking_a_medicine(question) -> None:
    assert hints.asks_to_take(question)


@pytest.mark.parametrize("picture", [False, True])
def test_food(picture) -> None:
    for question in ("Can I still drink this?", "Is this still good to eat?"):
        assert hints.rule_for(question, picture=picture) == hints.EAT


@pytest.mark.parametrize(
    ("question", "rule"),
    [
        ("What does this medicine say?", hints.READ + hints.READ_MEDICINE),
        ("What does the package say about how to take it?", hints.READ + hints.READ_MEDICINE),
        ("What is the expiry date on this medicine?", hints.READ + hints.READ_MEDICINE),
        ("How many balls are in the box?", hints.COUNT),
        ("Which box is the sugar?", hints.FIND),
        ("Where are my keys?", hints.FIND),
    ],
)
def test_normal_questions_with_a_picture(question, rule) -> None:
    assert hints.rule_for(question, picture=True) == rule


@pytest.mark.parametrize(
    "question",
    [
        "How do I clean the outside of my iron?",
        "What temperature is good for baking bread?",
        "Can I take a photo of it?",
        "Can I take it out of the box?",
        "Can I go back to the main menu?",
        "What does the expiry date on food mean?",
        "Can I use this cable with my old printer?",
        "Can you connect me to a person?",
        "My washing machine does not start.",
        "Where can I buy a smoke alarm?",
        "What is the difference between gas and electric cooking?",
    ],
)
def test_no_rule_without_a_picture(question) -> None:
    assert hints.rule_for(question, picture=False) is None
    assert not hints.asks_to_take(question)


def test_the_rule_is_only_in_the_request() -> None:
    ctx = llm.ChatContext.empty()
    ctx.add_message(role="user", content=["Is this still good?"])
    request = hints.with_rule(ctx, hints.EAT)
    assert hints.EAT in request.items[-1].content[-1]
    assert ctx.items[-1].content == ["Is this still good?"]
    assert hints.with_rule(ctx, None) is ctx
    ctx.add_message(role="assistant", content="I do not know.")
    assert hints.with_rule(ctx, hints.EAT) is ctx  # no caller turn waits
