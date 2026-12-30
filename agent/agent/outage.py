"""What the caller hears when Gemma does not answer (#2634, #2752).

All of it works without a model. Patterns find a danger in the caller's words, and
the advice for it comes first. A pattern can miss a danger, so each other message has
``GENERAL``. The text never says that help is on its way: nobody was called.

The patterns of agent/hints.py select a rule for Gemma and stay as they are. The ones
here select words that go directly to the caller. When it is not clear, they must not
match: "Leave now" is wrong for a question about the battery of a smoke detector.
"""

from __future__ import annotations

import re

from livekit.agents import llm

from . import hints

GENERAL = "If you are in danger, call the local emergency number now."
LEAVE = "Leave now, and call the local emergency number."
LEAVE_GAS = (
    "Leave now. Do not use any switch or flame. Call the local emergency number from outside."
)
CALL = "Call the local emergency number now."
STAY_AWAY = f"Stay away from it. {GENERAL}"

UNAVAILABLE = (
    f"The AI assistant is not available right now. {GENERAL} "
    "A support person can still help you when they join this call. "
    "I will tell you when the assistant is back."
)
STILL_UNAVAILABLE = (
    f"The AI assistant is still not available. {GENERAL} "
    "A support person can still help you when they join this call."
)
NOT_ACCEPTED = "Sorry, I could not work with that. Please say it again in a few words."
CUT_OFF = "Sorry, I lost the connection to the AI assistant."


def _p(*parts: str) -> re.Pattern[str]:
    return re.compile("|".join(parts), re.IGNORECASE)


