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

# 16384 less the system prompt (about 1700), the rules (at most 2300), the answer
# (300) and a reserve, because the count below is an estimate.
MAX_TOKENS = 10_000
SMALL_TOKENS = 2_000  # second try, when the model still says that it is too long
# Parts of the limit. Old turns go away in blocks, not one by one: then the start of
# the request stays the same for many turns, and the server can use its cache. With a
# start that moves each turn, the first text came 1.5 s later.
_BLOCK = 0.40
_NEWEST = 0.85  # the newest turns; the rest is for what is kept from the old ones


def tokens(item) -> int:
    """An estimate that is too high rather than too low: English has about 4
    characters for a token, other scripts can have 1."""
    if not isinstance(item, llm.ChatMessage):
        return 50
    text = item.text_content or ""
    plain = sum(c.isascii() for c in text)
    return 8 + plain // 3 + (len(text) - plain)


def _cut(item: llm.ChatMessage, limit: int) -> llm.ChatMessage:
    """The end of one very long turn, at most ``limit`` tokens."""
    text = item.text_content or ""
    size = min(len(text), limit * 3)
    while size > 100 and tokens(llm.ChatMessage(role="user", content=[text[-size:]])) > limit - 10:
        size = size * 3 // 4
    other = [c for c in item.content if not isinstance(c, str)]
    return item.model_copy(update={"content": ["... " + text[-size:], *other]})


def fit(chat_ctx: llm.ChatContext, limit: int = MAX_TOKENS) -> llm.ChatContext:
    items = chat_ctx.items
    system = next(
        (i for i in items if isinstance(i, llm.ChatMessage) and i.role in ("system", "developer")),
        None,
    )
    rest = [i for i in items if i is not system]
    sizes = [tokens(i) for i in rest]
    total = sum(sizes)
    if total <= limit:
        return chat_ctx

    block, newest = int(limit * _BLOCK), int(limit * _NEWEST)
    drop = -(-(total - newest) // block) * block  # whole blocks
    start = dropped = 0
    while start < len(rest) - 1 and dropped < drop:
        dropped += sizes[start]
        start += 1
    out = rest[start:]
    if total - dropped > newest and isinstance(out[-1], llm.ChatMessage):
        out[-1] = _cut(out[-1], newest)  # one very long turn: its end stays

    # Only from the turns that are gone, so that this part is stable too.
    caller = [i for i in rest[:start] if isinstance(i, llm.ChatMessage) and i.role == "user"]
    dangers = [i for i in reversed(caller) if names_a_danger(i.text_content or "")]
    keep, used = set(), 0
    for item in caller[:1] + dangers:
        if id(item) not in keep and used + tokens(item) <= limit - newest:
            keep.add(id(item))
            used += tokens(item)
    kept = [i for i in rest[:start] if id(i) in keep]

    copy = chat_ctx.copy()
    copy.items[:] = ([system] if system is not None else []) + kept + out
    return copy
