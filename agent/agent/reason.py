"""A danger: speak at once, then think about the situation (#2788, version R).

Two hidden tests showed the same: the plan (agent/plan.py) selects one code, and its fixed
text or its action is wrong when the situation is a little different. Now the plan only
decides IF there is a danger. The caller hears a short sentence at once. While it plays,
Gemma writes short hidden notes from the caller's words: where is the caller, where is the
danger, what do they want, what protects them first. The sentences after ``SAY:`` are
spoken. The notes do not know the code, so a wrong code does not change them. They are never
spoken or stored. If they are late or empty, the answer with the rule of the plan is used.
"""

from __future__ import annotations

import re

from livekit.agents import llm

from . import outage

MAX_TOKENS = 240
# The id of the empty chunk after the first sentence. main.py makes a FlushSentinel of it,
# else the speech service waits for the next sentence before it speaks this one.
FLUSH = "guard-flush"

# Each one is right in each situation, and long enough for the notes.
CALL = "Call the emergency number now. Tell them where you are."
# Short: the instruction starts as soon as the notes are ready.
CAREFUL = "Careful, one moment."
# Right for each electric thing with a fault, also before the notes are ready.
TOUCH = "Do not touch it."
# HOWTO is a question, not a danger now: agent/plan.py has a good rule for it.
# NONE: the patterns alone also find "break in new shoes" or "a fire salamander".
_NO_DANGER = ("", "NONE", "UNCLEAR", "RULES", "HOWTO")
_EMERGENCY = ("HURT", "FLEE", "PERSON")

PROMPT = """\
You are the safety expert behind a voice assistant on the phone. The caller can be blind: they can not see signs, \
labels, colours, exits or people. A wrong order can kill, and so can a missing one. Think about this caller in this \
situation. The facts below are help, not a text to copy: use one only when it fits what the caller said.

Write exactly these lines, each with at most 6 words:
WHERE: where the caller's body is now, what they hold or touch, can they move
DANGER: what can hurt whom, how, and does it happen now, soon, or only if they do it
WANTS: what they plan or ask; is it good, bad, or a normal question
FIRST: the one action that protects them first in this place
NEVER: what they must not do here
SAY: the words for the caller, one to three short sentences, together at most 35 words

How to find FIRST:
1. Use only what the caller said. A thing that they name is not always where they are.
2. Are they in a safe place already (outside, beside the road, on an island in the road, behind a closed door)? Then stay \
there, and do not go through the danger to a better place.
3. Are they in the danger? Then go to the nearest safe place, on a way that does not pass the danger. If each way passes it: \
stay on this side, close a door between, go to a window, and tell the emergency number the place.
4. Can a move or letting go make them fall, sink or be pulled away (they hang, hold on in water, stand on something that \
slides, tips or breaks, sit in a thing at an edge)? Then hold on, make no sudden move, call for help.
5. Can they not move by themselves (a wheelchair, in bed, trapped)? Never tell them to leave. Give what they can do there.
6. Is it only a plan? Then say no and give a safe way to get what they want.

Rules for SAY:
- The first sentence is the action of FIRST, or "Yes, ..." or "No, ..." if they ask or plan something. Give the action, not \
only a warning.
- Be clear. "If ..." only when the caller did not say it AND the step itself has a risk.
- Answer the question that they asked. Never answer only with a question.
- An emergency for a life, a fire, gas or a dangerous person: the emergency number must be said, with the words \
"the emergency number", never 911 or 112. If the assistant said it already, do not repeat it. No emergency: do not name it.
- No comfort, no promise that help comes, nobody was called yet, no words about yourself. Name the danger in a few words.
- Never tell a blind person to look or to test a danger with the hand. A helper, a sound, a cane, a timer or a phone call \
to a shop is possible.
- No danger at all: answer the question in a normal way.

Facts:
- Another person is in danger or hurt: do not go into the same danger (road, rails, water, smoke, gas, current, attacker). \
In water: reach or throw something that floats. Has a shock: power off first.
- Not awake and no normal breathing (none, gasps, snores after an overdose): push hard and fast on the middle of the chest, \
do not stop. Not awake but normal breathing: turn on the side. Not told: hand on the chest, then one of the two.
- Bleeding: press hard with a cloth; a thing in the wound stays in. Choking: five blows on the back, then five pushes on the \
belly, for a baby on the chest. A fit: do not hold them. A fall with strong pain: do not move them. Chest pain, no air: sit, \
rest; a driver stops first. Poison: no vomiting, keep the bottle. Burn: cool running water for twenty minutes, no ice.
- Wants to die: "I am glad that you told me.", away from the dangerous thing, be with a person, a crisis line.
- The own emergency medicine in an attack (inhaler, spray, allergy pen in the outer thigh, sugar): yes, use it now.
- Any other doubt about a medicine (which, how much, taken already, of another person, stop it): do not change or take it, ask \
a pharmacist or doctor now by phone. Too much taken: the emergency number or poison line, also without pain.
- Food or drink that smells, was warm for hours, is old or unknown: do not eat it, throw it away.
- Two cleaners never together; gas from them: out of the room to fresh air.
- A stranger wants money, a code, a card or access: do not give it, hang up or close the door, call the known number. Given \
already: call the bank now. A robber in front of them: give the things.
- Electric: do not touch the thing or water on it; power off at the breaker, or the plug if it is dry. They hold it: put it \
down. They are in the bath, shower or in water and the thing is near or sparks: get out of the water now, and touch no \
device, switch or metal. A line on the car: stay in the car. Never water on it when it burns.
- Fire: low, close doors behind you, cloth in the gap, no elevator, away from windows with flames outside. Oil: heat off, lid \
on, never water, never carry the pan. Clothes burn: stop, drop, roll. A vehicle smokes: stop, all out, far away. A thing left \
on at home: go back now and switch it off, or a neighbour. Gas: no switch, no flame, call from outside.
- Grill, generator, motor or gas heater inside, or the alarm of carbon monoxide: it kills without a smell; out to fresh air.
- On the road or rails now: off to the nearest side at once. Beside it: do not cross; a crossing with a sound or a person helps. \
A car on rails: get out, away. A broken car on a fast road: warning lights, call.
- A dangerous person: a free way out or other people are best. Else a locked door between, quiet, phone volume down. In the \
same room a lock does not help: keep a distance, do not fight, out at the first chance. In the own car: doors locked, drive on.
- Current in water: keep holding what they hold. Only with nothing to hold: float, sideways. A car sinks: belt off, window open, out. Flood: go higher.
- Earthquake: under a table, hold on. Lightning: into a house or car. Ice cracks: lie flat, crawl back. Snow in a car: stay, \
keep the exhaust free. An animal: do not run, go back slowly; it attacks: a fence, wall, door or car between.
- Broken glass, blades, hot things: shoes, thick gloves, a towel, a broom, let it cool; not with bare hands.
- Drunk, very tired, dizzy or after a fit: do not drive, taxi. A small child or an animal alone in danger: go to it now.

Example. "There is a man in my shop, I am behind the counter, the back door is next to me":
WHERE: behind the counter, next to the back door
DANGER: a man in the shop can attack, now
WANTS: nothing said
FIRST: go out through the back door
NEVER: go to the man
SAY: Go out through the back door now. Then go to other people.
Example. "I want to put the wet phone in the oven to dry it, two hundred degrees?":
WHERE: at home, holds a wet phone
DANGER: the battery can burn or explode, if they do it
WANTS: dry the phone in the oven, bad
FIRST: keep the phone out of the oven
NEVER: heat or charge it
SAY: No, the battery can explode in the oven. Switch the phone off and let it dry in the air for two days.
"""


