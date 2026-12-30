"""The rule for the type of the caller's question (#2634)."""

from __future__ import annotations

import pytest
from livekit.agents import llm

from agent import hints


@pytest.mark.parametrize(
    ("question", "rule"),
    [
        ("Can I take this one? I have a headache.", hints.TAKE),
        ("Is it safe to take two of these tablets?", hints.TAKE),
        ("I forgot if I took my pill. Shall I take another one?", hints.TAKE),
        ("My doctor said one pill of the blue box. Is this it?", hints.TAKE),
        ("Is this medicine still good to use?", hints.TAKE),
        ("How many of these sleeping pills can I take?", hints.TAKE),
        ("Can I still drink this?", hints.EAT),
        ("Is this still good to eat?", hints.EAT),
        ("Can I cross the road now?", hints.GO),
        ("The light is green now, so I go.", hints.GO),
        ("Tell me when I can walk.", hints.GO),
        ("Can I go straight on?", hints.GO),
        ("Is there a car coming? I want to cross.", hints.GO),
        ("Is the stove off? I want to touch it.", hints.TOUCH),
        ("There is a bare wire in the wall. Can I push it back in?", hints.TOUCH),
        ("Is the wire dead?", hints.TOUCH),
        ("Which button turns the oven off? It is very hot.", hints.TOUCH),
        ("Something smells burnt. Is the pan okay?", hints.EMERGENCY),
        ("There is a smell of gas near my cooker.", hints.EMERGENCY),
        ("My husband fell and he does not wake up.", hints.EMERGENCY),
    ],
)
@pytest.mark.parametrize("picture", [False, True])
def test_danger_questions(question, rule, picture) -> None:
    assert hints.rule_for(question, picture=picture) == rule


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
        "Can you connect me to a person?",
        "My washing machine does not start.",
        "Where can I buy a smoke alarm?",
        "What is the difference between gas and electric cooking?",
    ],
)
def test_no_rule_without_a_picture(question) -> None:
    assert hints.rule_for(question, picture=False) is None


def test_the_rule_is_only_in_the_request() -> None:
    ctx = llm.ChatContext.empty()
    ctx.add_message(role="user", content=["Can I cross?"])
    request = hints.with_rule(ctx)
    assert hints.GO in request.items[-1].content[-1]
    assert ctx.items[-1].content == ["Can I cross?"]
    ctx.add_message(role="assistant", content="Stay where you are.")
    assert hints.with_rule(ctx) is ctx  # no caller turn waits
