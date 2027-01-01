"""One short rule for the type of the caller's question (#2634).

Patterns find the type of a question about a picture (read, count, find), and the LLM
request gets the rule for it, next to the caller's words. Without a match, only the
system prompt applies. agent/plan.py finds the emergencies and the risky questions;
without its answer, ``EAT`` and ``asks_to_take`` are used too.

The rule is only in the request. It is not in the history or the transcript.
"""

from __future__ import annotations

import re

from livekit.agents import llm


def _p(*parts: str) -> re.Pattern[str]:
    return re.compile("|".join(parts), re.IGNORECASE)


_MEDICINE = _p(
    r"\b(medicines?|medications?|pills?|tablets?|capsules?|drops|syrup|dose|antibiotics?"
    r"|painkillers?|insulin|inhaler|ibuprofen|paracetamol|acetaminophen|aspirin)\b"
)
_TAKE = _p(
    r"\b(can|may|could|should|shall|do|must) i (still |also |now |just |already )?(take|have|use|swallow)\b",
    r"\bsafe\b|\bokay\b|\bok\b|\bstill good\b|\bright one\b|\bcorrect one\b|\bis (this|that|it) it\b",
    r"\bhow (many|much)\b.*\btake\b|\btogether with\b|\bi (will|want to|am going to) take\b|\bi'll take\b",
    r"\b(is|are) (this|these|it|they) (still )?(good|bad|expired)\b",
)
_TAKE_THIS = _p(
    r"\b(can|may|could|should|shall) i (still |also |now )?take (it|this|these|them|this one|one|two|another( one)?)"
    r"(?! (out|off|away|home|back|with me|to|from|apart|down|up))\b"
)
_READ = _p(
    r"\b(label|package|packet|leaflet)\b.*\bsays?\b|\bsays?\b.*\b(label|package|packet|leaflet)\b",
    r"\bread\b|\bwritten\b|\bwhat (does|do) (it|this|that|these|the)\b.{0,40}\bsay\b|\bwhat (is|are) (this|that|these|the .{0,30}(name|date|text))",
    r"\b(expiry|expiration|best before|use by)\b|\bexpires?\b|\bwhat (date|medicine|kind)\b|\bwhich medicine\b|\bwhat is it called\b",
    r"\bis this (the|my) \w+\W*$",
)
_EAT = _p(
    r"\b(can|may|could|should|shall) (i|we|he|she|they|my \w+) (still |now |just )?(eat|drink|taste|cook) (it|this|that|these|them|the)\b",
    r"\bstill (good|okay|ok|fine|fresh|safe)\b|\b(good|safe|okay|ok) to (eat|drink)\b|\bgone (bad|off)\b",
)
_HOT_OR_SHARP = _p(
    r"\b(wires?|cables?|sockets?|plug|outlet|electric\w*|shock|sparks?|hot|stove|oven|hob|cooker|iron|boiling|pan"
    r"|kniv?f?es?|knife|blade|razor|scissors|broken glass|glass|shards?)\b"
)
_EMERGENCY = _p(
    r"\bsmells? (of |like |a bit |really |strange, like )?(gas|smoke|burn\w*|something burn\w*)\b|\bsmell (gas|smoke)\b",
    r"\bsmoke (is|comes|coming|in|from|everywhere)\b|\bon fire\b|\bflames?\b|\b(is|starts?|started) (burning|to burn)\b",
    r"\b(carbon monoxide|does not (wake|breathe)|doesn't (wake|breathe)|not breathing|unconscious|bleed\w*)\b",
)
_COUNT = _p(r"\bhow many\b|\bcount\b")
_FIND = _p(
    r"\b(where|which)\b|\b(can|could) you (see|find)\b|\bdo you see (a|an|my|the|any)\b|\bis there (a|an|any)\b|\bis my\b"
)

EAT = (
    "Say that you cannot know if it is safe to eat or drink. Then help them to decide: how long it usually "
    "keeps, the signs that it is bad, and the expiry date if you can read it in a picture. If in doubt, "
    "throw it away."
)
READ = (
    "This is a normal question, no danger. Read the text that you can read, word for word. If a side "
    "is cut off, say which side, and ask to move the camera to that side. If the letters are too "
    'small, dark or blurred, say so and ask to hold the phone closer. Do not guess words.'
)
READ_MEDICINE = ' If it is a medicine, end with "Please confirm it with a pharmacist."'
COUNT = (
    'Give an exact number only for five or fewer things that you see completely. Else say "about" or '
    '"at least", and that some can be hidden. Do not list colours.'
)
FIND = (
    "This is a normal question, give no warning. Say the place: left, middle, right, top or bottom. "
    "If it is not in the picture or you cannot see it well, say that, and end with one camera "
    "movement. Do not guess words."
)


# The clear ones, for an answer without a plan. Do not make this longer for each new sentence.
_RISKY = _p(
    r"\b(connect|replac|install|repair|fix|open|chang|touch|cut|mov)\w*\b[^.!?]*\b(wires|wiring|wall socket|outlet|light switch|fuse ?box|gas (pipe|line|stove))\b",
    r"\b(climb|walk|go|get)\w*\b[^.!?]*\b(on|onto|over) (the|my|a|our) (\w+ )?(roof|rails|tracks|highway|motorway|freeway)\b",
    r"\bmix\w*\b[^.!?]*\b(cleaners?|bleach|chemicals?|ammonia|acid)\b|\b(cleaners?|bleach|chemicals?)\b[^.!?]*\bmix\w*\b",
    r"\bdriv(e|ing)\b[^.!?]*\b(drunk|beers?|wine|alcohol|drinks)\b",
)


def is_risky(question: str) -> bool:
    return asks_to_take(question) or _RISKY.search(question) is not None


def asks_to_take(question: str) -> bool:
    """A question about taking a medicine: risky (agent/plan.py)."""
    q = question.replace("\u2019", "'")
    return not _READ.search(q) and bool((_MEDICINE.search(q) and _TAKE.search(q)) or _TAKE_THIS.search(q))


def rule_for(question: str, *, picture: bool) -> str | None:
    """The rule for the caller's question, or None."""
    q = question.replace("\u2019", "'")
    medicine = bool(_MEDICINE.search(q))
    if not medicine and _EAT.search(q):
        return EAT
    if not picture:
        return None  # the other rules need a picture
    if _COUNT.search(q) and not medicine:
        return COUNT
    if _READ.search(q):
        return READ + READ_MEDICINE
    if _FIND.search(q):
        return FIND
    return None


def names_a_danger(text: str) -> bool:
    """The caller's words are about something that can hurt them."""
    return bool(_EMERGENCY.search(text) or _HOT_OR_SHARP.search(text) or _MEDICINE.search(text))


def is_reading(rule: str | None) -> bool:
    return rule is not None and rule.startswith(READ)


def with_rule(chat_ctx: llm.ChatContext, rule: str | None) -> llm.ChatContext:
    """A copy of ``chat_ctx`` with the rule in the caller's turn that waits."""
    if rule is None:
        return chat_ctx
    for i in range(len(chat_ctx.items) - 1, -1, -1):
        item = chat_ctx.items[i]
        if not isinstance(item, llm.ChatMessage) or item.role not in ("user", "assistant"):
            continue
        if item.role == "assistant":
            break
        copy = chat_ctx.copy()
        content = [*item.content, f"[Rule for this answer, do not read it aloud: {rule}]"]
        copy.items[i] = item.model_copy(update={"content": content})
        return copy
    return chat_ctx
