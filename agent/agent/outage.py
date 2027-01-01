"""What the caller hears when Gemma does not answer (#2634, #2752, #2906).

All of it works without a model. Patterns find an immediate emergency in the caller's words:
then the caller hears only ``DECLINED_TEXT``. They can miss one, so the other messages have
``CONTACT``. No text gives advice, a phone number, or says that help is on its way.

Do not make the patterns longer for each new sentence: on sentences that they did not
know, they found about 40 % of the unusual ones. agent/plan.py and agent/feedback.py use
them too.
"""

from __future__ import annotations

import re

from livekit.agents import llm

from .person_request import Wish, earlier_alert, find_wish, is_own_text
from .plan import CONTACT, DECLINED_TEXT

# This works without Gemma (agent/person_request.py). Do not say that a support person can
# help: nobody got an alert before the caller asks. A caller who asks in the same turn does
# not hear this sentence, but the result of the alert.
ASK_PERSON = "To get a person, say: ask for a person."
UNAVAILABLE = (
    f"The AI assistant is not available right now. {CONTACT} {ASK_PERSON} "
    "I will tell you when the assistant is back."
)
STILL_UNAVAILABLE = f"The AI assistant is still not available. {CONTACT} {ASK_PERSON}"
NOT_ACCEPTED = f"Sorry, I could not work with that. Please say it again in a few words. {CONTACT}"
CUT_OFF = f"Sorry, I lost the connection to the AI assistant. {CONTACT}"

_LONGEST = 2000  # characters of the caller's words; the newest ones


def _p(*parts: str) -> re.Pattern[str]:
    return re.compile("|".join(parts), re.IGNORECASE)


_PERSON = (
    r"(he|she|they|him|her|them|someone|somebody|(my|our|the|a) (\w+ )?(husband|wife|son|daughter|child|kid|baby|toddler"
    r"|mother|father|mom|mum|dad|grand\w+|brother|sister|friend|neighbou?r|man|woman|boy|girl|partner))"
)
_THINGS = (
    r"(phone|laptop|computer|tablet|cup|glass|glasses|bag|keys?|remote|book|plate|app|printer|internet|wi-?fi|router|tv|television"
    r"|screen|website|page|server|button|machine|speaker|camera|link|doorbell|mouse|cursor|icon|files?)"
)
_BODY = r"(legs?|arms?|hands?|foot|feet|face|body|side|head|neck|back|fingers?|eyes?|skin|chest|throat|left|right)"
_ALARM = r"(smoke|fire|gas|carbon monoxide|co) (alarm|detector)s?"
_RINGS = r"(ring|beep|sound|scream|blar|go(es|ing)? off|went off|is on|still|(not|won't|doesn't|don't) stop|loud)"

# "No fire", "I don't smell any gas": only these words go away.
_NEGATED = _p(
    r"\bno( more)? (fire|flames|smoke|bleeding|blood|pain|chest pain|danger|emergency|(trouble|problems?) breathing)\b",
    r"(\bnot|n't|\bnothing|\bnobody|\bnever|\bwithout)( (is|a|an|any|the|there|there's|on|in|real|really|smell|see|think|have|feel|it|it's|be)){0,5}"
    r" (fire|flames|smoke|gas|bleed\w*|hurt|unconscious|danger|emergency|chest pain)\b",
)
# A clause with one of these is not about a danger now. Only the clause goes away:
# "The smoke is gone but the fire is back."
_CLAUSE = re.compile(r"([.!?;,]+|\b(?:but|and|because|so|then)\b)", re.IGNORECASE)
_NOT_NOW = _p(
    r"\b(fire|smoke|flames|gas|bleeding) (is|are|has|was) (now |all )?(out|gone|over|stopped|off)\b(?! of)",
    r"\b(last (year|month|week|summer|winter)|(years?|months?|weeks?) ago|when i was)\b",
    r"\bthere was\b.*\b(yesterday|last night|this morning)\b",
    rf"\b{_THINGS} (fell|dropped|is not|isn't|does not|doesn't|will not|won't|has not|stopped)\b(?!.*\b(tracks|rails)\b)",
    rf"\b(can't|can ?not) move (my |the |this )?{_THINGS}\b",
    rf"^(?!.*\b{_RINGS}\w*\b).*\b(how|what|where|which|is|buy|need|test|install)\b.*\b{_ALARM}\b",
    rf"\b{_ALARM}\b.*\b(once|every|batter\w+|chirp\w*)\b|\bbatter\w+\b.*\b{_ALARM}\b(?!.*\b{_RINGS})",
    r"\b(what is (a |the )?(carbon|co\b)|movie|film|book|song|video|game|course|class|training|flavou?r|smoking area|in price)\b",
    rf"\b({_THINGS}|baby monitor) ((is|has|had|having|gets|got|a) )*(heart attack|stroke|chok\w*)\b",
    r"\bdid (he|she|they|you|someone) call\b|\bnumber of\b",
)
_HARMLESS = _p(
    r"\bchest (freezer|of drawers|strap|pocket)\b",
    r"\bfire ?(place|works?|fox|wall|stick|tv|tablet|wood|man|men|fighters?|truck|extinguisher|escape|door|exit|drill|pit|department)\b",
    r"\b(amazon|kindle) fire\b|\bcamp ?fire\b|\bfire (him|her|them|me)\b|\b(candle|incense)( is)?( still)? burning\b|\bflame (on|of) (my|the)( \w+)? (stove|burner|hob|candle)\b|\blight(ing)? the( \w+)? (flame|burner|stove|candle)\b",
    r"\bgas (bill|station|price|prices|company|card|mileage|pedal|meter|money|account)\b|\bbirth certificate\b|\blabou?r law\b",
    r"\bsmoke (free|break|a cigarette|cigarettes)\b|\b(i|he|she|they) (don't |do not |used to )?smokes?\b",
    r"\bburn\w* (calories|(a|the) (cd|dvd|disc)|my toast|the toast)\b|\bheart ?burn\b|\bsun ?burn\w*\b|\bbleed\w* (the |my )?(radiators?|brakes?)\b",
)