# Taken out before the search. A danger in the other words is still found.
_HARMLESS = _p(
    r"\b(no|not any|without|never any|isn't any|aren't any)( more)? (fire|flames?|smoke|gas|bleeding|blood|pain)\b",
    r"\b(fire|smoke|flames?|gas|bleeding) (is|are|has|was) (out|gone|over|stopped)\b(?! of)",
    r"\bfire ?(place|works?|fox|wall|stick|tv|tablet|wood|man|men|fighters?|truck|extinguisher|escape|door|exit|drill|pit)\b",
    r"\b(amazon|kindle) fire\b|\bcamp ?fire\b|\bfire (him|her|them|me|up)\b",
    r"\bgas (bill|station|price|prices|company|card|tank|mileage|pedal|meter|money|account|cylinder|bottle)\b",
    r"\bsmoke (free|break|a cigarette|cigarettes)\b|\bi (don't |do not |used to )?smoke\b",
    r"\b(smoke|carbon monoxide|co|fire|gas) (alarm|detector)s?('s)? (batter\w+|app|manual|instructions|model|setup)\b",
    r"\b(batter(y|ies)|instructions|manual|button|test|testing|install\w*|buy|mount\w*|low battery)\b[^.!?]{0,30}"
    r"\b(smoke|carbon monoxide|fire|gas) (alarm|detector)s?\b",
    r"\b(smoke|carbon monoxide|fire|gas) (alarm|detector)s?\b[^.!?]{0,40}\bbatter(y|ies)\b",
    r"\bburn\w* (calories|a (cd|dvd|disc)|the (cd|dvd|disc))\b|\bheart ?burn\b|\bsun ?burn\w*\b",
    r"\b(candle|incense|fire in the (stove|grill|chimney))\b",
    r"\bbleed\w* (the |my )?(radiators?|brakes?)\b",
    r"\b(not|no|isn't|not an|isn't an|no real) (an )?emergency\b",
    r"\b(app|computer|laptop|phone|tablet|printer|internet|wi-?fi|router|tv|television|screen|website|page|server|button|remote|"
    r"machine|speaker|camera|link|doorbell|mouse|cursor|icon) (is |does |will |has |won't |doesn't |isn't )(not )?(respond\w*|wak\w*|answer\w*|mov(e|ing))\b",
    r"\b(first aid|cpr|safety) (course|class|training|book|kit)\b",
)
# They cannot leave: "Leave now" does not help them.
_TRAPPED = _p(
    r"\b(can ?not|can't|unable to) (get|go|come|move|climb) out\b(?! of (the |my )?(app|menu|page|screen|settings|account))",
    r"\btrapped\b|\blocked in\b|\bstuck (in|inside|under|between) (the |an |a |my )?(elevator|lift|fire|smoke|car|room|bathroom|rubble|door)\b",
)
_GAS = _p(
    r"\b(smell|stink|reek)\w*( \w+){0,3} gas\b|\bgas (leak\w*|smell\w*|is (leaking|coming|escaping|on))\b",
    r"\bleak\w* gas\b|\bsmell of gas\b|\bgas\b[^.!?]{0,20}\bhiss\w*\b|\brotten eggs?\b[^.!?]{0,30}\b(stove|kitchen|house|pipe)\b",
    r"\b(gas) (alarm|detector)\b[^.!?]{0,30}\b(on(?! (the|my|a)\b)|off|ring\w*|beep\w*|sound\w*|scream\w*)\b",
)
_FIRE = _p(
    r"\bon fire\b|\bcaught fire\b|\bcatching fire\b|\bflames?\b|\bthere('s| is| was| might be| may be) (a |some |still a |still )?(\w+ )?fire\b",
    r"\b(house|kitchen|room|car|building|apartment|flat|pan|oil|grease|big|small) fire\b|\bfire (in|at|on|is|has|started|spread\w*|everywhere|!)",
    r"^\W*(help\W+)?fire\W*$|\bfire\W+fire\b",
    r"\bsmoke (is|comes|coming|in|from|everywhere|all over|filling|fills)\b|\b(there's|there is|see|full of|smell of|much|black|thick|more|lots of|a lot of|some) smoke\b",
    r"\bsmell\w*( \w+){0,3} (smoke|smoky|burn\w*)\b|\bburn(ing|t) smell\b|\bsmoking\b(?= (and|badly|heavily|a lot)\b)",
    r"\b(house|kitchen|room|car|building|curtains?|sofa|couch|bed|toaster|oven|stove|pan|phone|battery|outlet|socket|roof|wall|bin|trash)"
    r"( \w+)? (is|are|started|starts|began)( to)? (burn\w*|smoking)\b",
    r"\b(smoke|fire|carbon monoxide|co) (alarm|detector)s?\b[^.!?]{0,30}\b(on(?! (the|my|a)\b)|off|ring\w*|beep\w*|sound\w*|scream\w*|loud)\b",
    r"\bcarbon monoxide\b|\bexplo(sion|ded|de|ding)\b|\bsmoky\b(?! (taste|flavou?r|eye))",
    r"\b(on|in the middle of) the (train |railway |railroad |subway )?(tracks|rails)\b",
)
_HURT = _p(
    r"\b(not|isn't|stopped|hardly|barely|can ?not|can't|does not|doesn't|don't|do not|trouble|difficulty|hard to|problems?) breath\w*\b",
    r"\b(can ?not|can't) (get|catch) (my |any |her |his )?(air|breath)\b|\bchok(e|ing|ed)\b|\bdrown\w*\b|\bsuffocat\w*\b",
    r"\bunconscious\b|\bpassed out\b|\bfainted\b|\bcollaps\w*\b|\bunresponsive\b",
    r"\b(not|n't|never) (wak\w*|respond\w*|mov(e|ing) (any ?more|at all))( up)?\b|\b(will|does|can|did)( not|n't) (wake|respond)\b|\bwon't wake\b",
    r"\b(he|she|they|my \w+|someone|somebody|man|woman|child|baby)\b[^.!?]{0,30}\b(is |are )?not (answering|moving|waking|awake)\b",
    r"\bbleed(s|ing)?\b|\blots? of blood\b|\bblood (everywhere|is coming|coming|won't stop|all over)\b|\blosing (a lot of |much )?blood\b",
    r"\bchest (pains?|hurts?|is (tight|hurting))\b|\b(pain|pressure|tightness) in (my|his|her|the) (chest|left arm)\b|\bheart attack\b",
    r"\b(having|had|has|have|is|it's) (a |an )?(stroke|seizures?|fit)\b|\bseizure\b|\bconvuls\w*\b|\bface (is )?(droop\w*|hanging)\b|\bslurr\w*\b",
    r"\b(throat|tongue|face) (is |are )?(swelling|swollen|closing)\b|\banaphyla\w*\b|\ballergic (reaction|shock)\b",
    r"\boverdos\w*\b|\btoo many (\w+ )?(pills?|tablets?|drops)\b|\b(all|whole (box|bottle|pack) of) (of )?(the |my |her |his )?(pills|tablets)\b",
    r"\b(drank|swallowed|drunk|ate|eaten|drinking)\b[^.!?]{0,25}\b(bleach|cleaner|soap|dish\w* \w+|lamp oil|gasoline|petrol|alcohol gel|magnets?|coin|detergent|poison\w*|battery|chemicals?|antifreeze)\b|\bpoison(ed|ing)\b",
    r"\b(bleach|acid|chemicals?|cleaner)\b[^.!?]{0,20}\b(in|into) (my|his|her) eyes?\b",
    r"\b(got|had|getting) (an |a )?(\w+ )?(electric(al)? )?shock\b(?! absorb)|\belectrocuted\b",
    r"\b(broke|broken) (my|his|her|a) (leg|arm|hip|neck|back|ankle|wrist)\b|\b(leg|arm|hip|neck) (is|looks) broken\b",
    r"\bfell\b[^.!?]{0,60}\b(get up|stand up|stairs|hurt|head|answer\w*|moving|roof|ladder)\b|\b(can ?not|can't) (get|stand) up\b",
    r"\b(kill(ing)? (myself|himself|herself|me|us)|want to die|end my life|suicid\w*|hurt(ing)? myself|cut(ting)? myself on purpose)\b",
    r"\b(someone|somebody|a man|he|she|they)('s| is| are|)( \w+)? (breaking in(to)?|broke in(to)?|attack\w*|threaten\w*|hitting me|hit me|following me|beating)\b",
    r"\b(has|with|got) a (gun|weapon)\b|\bintruder\b|\bburglar\w*\b|\bgive birth\b|\bgiving birth\b|\bin labou?r\b",
    r"\b(this is|it's|it is|have|got|having) (an |a )?(\w+ )?emergency\b|\bneed an ambulance\b|\bambulance (now|please|quick\w*)\b"
    r"|\bcall (an ambulance|the (police|ambulance|fire \w+|emergency)|911|999|112|nine one one)\b|\bneed (the |a )?(police|doctor now)\b",
    r"\b(lying|laying|lies) on the (floor|ground)\b|\b(he|she|they|my \w+)( \w+){0,3} (does not|doesn't|is not|isn't|will not|won't|not) (answer|react|talk|mov(e|ing)|swallow)\w*\b(?! (my|the|to|with|when|it)\b)",
    r"\b(so|too|very) much blood\b|\b(can ?not|can't) (feel|move) (my|his|her) \w+|\b(can ?not|can't) (swallow|stand)\b(?! (this|that|it)\b)|\b(he|she|my \w+) (can ?not|can't) (talk|speak|move)\b",
    r"\bspeech is (strange|slurred|weird)\b|\b(pressure|pain|tight\w*|burning) (on|in|across|around) (my|his|her|the) (chest|heart)\b",
    r"\b(took|take|taken|given|gave)\b[^.!?]{0,30}\b(twice|double|too much|by mistake|wrong (pills?|medicines?|medication|dose|tablets?))\b",
    r"\bwrong (pills?|medicines?|medication|dose|tablets?)\b[^.!?]{0,20}\b(took|taken)\b",
    r"\b(hit|hurt|injured) (my|his|her) (head|neck|back|eyes?)\b|\b(going to|about to|might) (faint|pass out|collapse)\b",
    r"\b(burned|burnt|scalded) (my|his|her) \w+\b|\b(cleaner|bleach|acid|chemical\w*|glass|something) in (them|my eyes?|his eyes?|her eyes?|it)\b",
    r"\b(there is|there's|i hear) (somebody|someone|a stranger|a man) (in|inside|at) my (house|home|apartment|flat|room|window|garden)\b",
    r"\bis (hitting|beating|hurting|choking|following|stabbing) (me|him|her|his|my|us|someone)\b|\battack(s|ed|ing) (me|him|her|us|my)\b",
    r"\bend it all\b|\b(shocked|electrocuted|shot|stabbed|robbed) me\b|\b(been|was|got) (shot|stabbed|robbed|hit by)\b",
    r"\b(i'm |am |is )?short of breath\b|\bblue in the face\b|\bheart is racing\b|\bvery dizzy\b|\b(want|wish) to be (alive|dead)\b|\bbe alive any ?more\b",
    r"\b(won't|will not|does not|doesn't) stop bleeding\b|\bblood is\b|\bcut (his|her|my) wrists?\b|\b(hot|boiling) (oil|water|soup|tea|coffee) (on|over) (my|his|her)\b",
    r"\b(get|getting|climb\w*|break\w*) (in|into) (through|by) (the|my) (window|door)\b|\bthreaten(ing|ed|s) (me|to)\b|\b(hear|heard) (gun ?)?shots\b",
    r"\bbit me\b|\b(bleach|cleaner|vinegar)\b[^.!?]{0,40}\b(throat|eyes?|lungs?|cough\w*)\b|\bdiabetic\b[^.!?]{0,40}\b(shak\w*|confus\w*|sweat\w*)\b",
    r"\bwater broke\b|\b(car|traffic|bike|train|bus) (accident|crash)\b|\bcrashed (the|my|into|our)\b|\bhit by a (car|bus|train|bike|truck)\b",
    r"\b(car|he|she|child|dog|boat)\b[^.!?]{0,20}\bfell (in|into) the (water|river|lake|pool)\b|\b(is|are) in the (water|river|lake)\b",
    r"\blost\b[^.!?]{0,40}\b(forest|woods|mountains?|snow|very cold|freezing)\b|\b(ceiling|roof|wall|building) (is )?(coming down|collaps\w*|falling)\b",
)
_THING = _p(
    r"\b(loose|bare|exposed|open|broken|cut|hanging|live|damaged) (\w+ )?(wires?|cables?|sockets?|outlets?)\b|\bspark(s|ing)\b",
    r"\bwires? (is|are) (loose|bare|exposed|hanging|sticking|showing|broken)\b",
    r"\bwater\b[^.!?]{0,30}\b(sockets?|outlets?|plugs?|wires?|electric\w*|fuse|breaker)\b",
    r"\b(flood\w*|under water|water everywhere)\b[^.!?]{0,40}\b(power|electric\w*|lights?)\b",
    r"\bpower lines?\b|\bwater\b[^.!?]{0,20}\b(light|lamp)\b|\b(something|it|that|this|wire|cable|plug) (is|are) (burning|melting|sparking)\b",
    r"\b(broken glass|glass (is )?(broke\w*|shards?|everywhere|on the floor))\b",
    r"\b(bleach|cleaner|acid)\b[^.!?]{0,25}\b(spilled|mixed|mix|together)\b|\bspill\w*\b[^.!?]{0,20}\b(bleach|cleaner|acid)\b|\bmix\w*\b[^.!?]{0,25}\b(bleach|cleaners?|acid)\b",
)


