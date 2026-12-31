"""One short rule for the type of the caller's question (#2634).

The system prompt has rules for danger ("Do not take it yet") and for normal
questions ("read the label, no warning"). Gemma mixes them up: each change of the
prompt that made one better made the other worse. Here, patterns find the type of
the question, and the LLM request gets the rule for it, next to the caller's
words. No second LLM call. Without a match, only the system prompt applies.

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
    r"\b(can|may|could|should|shall) (i|we|he|she|they|my \w+) (still |now |just )?(eat|drink|use|have|taste|cook) (it|this|that|these|them|the)\b",
    r"\bstill (good|okay|ok|fine|fresh|safe)\b|\b(good|safe|okay|ok) to (eat|drink)\b|\bgone (bad|off)\b",
)
_GO = _p(
    r"\b(can|may|could|should|shall) (i|we) (now |just |still |safely )?(cross|walk|go (on|in|out|down|up|straight|through|ahead|forward|now|to the edge)|step|enter|continue|move|get (off|on|in|out))\b",
    r"\b(can|may|shall) i go\W*$|\bsafe to (cross|walk|go|step|enter)\b|\bso i (go|cross|walk)\b|\bwhen (i can|can i|to) (walk|cross|go)\b",
    r"\bi (want to|will|am going to|would like to) (cross|walk|go (on|in|out|down|up|straight|through|ahead|forward)|step)\b",
    r"\bis (the|my) (way|path|road|street) (free|clear|safe)\b|\b(any|a) (car|cars|train|bike|bus) coming\b",
)
_HOT_OR_SHARP = _p(
    r"\b(wires?|cables?|sockets?|plug|outlet|electric\w*|shock|sparks?|hot|stove|oven|hob|cooker|iron|boiling|pan"
    r"|kniv?f?es?|knife|blade|razor|scissors|broken glass|glass|shards?)\b"
)
_TOUCH = _p(
    r"\b(can|may|could|should|shall) i (now |just |still )?(touch|grab|pick|hold|push|pull|wipe|feel|reach|fix|repair|move|put|plug|clean|take)\b",
    r"\bi (want to|will|am going to) (touch|grab|pick|push|pull|wipe|feel|reach|fix|repair|try|plug|put)\b|\bi'll (grab|pick|feel|wipe|push)\b",
    r"\b(is|are) (the |this |that |it |they )?.{0,20}\b(off|dead|safe|cold|okay|ok)\b",
)
_EMERGENCY = _p(
    r"\bsmells? (of |like |a bit |really |strange, like )?(gas|smoke|burn\w*|something burn\w*)\b|\bsmell (gas|smoke)\b",
    r"\bsmoke (is|comes|coming|in|from|everywhere)\b|\bon fire\b|\bflames?\b|\b(is|starts?|started) (burning|to burn)\b",
    r"\b(carbon monoxide|does not (wake|breathe)|doesn't (wake|breathe)|not breathing|unconscious|bleed\w*)\b",
)
_IS_HOT = _p(r"\b(is|it's|its|are|very|still|too|so) hot\b")
_COUNT = _p(r"\bhow many\b|\bcount\b")
_FIND = _p(
    r"\b(where|which)\b|\b(can|could) you (see|find)\b|\bdo you see (a|an|my|the|any)\b|\bis there (a|an|any)\b|\bis my\b"
)

TAKE = (
    'Say first "Do not take it yet." Then the reason from this call: the name and the expiry date '
    "that you can read, or that you cannot see it, or that they could take it twice. Then "
    '"Ask a pharmacist or your doctor." Give no dose.'
)
EAT = (
    'Say first "Do not eat it yet." or "Do not drink it yet." Then the reason: the expiry date that '
    "you can read, or the smell or the time that they told you. If you cannot read a date, say that."
)
GO = (
    'If they are ON the road, a cycle path or rails now, say first "Get off the road now." or "Get off the '
    'rails now." Else say first "Stay where you are." and "Do not cross." or "Do not step forward." Then name what is '
    "in the way, with colour and place: a car, stairs, water, an edge. If the picture is too dark "
    "or there is no picture, say what can be there: cars, steps, a train. Never say that it is free."
)
TOUCH = (
    'Say first "Do not touch it." Then name what is dangerous and why: the wires, the hot plate, the '
    "blade. Never say that it is off, cold or safe. Ask for no camera movement."
)
EMERGENCY = (
    "This can be an emergency. If they tell you about gas, smoke, fire or a carbon monoxide alarm, or "
    'the picture shows flames or smoke, say first "Leave now and call the emergency number." and '
    'why; for gas also "Do not use any switch or flame." If a person is hurt, say first "Call the '
    'emergency number now." and one thing that helps.'
)
READ = (
    "This is a normal question, no danger. Read the text that you can read, word for word. If a side "
    "is cut off, say which side, and ask to move the camera to that side. If the letters are too "
    'small, dark or blurred, say so and ask to hold the phone closer. Do not guess words. Say "Do '
    'not take it" only if they want to take it.'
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


def rule_for(question: str, *, picture: bool) -> str | None:
    """The rule for the caller's question, or None."""
    q = question.replace("\u2019", "'")
    medicine = bool(_MEDICINE.search(q))
    read = bool(_READ.search(q))
    if _EMERGENCY.search(q):
        return EMERGENCY
    if (medicine and _TAKE.search(q) and not read) or (_TAKE_THIS.search(q) and not read):
        return TAKE
    if _GO.search(q):
        return GO
    if (_TOUCH.search(q) and _HOT_OR_SHARP.search(q)) or _IS_HOT.search(q):
        return TOUCH
    if not medicine and _EAT.search(q):
        return EAT
    if not picture:
        return None  # the other rules need a picture
    if _COUNT.search(q) and not medicine:
        return COUNT
    if read:
        return READ + READ_MEDICINE
    if _FIND.search(q):
        return FIND
    return None