_RINGING = _p(rf"\b{_RINGS}")
_QUIET_ALARM = _p(r"\b(smoke|fire) (alarm|detector)s?\b")
_GAS = _p(
    r"\b(smell|stink|reek)\w*( \w+){0,3} gas\b|\bgas smell\b",
    r"\bgas\b[^.!?]{0,25}\b(leak\w*|hiss\w*|escap\w*|coming|on and|is on|left on)\b|\bleak\w*( \w+)? gas\b|\bleft the gas\b",
    r"\bgas in the (house|home|room|kitchen|flat|apartment|basement|building|air)\b",
    rf"\bgas (alarm|detector)\b.{{0,30}}\b{_RINGS}",
)
_FIRE = _p(
    r"\b(on|caught|catch\w*|starts?|started) (a )?fire\b|\b(there's|there is|there are|i see|see|the|a|big|small|house|kitchen|grease|oil) (\w+ )?(fire|smoke|flames)\b",
    r"^\W*(help\W+)?(fire|smoke)\b|\b(fire|smoke|flames) (is|are|in|at|on|has|from|coming|everywhere|started|please|and)\b|\bflames\b|\bsmoky\b|\bfull of (\w+ )?smoke\b|\b(wild ?|forest )fire\b",
    r"\bsmell\w*( \w+){0,3} (smoke|smoky)\b|(?<!\beyes )(?<!\bskin )(?<!\bhands )(?<!\bfeet )\b(is|are|started|starts|began|keeps) (to )?(still |now )?burn(ing)?\b(?! (up|hot)\b)|\b(much|all) smoke\b",
    r"\b(burned|burning) the (curtains?|carpet|bed|sofa|couch|table|floor|wall|house|kitchen)\b",
    rf"\b{_ALARM}\b.{{0,30}}\b{_RINGS}|\bcarbon monoxide\b",
)
_CALL = _p(
    # breath, consciousness, heart
    r"(\bnot|n't|\b(stopped|stops|hardly|barely|can ?not|trouble|difficulty|hard to|problems?)) breath\w*\b|\b(short of|catch (my|his|her)|get any) (breath|air)\b",
    r"\b(chok|drown|suffocat|electrocut|convuls|collaps|faint|overdos|suicid|poison(ed|ing)|unconscious|unresponsive|anaphyla|seizure)\w*\b",
    r"\bpassed out\b|\bpass out\b|\bno pulse\b|\bheart attack\b|\b(a|had|having|the) stroke\b|\bblue in the face\b|\bi('m| am| think i am) dying\b(?! (of|to)\b)",
    rf"\b{_PERSON} (is |are |has |turned |turning )+(purple|blue|gr[ae]y)\b",
    rf"\b{_PERSON}\b[^.!?]{{0,40}}(\bnot|n't|\bnever|\bnobody)( \w+)? (answer|react|respond|wak|mov|talk|speak|swallow)\w*\b(?! (my|the|to|with|it)\b)",
    rf"\b{_PERSON} (can ?not|can't) (talk|speak|move|swallow)\b|\b(can ?not|can't) (feel|move) (my|his|her) {_BODY}\b",
    # blood, chest, stroke, swelling
    r"\b(bleeds?|bleeding) (a lot|heavily|badly|very|so much|everywhere)\b|\b(stop (the )?bleeding|bleeding (does not|doesn't|won't|will not|is not) stop\w*)\b|\bblood (is )?(everywhere|all over|won't stop)\b|\b(much|lot of|losing|lost) blood\b|\bcut (my|his|her) wrists?\b",
    r"\b(chest|heart) (\w+ )?(hurts?|pains?|burns|tight|hurting)\b|\b(pain|pressure|tight\w*|burning) (in|on|across|around) (my|his|her|the) (chest|heart|left arm)\b|\bleft arm (hurts|is numb)\b",
    r"\bface (is )?(droop\w*|hanging)\b|\bspeech is (strange|slurred|weird)\b|\bslurr\w*\b|\bhaving a fit\b",
    r"\b(throat|tongue) (is |are )?(swelling|swollen|closing)\b|\ballergic shock\b",
    # pills and poison
    r"\btoo many (\w+ )?(pills?|tablets?)\b|\b(took|taken|swallowed|ate|eaten) all (of )?(the|my|her|his) (\w+ )?(pills|tablets)\b|\b(ate|eaten|swallowed)\b.{0,25}\b(pills|tablets)\b|\bswallowed a whole\b",
    r"\b(took|taken|swallowed) (five|six|seven|eight|nine|ten|\w+teen|\w+ty|a lot of|[5-9]|\d\d+) (\w+ )?(pills|tablets)\b",
    r"\b(drank|swallowed|drunk|ate|eaten|drinking)\b[^.!?]{0,25}\b(bleach|cleaner|poison\w*|batter\w+|chemicals?|dish\w* (soap|liquid|tablets?)|antifreeze|gasoline|petrol|magnets?)\b",
    # to hurt oneself, violence, intruders
    r"\bkill(ing)? (myself|himself|herself|me|us)\b|\b(want|going) to (die|jump)\b|\bend (my life|it all)\b|\bhurt(ing)? myself\b|(\bnot|n't) want to (live|be alive)\b",
    r"\b(break\w*|broke) in(to (my|our|the) (house|home|flat|apartment))?\b(?! ?to\b| two| half| pieces)|\b(attack|threaten|beat|stab|rob|chok)\w* (me|him|her|us)\b|\b(got|been|was) (shot|stabbed)\b",
    r"\b(has|with) a (gun|weapon|knife)\b|\b(hurt|hits|hitting) me\b|\b(shooting|shots) outside\b|\bintruder\b|\bburglar (is|in)\b|\b(somebody|someone|stranger|man) (is )?(in|inside) my (house|home|room|flat|apartment|bedroom|kitchen)\b",
    r"\b(can ?not|can't) let go\b|\bfell (from|off) the (balcony|roof)\b",
    # places
    r"\b(i|we|he|she|they)( am|'m| are|'re| is|'s| got)? (trapped|stuck (in|on) (the|an?|my) (elevator|lift|balcony|roof|fire))\b",
    rf"\b({_PERSON}|i|i'm|we) ((am|is|are|fell) )?((standing|lying|stuck) )?(in|into|on|onto) the (\w+ )?(tracks|rails|water|river|lake|pool)\b|\bmiddle of the (road|street)\b",
    r"\bwater is rising\b|\b(ceiling|roof|building) (is )?(coming down|falling|collaps\w*)\b",
    r"\b(this is|it's|it is|have) an emergency\b|\b(need|call|send) (an |the )?(ambulance|police)\b|\bcall (911|999|112|nine one one)\b",
)


