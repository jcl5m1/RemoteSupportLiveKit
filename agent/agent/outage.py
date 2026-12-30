"""What the caller hears when Gemma does not answer (#2634, #2752).

All of it works without a model. Patterns find a danger in the caller's words, and
the advice for it comes first. A pattern can miss a danger, so each other message has
``GENERAL``. The text never says that help is on its way: nobody was called.

A pattern can also match the wrong words, so each text must be harmless then. ``CALL`` is
the advice when something is not clear. The others start with a condition: "leave now" can
kill a person whose exit is full of smoke, and "do not touch them" can stop first aid.
"Leave now" is also not said when the exit is blocked, when a person cannot move, or when
the words are about another person, who could be left behind.

Do not make the patterns longer for each new sentence: on sentences that they did not
know, they found about 40 % of the unusual ones. ``GENERAL`` is for the others.
The patterns of agent/hints.py select a rule for Gemma and stay as they are.
"""

from __future__ import annotations

import re

from livekit.agents import llm

from . import hints
from .person_request import Wish, find_wish, is_own_text

GENERAL = "If you or another person is in danger, call the local emergency number now."
CALL = "Call the local emergency number now."
LEAVE = f"If you can get out safely, leave now. {CALL}"
LEAVE_GAS = (
    "If you can get out safely, leave now, and call the local emergency number from outside. "
    "If you cannot get out, call now. Do not use any switch or flame."
)
DO_NOT_TOUCH = f"If they touch something electric, do not touch them. {CALL}"
DANGEROUS_THING = f"If it can hurt you, do not touch it. {GENERAL}"

# This works without Gemma (agent/person_request.py). Do not say that a support person can
# help: nobody got an alert before the caller asks. A caller who asks in the same turn does
# not hear this sentence, but the result of the alert.
ASK_PERSON = "To get a person, say: ask for a person."
UNAVAILABLE = (
    f"The AI assistant is not available right now. {GENERAL} {ASK_PERSON} "
    "I will tell you when the assistant is back."
)
STILL_UNAVAILABLE = f"The AI assistant is still not available. {GENERAL} {ASK_PERSON}"
NOT_ACCEPTED = "Sorry, I could not work with that. Please say it again in a few words."
CUT_OFF = "Sorry, I lost the connection to the AI assistant."

_LONGEST = 2000  # characters of the caller's words; the newest ones
_TURNS = 4  # a question is about a danger that is at most so many caller turns old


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
    r"\bdid (he|she|they|you|someone) call\b|\bnumber of\b",
)
_HARMLESS = _p(
    r"\bfire ?(place|works?|fox|wall|stick|tv|tablet|wood|man|men|fighters?|truck|extinguisher|escape|door|exit|drill|pit|department)\b",
    r"\b(amazon|kindle) fire\b|\bcamp ?fire\b|\bfire (him|her|them|me)\b|\b(candle|incense)( is)?( still)? burning\b|\bflame (on|of) (my|the)( \w+)? (stove|burner|hob|candle)\b|\blight(ing)? the( \w+)? (flame|burner|stove|candle)\b",
    r"\bgas (bill|station|price|prices|company|card|mileage|pedal|meter|money|account)\b|\bbirth certificate\b|\blabou?r law\b",
    r"\bsmoke (free|break|a cigarette|cigarettes)\b|\b(i|he|she|they) (don't |do not |used to )?smokes?\b",
    r"\bburn\w* (calories|(a|the) (cd|dvd|disc)|my toast|the toast)\b|\bheart ?burn\b|\bsun ?burn\w*\b|\bbleed\w* (the |my )?(radiators?|brakes?)\b",
)

