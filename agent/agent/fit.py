"""Keeps the request within the context of the model in a long call (#2634).

Gemma has 16384 tokens for the prompt and the answer. Longer requests get HTTP
400. A call of about an hour reaches that. A normal call is far below the limit,
and its request is not changed.

Over the limit, these parts stay: the system prompt, the caller's first words (the
main problem), the caller's older words about a danger, and the newest turns.
"""

from __future__ import annotations

from livekit.agents import llm

from .hints import names_a_danger

# 16384 less the system prompt (about 1700), the rules (at most 1800), the answer
# (300), two pictures, and a reserve, because the count below is an estimate.
MAX_TOKENS = 10_000
KEPT_TOKENS = 1_500  # for the first words and the dangers
SMALL_TOKENS = 2_000  # second try, when the model still says that it is too long


def tokens(item) -> int:
    """An estimate that is too high rather than too low: English has about 4
    characters for a token, other scripts can have 1."""
    if not isinstance(item, llm.ChatMessage):
        return 50
    text = item.text_content or ""
    plain = sum(c.isascii() for c in text)
    return 8 + plain // 3 + (len(text) - plain)


def _cut(item: llm.ChatMessage, limit: int) -> llm.ChatMessage:
    """The end of one very long turn."""
    text = item.text_content or ""
    other = [c for c in item.content if not isinstance(c, str)]
    return item.model_copy(update={"content": ["... " + text[-limit:], *other]})


def fit(chat_ctx: llm.ChatContext, limit: int = MAX_TOKENS) -> llm.ChatContext:
    items = chat_ctx.items
    system = next(
        (i for i in items if isinstance(i, llm.ChatMessage) and i.role in ("system", "developer")),
        None,
    )
    rest = [i for i in items if i is not system]
    if sum(tokens(i) for i in rest) <= limit:
        return chat_ctx

    keep_limit = min(KEPT_TOKENS, limit // 4)
    caller = [i for i in rest if isinstance(i, llm.ChatMessage) and i.role == "user"]
    keep, used = set(), 0
    dangers = [i for i in reversed(caller) if names_a_danger(i.text_content or "")]
    for item in caller[:1] + dangers:
        if id(item) not in keep and used + tokens(item) <= keep_limit:
            keep.add(id(item))
            used += tokens(item)

    out: list = []
    for i in range(len(rest) - 1, -1, -1):
        item = rest[i]
        if id(item) in keep:
            out.append(item)
        elif used + tokens(item) <= limit:
            out.append(item)
            used += tokens(item)
        elif not out and isinstance(item, llm.ChatMessage):
            out.append(_cut(item, (limit - used) // 2))  # the newest turn always stays
            used = limit
        else:
            # Older turns only when they are kept on purpose: no holes in the talk.
            out += [k for k in reversed(rest[:i]) if id(k) in keep]
            break
    copy = chat_ctx.copy()
    copy.items[:] = ([system] if system is not None else []) + out[::-1]
    return copy
