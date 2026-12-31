"""Gemma must not say that it alerted somebody, or that help is on its way (#2806).

It cannot do that. Only the backend sends an alert, and agent/person_request.py says what
really happened. The prompt forbids such sentences too, but after "I sent an alert ..." in
the call, Gemma said "I have sent another alert." when no alert went out.

``Claims`` takes such words out of a sentence and says the truth in their place. All other
words of the sentence stay, first of all an instruction for an emergency.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from . import outage
from .person_request import HOW_TO_ASK, Earlier

NOT_SENT = "I have not sent an alert."
NOT_KNOWN = "I do not know if somebody will join."
SENT_EARLIER = f"I sent an alert earlier. {NOT_KNOWN}"
NOT_CALLED = "I cannot call anybody."


def _p(*parts: str) -> re.Pattern[str]:
    return re.compile("|".join(parts), re.IGNORECASE)


_SERVICES = (
    r"(?:9-?1-?1|9-?9-?9|1-?1-?2|(?:the |an? |your |local )*(?:emergency(?: \w+)?|ambulance|police|paramedics?|fire (?:department|brigade)"
    r"|firefighters?|doctor))"
)
_PERSON = (
    r"(?:(?:a|an|the|our|your|my|another|one|two|three|four|five|\d+|both|all|some|more|any|that)(?: of (?:our|the))? )?(?:(?:human|real|live|support|service|technical|available|right|next|other|second) )*"
    r"(?:teams?|support|staff|person|persons|people|human|operators?|agents?|representatives?|supporters?|specialists?|colleagues?|technicians?|assistant"
    r"|experts?|supervisor|manager|members?|department)"
)
_ANYBODY = r"(?:someone|somebody|anyone|anybody|everyone)(?: else)?(?: from (?:the |our )?(?:support|team|staff)(?: team| staff)?)?"
_WHOM = rf"(?:{_SERVICES}|{_PERSON}|{_ANYBODY}|them|help|assistance)(?![\w'])"
_WHO = rf"(?<![\w'])(?:{_SERVICES}|{_PERSON}|{_ANYBODY}|more help|help|assistance)"
_FILL = r"(?: (?:just|already|now|also|currently|immediately|right now|quickly|gladly|be|been|being|going to|gonna|about to|trying to|go ahead and|try to|once more|again|gone ahead and|went ahead and|been able to|able to|happy to|glad to))*"
_I = (
    r"(?<![\w'])(?:(?:i|we|the system|the assistant)(?:'ve|'m|'ll|'re|'d like to| have| has| had| am| are| is| was| will| can| could| would like to| shall| should| did)?"
    r"|(?:shall|should|can|could|may) (?:i|we)|let me|allow me to|(?:do|would) you (?:want|like|need) me to)"
    rf"{_FILL} "
)
_ALERT = r"(?:alerts?|alarms?|requests?|notifications?|calls? for (?:help|support)|messages?|sms|e-?mails?|pages?)"
_DET = r"(?:(?:a|an|the|your|this|that|another|one more|new|second|third|support|more|out) )*"

# "I have sent another alert", "I'm connecting you", "Let me get someone".
_ACTIONS = "|".join((
    rf"(?:alert|notif(?:y|i)|contact|inform|page|summon|dispatch|request|arrange|schedul|call|phon|ring|ask|reach)\w*(?: out)?(?: to| for| in)? {_WHOM}(?! apart)",
    rf"(?:get|gett|bring|find|found|got|send|sent)(?:ing)?(?: you| out| in| over| for)* (?!them)(?!the (?:right|next|other|second) )(?!the (?:person|people|human)){_WHOM}",
    rf"(?:tell|telling|told|let|letting) (?:them|{_ANYBODY}|(?:the |our )?(?:support )?(?:team|staff|support)(?: person| persons)?)(?! apart)(?![\w'])",
    rf"(?:re-?)?(?:send|sent|submit|forward|issu|rais|plac|repeat|trigger|mak|made|put in)\w* (?:out )?{_DET}{_ALERT}(?![\w'])",
    r"(?:connect|transferr?|redirect|patch)(?:ing|ed)? (?:you|your call|the call|this call)(?![\w'])",
    r"(?:put|putting|pass|passing|hand|handing) (?:you|your call|the call) (?:through|over|on|to|in)(?![\w'])",
    r"(?:pass|forward|report|relay)\w* (?:this|that|it|your \w+)(?: \w+){0,2} (?:on|along|to (?:the|our|a|support|someone|somebody))(?![\w'])",
    r"escalat\w*",
))
_CLAIM = _p(
    rf"{_I}(?P<act>{_ACTIONS})",
    # "Connecting you now.", "Another alert sent."
    rf"^\W*(?:now )?(?P<act2>(?:connecting|transferring) you|(?:alerting|notifying|contacting|calling|informing) {_WHOM}|sending {_DET}{_ALERT}|sending (?:help|{_ANYBODY}))"
    r"(?![\w'])(?![^.!?]{0,30}\b(?:is|will|can|helps?|would)\b)",
    rf"(?<![\w'])(?:another |a new |an |the |your |new |second )?{_ALERT} (?:(?:has|have|is|was|were|are|will)(?: just| already| now| also)?(?: been| being| be)? )?(?:now )?(?:re-?)?(?:sent|submitted|forwarded|dispatched|on (?:its|the) way)(?![\w'])(?! (?:on|at|by|from|in|yesterday|last|to you)\b)",
    # "The team has been notified.", "You are being connected."
    rf"{_WHO}(?:'s|'ve)? ?(?:(?:has|have|had|is|are|was|were|will)(?: just| already| now| also)?)?(?: been| being| be)? (?:alerted|notified|contacted|informed|dispatched|paged|called|sent)(?![\w'])",
    r"(?<![\w'])(?:you|your call)(?:'re|'ll| are| is| will| have)(?: now| just| already)?(?: been| being| be)? (?:connected|transferred|put through|in (?:the|a) (?:queue|line)|next in (?:the )?(?:queue|line)|on the (?:waiting )?list)(?![\w'])",
)
_START = _p(_I, rf"{_WHO}(?![\w'])", r"^\W*(?:connect|transferr|alert|notify|contact|call|inform|send)ing\b|\balerts?\b")
# "Someone is on the way", "Help will arrive soon". Not "a person is coming from the left".
_COMING = _p(
    rf"(?:{_WHO}|(?<![\w'])(?:they|he|she))(?:'s|'re| is| are| will be| should be)(?: already| now| just| also)* (?:on (?:the|their|his|her|its) way|en route)(?! (?:to|from|into|out)\b(?! (?:you|help)))",
    rf"{_WHO}(?:'s| is| are| will be| should be)(?: already| now| just| also| currently)* (?:coming|arriving|joining)(?! (?:from|toward|towards|down|up|out|closer|at|near|across|into|through|in|off|behind|back|around)\b)",
    rf"{_WHO}(?:'s| is| are| will be| should be)(?: \w+)? (?:with you|here|there|available|in touch)(?: \w+)? (?:soon|shortly|in a|any|right|within|momentarily)(?![\w'])",
)
_LATER = _p(
    rf"{_WHO}(?:'ll| will| is going to| are going to| should)(?: soon| now| then| also| shortly)* (?:come|join|arrive|be there|be here|be with|help you|assist you|contact you|call you|get in touch|get back|reach out|take over|speak (?:to|with) you|talk (?:to|with) you|respond|pick up)(?![\w'])",
)
# These words before a claim make it no claim: "The sign says ...", "I do not know if ...".
_QUOTED = _p(r"\b(?:it|this|that|there|screen|sign|label|text|message|page|letter|display|note|line|button|app|title|card|paper|[a-z]+)(?: \w+)? (?:says|reads|shows|displays|means)\b[^.!?\n]*$", r"\b(?:written|the words?)\b[^.!?\n]*$")
_NO_CLAIM = _p(r"(?:\b(?:not|never|nobody|cannot|if|whether|unless|in case)\b|n't\b)(?:(?!\b(?:but|while|because|since)\b)[^,;:.!?\n])*$")
_NOT_YET = _p(r"\b(?:when|once|after|until|as soon as|before|then|so that)\b(?:(?!\bbut\b)[^,;:.!?\n])*$")
_SEEN = _p(r"\b(?:i|you)(?: can| could)? (?:see|hear)(?: that)? $")
_CALL_THEM = _p(
    r"(?:^|[,;:.!?\n]|\b(?:and|please|then|now|to|must|should|or)\b)\W*(?:call|dial|phone)\b"
)
# The other words of the sentence begin here again.
_STOP = _p(r"[,;:.!?\n\u2013\u2014]|\s-+\s|\s(?=(?:and|but|so|or|then|please)\b)")
_DO = _p(
    r"(?<!\bto )(?<!\bcan )(?<!\bwill )(?<!\bthey )(?<!\bwho )(?<!\byour )(?<!\bthe )(?<!\ba )\b(?:call|dial|leave|do not|don't|never|stay|keep|press|get (?:out|away|everyone|down|up|to)|turn|switch|unplug|go"
    r"|open|close|put|hold|sit|lie|lay|breathe|push|move|use|cover|cool|rinse|check|wait|stop|take|make sure|try|touch|lock|hide|run|step|stand|raise|start|give)\b"
)
_LEAD = _p(
    r"(?:[\s,;:\u2013\u2014-]*\b(?:and|but|because|so|since|as|while|until|that|then|when|once|also|for|where|or)\b)*[\s,;:\u2013\u2014-]*$"
)
_HEAD = _p(r"^[\s,;:.\u2013\u2014-]*(?:(?:and|but|so|or|then)\b[\s,]*)?")
# Nothing is left to say: "Yes.", "Please hold on.", "Do not worry."
_EMPTY = _p(
    r"^\W*(?:(?:yes|yeah|sure|okay|ok|of course|certainly|absolutely|definitely|all right|alright|got it|understood|no problem|done|all set|great|good news"
    r"|(?:please )?(?:hold|hold on|hold the line|wait|stand by|be patient|bear with me|wait a moment)|hang on|one moment|just a moment|a moment|one second|now|right away|soon|shortly|again|please|for you|to you|right now|immediately"
    r"|(?:do not|don't) worry|no worries|as you (?:asked|requested)|as requested|i understand|i see|thank you|sorry|and|so|here)(?:\W+|$))*$"
)
_BROKEN = _p(r"\b(?:is|are|that|to|and|because|the|a|with|if|you|want|like|of|for|by|while|as)\W*$", r"^\W*(?:if|when|to|for|with|about|because|that|who|as)\b")


def _capital(text: str) -> str:
    return re.sub(r"[a-z]", lambda m: m[0].upper(), text, count=1) if text[:1].islower() else text


def _around(sentence: str, text: str) -> str:
    """``text`` with the spaces around ``sentence``."""
    start = sentence[: len(sentence) - len(sentence.lstrip())]
    return start + text + sentence[len(sentence.rstrip()) :]


def cut(sentence: str, before: str = "") -> tuple[str, bool, bool]:
    """The sentence without its false claims, if there was one, and if it was about an
    emergency service. ``before``: what the reply said until now."""
    text = sentence.replace("\u2019", "'")
    found = services = False
    at = 0
    while True:
        matches = [
            m for p in (_CLAIM, _COMING, _LATER) if (m := p.search(text, at)) is not None
        ]
        if not matches:
            break
        match = min(matches, key=lambda m: m.start())
        head = text[: match.start()]
        no_claim = _QUOTED.search(head) or _NO_CLAIM.search(head)
        if match.re is _COMING:  # what the picture shows
            no_claim = no_claim or _SEEN.search(head)
        if match.re is not _CLAIM:
            no_claim = no_claim or _NOT_YET.search(head)
        if match.re is _LATER:  # "Call 911. The operator will help you."
            no_claim = no_claim or _CALL_THEM.search(f"{before} {head}")
        if no_claim:
            at = match.end()
            continue
        found = True
        services = services or re.search(_SERVICES, match[0], re.IGNORECASE) is not None
        rest = text[match.end() :]
        ends = [len(rest), *(m.start() for p in (_STOP, _DO) if (m := p.search(rest)))]
        lead = _LEAD.search(head)
        head = head[: lead.start()] if lead else head
        rest = rest[min(ends) :]
        if not head.strip():
            rest = _HEAD.sub("", rest)
        text = f"{head} {rest.lstrip()}" if head.strip() and rest[:1].isalnum() else head + rest
        at = len(head)
    if not found:
        return sentence, False, False
    text = text.strip()
    if _EMPTY.match(text) or (_BROKEN.search(text.rstrip(".!?")) and not _DO.search(text)):
        return "", True, services
    end = "" if text[-1:] in ".!?\"'" else "."
    return _around(sentence, _capital(text) + end), True, services


def can_become_claim(text: str) -> bool:
    """For a sentence without its end: "I have sent another"."""
    return _START.search(text) is not None


class Claims:
    """The false claims in one reply. ``asked``: the caller asks for a person in this turn.
    PersonRequest then says the true result after the reply. ``sent``: an alert really went
    out earlier in the call."""

    def __init__(
        self,
        *,
        asked: bool = False,
        earlier: Earlier = Earlier.NO,
        sent: bool = False,
        danger: Callable[[], str | None] = lambda: None,
    ) -> None:
        self._asked = asked
        self._earlier = earlier
        self._sent = sent
        self._danger = danger
        self._said_truth = False
        self._how = False

    def clean(self, sentence: str, before: str) -> str:
        """The sentence, with the truth in place of a claim."""
        rest, found, services = cut(sentence, before)
        if not found:
            return sentence
        if self._said_truth:
            return rest
        self._said_truth = True
        words = [rest.strip()]
        if services or self._danger() is not None:
            # They wait for help that does not come.
            words.append(NOT_CALLED)
            if not _CALL_THEM.search(f"{before} {rest}"):
                words.append(outage.CALL)
        elif not self._asked:
            truth = NOT_SENT if self._earlier is Earlier.NO else NOT_KNOWN
            words.append(SENT_EARLIER if self._sent else truth)
        self._how = not self._asked
        text = " ".join(w for w in words if w)
        return _around(sentence, text) if text else ""

    def end(self, said: str) -> str:
        """The last words of the reply. A reply is never empty."""
        if not self._said_truth:
            return ""
        if not said.strip():
            return self._danger() or outage.GENERAL
        if self._how and not HOW_TO_ASK.search(said):
            again = self._earlier is not Earlier.NO
            how = "To send an alert again, say: ask for a person." if again else outage.ASK_PERSON
            return ("" if said[-1:].isspace() else " ") + how
        return ""