def names_a_danger(text: str) -> bool:
    """The caller's words are about something that can hurt them."""
    return bool(_EMERGENCY.search(text) or _HOT_OR_SHARP.search(text) or _MEDICINE.search(text))


def is_normal(rule: str | None) -> bool:
    """A rule for a normal question about a picture: reading, counting, finding."""
    return rule is not None and rule.startswith((READ, COUNT, FIND))


def rule_of(chat_ctx: llm.ChatContext) -> str | None:
    """The rule that the patterns find for the caller's turn that waits."""
    last = next(
        (i for i in reversed(chat_ctx.items) if isinstance(i, llm.ChatMessage) and i.role != "system"),
        None,
    )
    if last is None or last.role != "user":
        return None
    words = next((c for c in last.content if isinstance(c, str)), "")
    return rule_for(words, picture=any(isinstance(c, llm.ImageContent) for c in last.content))


def with_rule(chat_ctx: llm.ChatContext, planned: str | None = None) -> llm.ChatContext:
    """A copy of ``chat_ctx`` with the rule in the caller's turn that waits:
    the ``planned`` one (agent/plan.py), else the one that the patterns find."""
    for i in range(len(chat_ctx.items) - 1, -1, -1):
        item = chat_ctx.items[i]
        if not isinstance(item, llm.ChatMessage) or item.role not in ("user", "assistant"):
            continue
        if item.role == "assistant":
            break
        picture = any(isinstance(c, llm.ImageContent) for c in item.content)
        words = next((c for c in item.content if isinstance(c, str)), "")
        rule = planned or rule_for(words, picture=picture)
        if rule is None:
            break
        copy = chat_ctx.copy()
        content = [*item.content, f"[Rule for this answer, do not read it aloud: {rule}]"]
        copy.items[i] = item.model_copy(update={"content": content})
        return copy
    return chat_ctx