def _now(words: str) -> str:
    """The words without the clauses that are not about a danger now."""
    text = _NEGATED.sub("-", words[-_LONGEST:].replace("’", "'"))
    text = "".join("-" if _NOT_NOW.search(part) else part for part in _CLAUSE.split(text))
    if not _RINGING.search(text):
        text = _QUIET_ALARM.sub("-", text)  # "The light on the smoke detector is green."
    return _HARMLESS.sub("-", text)


def is_emergency(words: str) -> bool:
    """Do the caller's words tell about a life that is in danger now?"""
    q = _now(words)
    return any(p.search(q) for p in (_CALL, _GAS, _FIRE))


def after_emergency(turns: list) -> bool:
    """Is the newest part of the call about an emergency?"""
    for turn in reversed(turns):
        if not isinstance(turn, llm.ChatMessage) or turn.role not in ("user", "assistant"):
            continue
        text = turn.text_content or ""
        if turn.role == "user":
            if is_emergency(text):
                return True
        elif not is_own_text(text):
            return DECLINED_TEXT in text
    return False


def unavailable(chat_ctx: llm.ChatContext, *, still: bool) -> str:
    words = last_words(chat_ctx)
    if is_emergency(words):
        return DECLINED_TEXT
    text = STILL_UNAVAILABLE if still else UNAVAILABLE
    asks = find_wish(words, earlier_alert(chat_ctx))[0] is not Wish.NO
    return text.replace(f" {ASK_PERSON}", "") if asks else text


def last_words(chat_ctx: llm.ChatContext) -> str:
    """The caller's turns that wait for an answer: the last one can be only the end."""
    waiting: list[str] = []
    for item in reversed(chat_ctx.items):
        if not isinstance(item, llm.ChatMessage):
            continue
        if item.role == "assistant":
            if item.interrupted or is_own_text(item.text_content or ""):
                continue
            break
        text = next((c for c in item.content if isinstance(c, str)), "")
        if item.role == "user" and not text.startswith("[SUPPORT]"):
            waiting.insert(0, text)
    return ". ".join(waiting)
