"""The context of the AI after a restart during a call (#2689).

The transcript has every word. The AI gets back only what it had before: a
restart must not send words to the LLM that were kept from it (AI off, a support
person leads, spoken feedback; #2677, #2684).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from livekit.agents import llm

from . import UNVERIFIED_SUPPORT_PREFIX
from .feedback import CLOSING_PROMPTS, CONFIRM, PROMPTS, Match, match_feedback

# Said once instead of a second greeting.
RESUMED = "Sorry, I was away for a moment. Please go on."


def support_line(text: str) -> str:
    return f"[SUPPORT] {text}"


def _is_feedback(rows: list[dict[str, Any]]) -> bool:
    """One turn can have more than one row, so look at them together too."""
    texts = [r["text"] for r in rows]
    return any(match_feedback(t)[0] is not Match.NO for t in (*texts, " ".join(texts)))


def without_feedback(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop the feedback dialogs. The fixed prompts of the agent mark them. In
    doubt, a row is dropped: the AI then misses a sentence, and no more."""
    out: list[dict[str, Any]] = []
    waiting: list[dict[str, Any]] = []  # caller rows, until the next agent row
    prompt: str | None = None  # the open question of the dialog

    def settle(*, answered: bool) -> None:
        # After CONFIRM, an answer of the AI means: it was no feedback.
        keep = prompt is None or (prompt == CONFIRM and answered)
        if keep and not (_is_feedback(waiting) and prompt is None):
            out.extend(waiting)
        waiting.clear()

    for row in rows:
        if row["role"] == "support":
            out.append(row)
        elif row["role"] == "caller":
            waiting.append(row)
        elif row["text"] in PROMPTS:
            waiting.clear()  # these words started or continued the dialog
            prompt = None if row["text"] in CLOSING_PROMPTS else row["text"]
        else:
            settle(answered=row["text"] != RESUMED)
            prompt = None
            out.append(row)
    settle(answered=False)
    # The rows of a support person can be out of order now.
    order = {id(row): n for n, row in enumerate(rows)}
    return sorted(out, key=lambda row: order[id(row)])


def build_context(
    rows: list[dict[str, Any]], *, addressed: Callable[[str], bool]
) -> llm.ChatContext:
    """``addressed``: the caller's words ask the agent (the ASSISTED gate)."""
    ctx = llm.ChatContext()
    for row in without_feedback(rows):
        role, text = row["role"], row["text"]
        if role == "agent":
            ctx.add_message(role="assistant", content=[text])
            continue
        if row.get("ai_enabled") is False:
            continue
        if (row.get("identity") or "").startswith(UNVERIFIED_SUPPORT_PREFIX):
            continue  # as in SupportTranscriber: no instruction for the AI (#2624)
        if role == "support":
            ctx.add_message(role="user", content=[support_line(text)])
        elif row.get("agent_mode") != "ASSISTED" or addressed(text):
            ctx.add_message(role="user", content=[text])
    return ctx