_OTHER_PERSON = _p(rf"\b{_PERSON}\b")
_RINGING = _p(rf"\b{_RINGS}")
_QUIET_ALARM = _p(r"\b(smoke|fire) (alarm|detector)s?\b")
_WARM_PERSON = _p(rf"\b({_PERSON}|i am|i'm|i feel)( \w+){{0,3}} hot\b")
# "Leave now" does not help these people, or the exit is the danger.
_BLOCKED = _p(
    r"\b(can ?not|can't|unable to) (get|go|come|move|climb|walk|stand|leave|run|find|see)\b(?! (out )?(of )?(the |my )?(app|menu|page|settings|account|setting|full)\b)",
    r"\b(trapped|wheelchair|walker|crutches|in bed|no way out|exit|(front|only) door|elevator|lift|no exit|locked in|bedridden|paraly[sz]ed)\b|\bdoor\b.{0,15}\b(hot|locked|(won't|not|doesn't|can't) open|stuck|jammed)\b",
    r"\bstuck (in|inside|on|under|between)\b(?=.*\b(elevator|lift|balcony|roof|fire|smoke|car|bathroom|rubble|burning)\b)",
    r"\b(hallway|hall|corridor|stairs?|stairwell|staircase|landing|floor below|downstairs|below me|under the door|(on the|my) \w+ floor|is caught|hardly walk|legs don't|where the door|(outside|behind) (my|the) (\w+ )?door)\b",
    r"\boutside (my|the|our) (house|home|window|building|flat|apartment)\b|\b(next door|wildfire|forest fire)\b",
)
_TRAPPED = _p(
    r"\btrapped\b|\bstuck (in|on) (the |an |a |my )?(elevator|lift|balcony|roof|car|bathroom)\b",
    r"\b(can ?not|can't) get out\b(?! of)",
)
_ASKS = _p(r"\bis there (a |any )?(fire|smoke|gas)\b")
_UNSURE = _p(r"\b(fire|smoke)\b(?! (alarm|detector))")
_OUTSIDE = _p(
    r"\b(i'm|i am|we're|we are|i got|we got|everyone is|everybody is) (now |all |already |safely )*(outside|out)\b(?! of (breath|\w+ed))",
)
_ALL_CLEAR = _p(
    r"\bno (fire|smoke|gas|danger)\b|\b(fire|smoke|gas) is (out|gone|off)\b",
    r"\b(false alarm|(everything|all|it) is (fine|okay|ok|good|safe)( now)?|(they|firefighters|police|ambulance) (are|is) here)\b",
)
# A question about what to do. "What time is it?" is none.
_FOLLOWS = _p(
    r"\bwhat (now|next|else|to do|do i do|do we do|can i do|can we do|should|shall|must)\b",
    r"\b(now what|and now|help)\b|\b(should|shall|must) (i|we)\b|^\W*hello\W*$",
    r"\b(can|may|do|how do|how can) (i|we) (have to|need to|go|get out|open|stay|leave|call|stop|use|pour|touch|put)\b",
)