def advice(words: str) -> str | None:
    """What to do now, for the danger in the caller's words. None: none is found."""
    q = _HARMLESS.sub(" - ", words.replace("’", "'"))
    if _TRAPPED.search(q):
        return CALL
    if _GAS.search(q):
        return LEAVE_GAS
    if _FIRE.search(q):
        return LEAVE
    if _HURT.search(q):
        return CALL
    if _THING.search(q) or hints.rule_for(q, picture=False) in (hints.EMERGENCY, hints.TOUCH):
        return STAY_AWAY
    return None


def waiting_words(chat_ctx: llm.ChatContext) -> str:
    """All words since the last full reply. When the caller speaks again before or
    during the advice, they did not hear it, and it must come again."""
    words: list[str] = []
    for item in reversed(chat_ctx.items):
        if not isinstance(item, llm.ChatMessage):
            continue
        if item.role == "assistant" and not item.interrupted:
            break
        if item.role == "user":
            words.append(next((c for c in item.content if isinstance(c, str)), ""))
    return ". ".join(reversed(words))


def unavailable(chat_ctx: llm.ChatContext, *, still: bool) -> str:
    found = advice(waiting_words(chat_ctx))
    if found is None:
        return STILL_UNAVAILABLE if still else UNAVAILABLE
    return f"{found} The AI assistant is {'still not available' if still else 'not available right now'}."


def with_advice(chat_ctx: llm.ChatContext, message: str) -> str:
    """``message`` with the advice before it, else with the general sentence after it."""
    found = advice(waiting_words(chat_ctx))
    return f"{found} {message}" if found else f"{message} {GENERAL}"