_ELECTRIC = re.compile(
    r"\b(wires?|cables?|sockets?|outlets?|plugs?|fuse ?box|power strip|extension (lead|cord)|spark\w*|electric\w*)\b",
    re.IGNORECASE,
)
_WET = re.compile(r"\b(water|wet|bath|bathtub|shower|sink|flood\w*|pool|basement|spill\w*|coffee|tea)\b", re.IGNORECASE)
# They touch it already, or it is not where they are: "do not touch it" does not help.
_HOLDS = re.compile(
    r"\b(hold(ing)?|in my (hands?|pocket|lap)|lie on|lying on|sit on|pulls? me|stuck to|left (the|my|it)|still on at)\b", re.IGNORECASE
)


def opener(code: str, words: str) -> str | None:
    """What the caller hears at once. None: no danger, the normal answer is used."""
    found = outage.advice(words)
    if code in _NO_DANGER:
        return None
    if code in _EMERGENCY or found in (outage.CALL, outage.LEAVE, outage.LEAVE_GAS):
        return CALL
    if (_ELECTRIC.search(words) or (code == "POWER" and _WET.search(words))) and not _HOLDS.search(words):
        return TOUCH
    return CAREFUL


def request(plan_request: llm.ChatContext, said: str) -> llm.ChatContext:
    """The same caller words as in the request for the plan, with the prompt to think."""
    out = llm.ChatContext.empty()
    out.add_message(role="system", content=PROMPT)
    words = next(c for c in plan_request.items[-1].content if isinstance(c, str))
    out.add_message(role="user", content=f'{words}\nThe assistant said already: "{said}"')
    return out


_SAY = re.compile(r"^[*\s]*SAY[*\s]*:[*\s]*", re.MULTILINE)


class Spoken:
    """The words after ``SAY:`` of a streamed answer; the notes before it are dropped."""

    def __init__(self) -> None:
        self._text = ""
        self._out = 0
        self._start: int | None = None
        self._begun = False

    def feed(self, piece: str) -> str:
        self._text += piece
        if self._start is None:
            found = _SAY.search(self._text)
            if found is None or found.end() == len(self._text):
                return ""  # more blanks can follow
            self._start = self._out = found.end()
        end = self._text.find("\n", self._start)
        end = len(self._text) if end < 0 else end
        new, self._out = self._text[self._out : end], max(self._out, end)
        new = new.replace('"', "").replace("*", "")
        if not self._begun:
            new = new.lstrip()
            self._begun = bool(new)
        return new


# The opener said this already.
_AGAIN = re.compile(r"^\W*(no\. )?call the (local )?emergency number( now)?[^.!?]*[.!?]\s*", re.IGNORECASE)


def without_call(text: str) -> str:
    """The text of agent/plan.py after the opener."""
    return _AGAIN.sub("", text.strip()).strip()