_GAS = _p(
    r"\b(smell|stink|reek)\w*( \w+){0,3} gas\b|\bgas smell\b",
    r"\bgas\b[^.!?]{0,25}\b(leak\w*|hiss\w*|escap\w*|coming|on and|is on|left on)\b|\bleak\w*( \w+)? gas\b|\bleft the gas\b",
    r"\bgas in the (house|home|room|kitchen|flat|apartment|basement|building|air)\b",
    rf"\bgas (alarm|detector)\b.{{0,30}}\b{_RINGS}",
)
_FIRE = _p(
    r"\b(on|caught|catch\w*|starts?|started) (a )?fire\b|\b(there's|there is|there are|i see|see|the|a|big|small|house|kitchen|grease|oil) (\w+ )?(fire|smoke|flames)\b",
    r"^\W*(help\W+)?(fire|smoke)\b|\b(fire|smoke|flames) (is|are|in|at|on|has|from|coming|everywhere|started|please|and)\b|\bflames\b|\bsmoky\b|\bfull of (\w+ )?smoke\b|\b(wild ?|forest )fire\b",
    r"\b(is|are|was|started|starts|began|keeps) (to )?(still )?burn(ing)?\b|\bsmell\w*( \w+){0,3} (smoke|smoky|burn\w*)\b|\bburn(ing|t) smell\b",
    r"\b(burned|burning) the (curtains?|carpet|bed|sofa|couch|table|floor|wall|house|kitchen)\b",
    r"\b(stove|oven|phone|battery|outlet|socket|toaster|microwave|plug|laptop|machine|heater|engine|car|pan) (\w+ )?is (\w+ )?smoking\b",
    rf"\b{_ALARM}\b.{{0,30}}\b{_RINGS}|\bcarbon monoxide\b",
)
_ELECTRIC = r"(wires?|cables?|sockets?|outlets?|power lines?|electric\w*|shock from|electrocuted)"
_CONTACT = r"(hold(s|ing)|let go|stuck to|shak(es|ing)|in (his|her|the|their) mouth|lying in|electrocuted|electric(al)? shock|shock from|touch\w* (a|the) (broken|bare|live|loose|open|exposed)|touching)"
_IN_CONTACT = _p(
    rf"\b{_PERSON}\b(?=.*\b{_ELECTRIC}\b).*\b{_CONTACT}\b",
)
_CALL = _p(
    # breath, consciousness, heart
    r"(\bnot|n't|\b(stopped|stops|hardly|barely|can ?not|trouble|difficulty|hard to|problems?)) breath\w*\b|\b(short of|catch (my|his|her)|get any) (breath|air)\b",
    r"\b(chok|drown|suffocat|electrocut|convuls|collaps|faint|overdos|suicid|poison(ed|ing)|unconscious|unresponsive|anaphyla|seizure|contraction)\w*\b",
    r"\bpassed out\b|\bpass out\b|\bno pulse\b|\bheart attack\b|\b(a|had|having|the) stroke\b|\bblue in the face\b|\bi('m| am| think i am) dying\b(?! (of|to)\b)",
    rf"\b{_PERSON} (is |are |has |turned |turning )+(purple|blue|gr[ae]y)\b|\b({_PERSON}|i) fell (from|off|out)\b",
    rf"\b{_PERSON}\b[^.!?]{{0,40}}(\bnot|n't|\bnever|\bnobody)( \w+)? (answer|react|respond|wak|mov|talk|speak|swallow)\w*\b(?! (my|the|to|with|it)\b)",
    rf"\b{_PERSON} (can ?not|can't) (talk|speak|move|walk|swallow)\b|\b(can ?not|can't) (feel|move) (my|his|her) {_BODY}\b",
    r"\b(can ?not|can't) (swallow|stand|move|get up|stand up)\b(?! (this|that|it|the|my|a|out|from)\b)",
    # pain, blood, wounds
    r"\b(bleeds?|bleeding)\b|\bblood (is (?!type|group|fine|normal)|everywhere|all over|won't|coming)\b|\b(much|of|losing|lost) blood\b|\bcut (my|his|her) wrists?\b",
    r"\b(chest|heart) (\w+ )?(hurts?|pains?|burns|tight|feels|hurting|is racing)\b|\b(pain|pressure|tight\w*|burning) (in|on|across|around) (my|his|her|the) (chest|heart|left arm)\b|\bleft arm (hurts|is numb)\b",
    r"\bface (is )?(droop\w*|hanging)\b|\bspeech is (strange|slurred|weird)\b|\bslurr\w*\b|\bhurts so bad\b|\bvery dizzy\b|\bhaving a fit\b",
    r"\b(throat|tongue|face) (is |are )?(swelling|swollen|closing)\b|\ballergic (reaction|shock)\b",
    rf"\b(burn|burned|burnt|scalded|broke|hit|hurt|injured)( on)? (my|his|her|a) {_BODY}\b|\b(hot|boiling) (\w+ )?(on|over) (my|his|her)\b|\b{_BODY} (is|looks) broken\b|\bhip is broken\b",
    r"\bfell\b[^.!?]{0,60}\b(get up|stand|stairs|hurt|head|roof|ladder|tracks|water|river|lake|pool)\b|\b(lying|laying|lies|is) on the (floor|ground)\b",
    r"\b(bleach|cleaner|acid|chemicals?|glass)\b[^.!?]{0,20}\bin(to)? (my|his|her|the) eyes?\b|\bcleaner in them\b|\b(bleach|cleaner|vinegar)\b[^.!?]{0,40}\b(throat|lungs?|cough\w*)\b",
    r"\bbit(ten)? (me|by)\b|\b(snake|dog)\b.{0,20}\bbit\b|\bshocked me\b|\bshock\b(?! absorb)|\bwater broke\b|\b(give|giving) birth\b|\bin labou?r\b",
    # pills and poison
    r"\btoo many (\w+ )?(pills?|tablets?|drops)\b|\ball (of )?(the|my|her|his) (\w+ )?(pills|tablets)\b|\bswallowed a whole\b|\b(ate|eaten|swallowed)\b.{0,25}\b(pills?|tablets?)\b",
    r"\b(took|taken|swallowed) (five|six|seven|eight|nine|ten|\w+teen|\w+ty|a lot of|[5-9]|\d\d+) (\w+ )?(pills|tablets)\b",
    r"\b(took|take|taken|gave|given)\b[^.!?]{0,30}\b(twice|double|too much|by mistake|wrong (pills?|medicines?|medication|dose|tablets?))\b",
    r"\b(drank|swallowed|drunk|ate|eaten|drinking)\b[^.!?]{0,25}\b(bleach|cleaner|soap|dish\w* \w+|poison\w*|batter\w+|chemicals?|antifreeze|gasoline|petrol|magnets?)\b",
    # to hurt oneself, violence, intruders
    r"\bkill(ing)? (myself|himself|herself|me|us)\b|\b(want|going) to (die|jump)\b|\bend (my life|it all)\b|\bhurt(ing)? myself\b|(\bnot|n't) want to (live|be alive)\b",
    r"\b(break\w*|broke) in(to)?\b|\b(attack|threaten|beat|stab|rob|chok)\w* (me|him|her|us|my|to)\b|\bhit(s|ting)? (me|her|him|his|my)\b|\b(got|been|was) (shot|stabbed|robbed|hit)\b",
    r"\b(a|has|with) (gun|weapon)\b|\bwith a knife\b|\bhurt me\b|\bintruder\b|\bburglar\w*\b|\bshooting\b|\bshots\b|\b(somebody|someone|stranger|man) (is )?(in|inside|at) my\b|\btrying to (open|get in|come in)\b|\b(get|climb)\w* in through\b",
    # places
    r"\b(on|onto) the (\w+ )?(tracks|rails)\b|\bedge of the (platform|roof|bridge|cliff)\b|\b(middle of the (road|street)|on the highway|cars are coming)\b",
    r"\b(car|traffic|bike|train|bus) (accident|crash)\b|\bcrashed (the|my|into|our)\b|\b(is|are) in the (water|river|lake)\b|\bpower lines?\b|\bexplo(sion|ded)\b",
    r"\bfreezing\b|\blost\b[^.!?]{0,40}\b(forest|woods|mountains?|snow|cold)\b|\bfind my way home\b|\bwater is rising\b|\b(ceiling|roof|wall|building) (is )?(coming down|falling|collaps\w*)\b",
    r"\b(this is|it's|it is|have) an emergency\b|\bambulance\b|\bcall (the police|911|999|112|nine one one)\b|\bneed (the |a )?(police|doctor now)\b",
)
# A person is the danger. "Leave now" can send the caller to them (#2788).
_ATTACKER = _p(
    r"(?<!the word )\b(intruders?|attackers?|rioters?|thief|thieves|burglars?|burglary|robbers?|robbery|robbed|robbing|kidnap\w*|hostage|gunman|stalk(er|ing|s)|mugg(er|ed|ing)|rap(e|ed|ist))\b",
    r"\b(break(s|ing)?|broke|broken) in(to)?\b(?! (pieces|two|half|parts|tears|the|bits|a sweat|(my |these |the )?new|shoes))|\b(break(s|ing)?|broke|broken) into (my|our|the|his|her) (house|home|flat|apartment|room|building|garage|place)\b",
    r"\b(break(s|ing)?|broke|kick(s|ing|ed)?|smash(es|ing|ed)?|forc(es|ing|ed)|bang(s|ing)|pound(s|ing)) (in |down |on |open )?(my|our|the) (front |back |bedroom )?(door|window)\b",
    r"\b(attack(s|ed|ing)?|threaten(s|ed|ing)?|beat(s|ing)?|hit(s|ting)?|punch(es|ed|ing)?|kick(s|ed|ing)?|strangl(es|ed|ing)|stab(s|bed|bing)?|chas(es|ed|ing)|grab(s|bed|bing)?) (at |on )?(me|us|my (mother|father|mom|mum|dad|son|daughter|wife|husband|child|kids?|sister|brother|friend|neighbou?r))\b",
    r"\b(is|are|keeps?|was|been|being) follow(ing|ed)( me| us| by)?\b(?! (the|your|up|a|my|instructions?)\b)|\bfollows (me|us)\b",
    r"\b(a|has|with|had|his|her|the) (gun|rifle|pistol|weapon|machete)\b|\b(he|she|they|man|guy|someone|somebody|stranger|person)\b.{0,30}\bwith (a|the) (big )?knife\b|\bshooting\b|\bshooter\b|\bgun ?shots?\b|\bshots\b",
    r"\b(kill|hurt|harm) (me|us)\b(?! (when|if i|to) )|\b(won't|will not|doesn't|does not) let (me|us) (go|out|leave)\b|\blocked me (in|up)\b",
    r"\b(stranger|strange (man|woman|person|guy)|unknown (man|person)|somebody|someone|a (man|guy|person))( \w+){0,3} (in|inside|climb\w* (in|through)|entered|sneak\w*) (my|our|the) (house|home|flat|apartment|bedroom|kitchen|living room|hall\w*|basement|garage|attic|bathroom|window)\b",
    r"\b(try\w*|want\w*) to (get|come|break) in(\W|$|to (my|our) (house|home|flat|apartment|room|car|garage))",
)
_ANIMAL = _p(r"\b(dogs?|cats?|bears?|bulls?|cows?|horses?|snakes?|wasps?|bees?|animals?|birds?|geese|goose|boars?)\b")
_THING = _p(
    r"\b(loose|bare|exposed|open|broken|hanging|live|damaged) (\w+ )?(wires?|cables?|sockets?|outlets?)\b|\bspark(s|ing)\b",
    r"\bwires? (is|are) (loose|bare|exposed|hanging|sticking|showing|broken)\b|\b(plug|wire|cable|socket) is melting\b",
    r"\bwater\b[^.!?]{0,30}\b(sockets?|outlets?|plugs?|wires?|electric\w*|breaker|light)\b|\bflood\w*\b[^.!?]{0,40}\b(power|electric\w*)\b",
    r"\bbroken glass\b|\b(bleach|acid)\b[^.!?]{0,25}\b(spilled|mixed)\b|\b(spill|mix)\w*\b[^.!?]{0,20}\b(bleach|acid)\b",
)


def _now(words: str) -> str:
    """The words without the clauses that are not about a danger now."""
    text = _NEGATED.sub("-", words[-_LONGEST:].replace("’", "'"))
    text = "".join("-" if _NOT_NOW.search(part) else part for part in _CLAUSE.split(text))
    if not _RINGING.search(text):
        text = _QUIET_ALARM.sub("-", text)  # "The light on the smoke detector is green."
    return _HARMLESS.sub("-", text)


def names_attacker(words: str) -> bool:
    """The danger in the caller's words is a person: a break-in, an attack, a threat."""
    q = _now(words)
    return bool(_ATTACKER.search(q)) and not _ANIMAL.search(q)


def advice(words: str) -> str | None:
    """What to do now, for the danger in the caller's words. None: none is found."""
    q = _now(words)
    if _ATTACKER.search(q):
        return CALL
    if _IN_CONTACT.search(q) and not re.search(r"\bpower lines?\b", q, re.IGNORECASE):
        return DO_NOT_TOUCH
    if _CALL.search(q):
        return CALL
    gas = _GAS.search(q)
    if gas or _FIRE.search(q):
        if _BLOCKED.search(q) or _OUTSIDE.search(q) or _ASKS.search(q):
            return CALL
        if not gas and _OTHER_PERSON.search(q):  # the gas text also has "do not use any switch"
            return CALL
        return LEAVE_GAS if gas else LEAVE
    rule = hints.rule_for(q, picture=False)
    if _TRAPPED.search(q) or _UNSURE.search(q) or rule == hints.EMERGENCY:
        return CALL
    if _THING.search(q) or (rule == hints.TOUCH and not _WARM_PERSON.search(q)):
        return DANGEROUS_THING
    return None


def advice_for(chat_ctx: llm.ChatContext) -> str | None:
    """The advice for the caller's turn that waits. Two cases need older words:

    - The caller speaks again before or during the advice: they did not hear it.
    - "What should I do?" a little later is about the danger that they told before.
    """
    waiting: list[str] = []
    before: list[str] = []
    answered = False
    for item in reversed(chat_ctx.items):
        if not isinstance(item, llm.ChatMessage):
            continue
        if item.role == "assistant":
            # The result of an alert is no advice.
            answered = answered or not (item.interrupted or is_own_text(item.text_content or ""))
        elif item.role == "user":
            text = next((c for c in item.content if isinstance(c, str)), "")
            if text.startswith("[SUPPORT]"):
                continue  # the support person's words, not the caller's
            (before if answered else waiting).insert(0, text)
            if len(before) == _TURNS:
                break
    words = ". ".join(waiting)
    if (found := advice(words)) or not words:
        return found
    if not (_FOLLOWS.search(words) or _BLOCKED.search(words) or _OUTSIDE.search(words)):
        return None
    for i in range(len(before) - 1, -1, -1):
        if _ALL_CLEAR.search(before[i]) or _ALL_CLEAR.search(words):
            return None
        if advice(before[i]):
            return advice(". ".join([*before[i:], words]))
    return None


def unavailable(chat_ctx: llm.ChatContext, *, still: bool) -> str:
    found = advice_for(chat_ctx)
    if found is None:
        text = STILL_UNAVAILABLE if still else UNAVAILABLE
        return text.replace(f" {ASK_PERSON}", "") if _asks_person(chat_ctx) else text
    return f"{found} The AI assistant is {'still not available' if still else 'not available right now'}."


def _asks_person(chat_ctx: llm.ChatContext) -> bool:
    for item in reversed(chat_ctx.items):
        if isinstance(item, llm.ChatMessage) and item.role == "user":
            return find_wish(item.text_content or "")[0] is not Wish.NO
    return False


def with_advice(chat_ctx: llm.ChatContext, message: str) -> str:
    """``message`` with the advice before it, else with the general sentence after it."""
    found = advice_for(chat_ctx)
    return f"{found} {message}" if found else f"{message} {GENERAL}"
