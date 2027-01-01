"""Gemma must not say that it alerted somebody, or that help is on its way (#2806).

It cannot do that. Only the backend sends an alert, and agent/person_request.py says what
really happened. The prompt forbids such sentences too, but after "I sent an alert ..." in
the call, Gemma said "I have sent another alert." when no alert went out.

``Claims`` never cuts or changes the words of a sentence, because they can hold an
instruction. It adds the truth directly after the sentence. Only a sentence
that is one claim from a short list (``_ONLY_A_CLAIM``), with nothing else, is replaced.

The patterns are narrow. A letter that says "The doctor will call you" is no claim.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from enum import Enum

from . import outage
from .person_request import HOW_TO_ASK, Alert, Earlier
from .plan import CONTACT

NOT_SENT = "I have not sent an alert."
NOT_KNOWN = "I do not know if somebody will join."
SENT_EARLIER = f"I sent an alert earlier. {NOT_KNOWN}"
NOT_CALLED = f"I cannot call anybody. {CONTACT}"
SEND_AGAIN = "To send an alert again, say: ask for a person."


class Kind(Enum):
    PERSON = "person"
    SERVICES = "emergency services"


_B, _E = r"(?<![\w'-])", r"(?![\w'])"
_SERVICES = (
    r"(?:9-?1-?1|9-?9-?9|1-?1-?2|(?:the |an |a |your |local )*(?:emergency (?:services?|number|operator)|ambulance"
    r"|police|paramedics?|fire (?:department|brigade)|firefighters?|rescuers?|medics?|emt))"
)
_TEAM = (
    r"(?:(?:a|an|the|our|another|one|two|three|\d+|some|one of (?:the|our)) )?(?:(?:human|live|real|other) )?"
    r"(?:support (?:persons?|people|team|staff|operators?)|supporters?|operators?|team|staff)"
)
_SOMEBODY = r"(?:(?:someone|somebody)(?: else)?(?: from (?:the |our )?(?:support(?: team)?|team|staff))?|(?:a|another) (?:(?:real|human|live) )?(?:person|human))"
_WHOM = rf"(?:{_TEAM}|{_SOMEBODY}|anyone|anybody|them)"
_ALERT = r"(?:(?:a|an|the|your|this|that|another|one more|new|second|third|support|more|\d+) )*(?:alerts?|requests?|notifications?|alarm)"
_FILL = r"(?: (?:just|already|now|also|currently|gone ahead and|still|going to|trying to|tried(?: again)? to|able to|happy to|again|quickly))*"
# "We can ask someone in the store" is advice, so "we" only with "have" and "are".
_I = (
    rf"{_B}(?:i(?:'ve|'m|'ll| have| am| will| can| did|'d like to| would like to)?|we(?:'ve|'re| have| are)"
    r"|(?:the system|the assistant) (?:has|is|will)|let me|(?:shall|should|can|may) i"
    rf"|(?:do|would) you (?:want|like) me to){_FILL} "
)
# After "Someone is coming": the end of this part, or a few words that add nothing.
_END = (
    r"(?:,? (?:now|right now|already|soon|very soon|shortly|again|in a (?:moment|minute)|any (?:moment|minute)|to you|to help(?: you)?"
    r"|for you|with you|the call|this call|right away|immediately))*"
    r"(?=\s*(?:$|[,;:.!?)\n\u2013\u2014*]|-+\s|(?:and|but|so|because|while|please|until|as|since)\b))"
)
_SOON = r"(?:'ll| will| should| is going to| are going to)(?: (?:soon|now|also|shortly|then))?"
_IS = r"(?:'s|'re| is| are| will be| should be)(?: (?:already|now|just|also|currently|almost))*"
_WAY = r"(?:on (?:the|their|his|her|its) way|en route|coming|arriving|joining(?: you)?|there|here|near|close|(?:only |just )?(?:a few )?minutes away|(?:just )?around the corner)"
_COME = r"(?:come|join(?: you)?|arrive|be there|be here|be with you|take over|answer)"
# A subject only at the start of a part of the sentence.
_FIRST = r"(?:^\W*|[,;:.!?\n*(\u2013\u2014]\s*|-\s|\b(?:and|but|so|because|while|that|as|since|yes|now) )"

_PERSON_CLAIMS = re.compile(
    "|".join((
        # "I have alerted the team", "I'll let them know", "Shall I call somebody?"
        rf"{_I}(?:re-?)?(?:alert|notif|contact|inform|page|paging|ping|signal|call|reach|ask|tell|told)\w*(?: out)?(?: to| for)? {_WHOM}{_E}(?! (?:apart|in the|on the|at the)\b)",
        rf"{_I}(?:(?:call|ask)\w* for|request\w*) (?:help|assistance){_END}",
        rf"{_I}escalat\w+ (?:this|it|your \w+){_E}",
        rf"{_I}(?:give|gave|given) (?:{_WHOM}) a (?:call|ring){_E}",
        rf"{_I}(?:let|letting) (?:{_WHOM}) know{_E}",
        rf"{_I}(?:get|getting|got|bring|bringing|send|sending|sent|find|finding|looking for|working on getting)(?: you| in)? (?:{_TEAM}|{_SOMEBODY}|help){_E}(?! (?:in|on|at|with|to do)\b)",
        # "I have sent them another alert", "I have sent it again"
        rf"{_I}(?:re-?)?(?:send|sent|submit|forward|issu|rais|plac|trigger|mak|made|put in|flag)\w*(?: out)?(?: (?:them|{_TEAM}))? {_ALERT}{_E}(?! (?:easier|button|on your|on the)\b)",
        rf"{_I}(?:re-?sent|sent|resending|sending) it(?: again)?{_END}",
        rf"{_I}(?:pass|forward|report|relay|escalat|flag|send|sent)\w*(?: (?:this|that|it|your \w+|a message))?(?: on)? (?:to|for) (?:{_TEAM}|{_SOMEBODY}){_E}",
        # "I'm connecting you", "Connecting you now", "You are being connected"
        rf"{_I}(?:connect|transferr?|redirect)(?:ing|ed)? (?:you|your call|this call){_E}(?! to the (?:wi-?fi|network|internet)\b)",
        rf"{_I}(?:put|putting) you (?:through|in touch){_E}",
        rf"^\W*(?:now )?(?:(?:connecting|transferring) you|(?:alerting|notifying|contacting|calling) (?:{_TEAM}|{_SOMEBODY}|them)|sending {_ALERT}){_END}",
        rf"{_B}(?:you|your call)(?:'re| are| is| will)(?: now| just)? (?:being|be|about to be) (?:connected|transferred|put through|forwarded)(?: to {_WHOM})?{_END}",
        # "Another alert sent", "Your alert has gone out"
        rf"{_B}{_ALERT} (?:has|have|is|was|were|are)(?: just| already| now| also)?(?: been)? (?:re-?sent|sent|submitted|forwarded|dispatched|raised|gone out|out|on its way)(?: to {_WHOM})?{_END}",
        rf"{_B}(?:alert|request) went out(?: to {_WHOM})?{_END}",
        rf"^\W*{_ALERT} (?:re-?)?sent(?: to {_WHOM})?{_END}",
        # "The team has been notified", "They know that you are waiting"
        rf"(?:{_B}(?:{_TEAM}|{_SOMEBODY}|help)|{_FIRST}(?:they|support))(?:'ve| has| have| was| were| is| are)(?: just| already| now| also)?(?: been| being)? (?:alerted|notified|contacted|informed|paged|called|sent)(?: again| for you)?{_END}",
        rf"(?:{_B}{_TEAM}|{_FIRST}they) (?:knows?|(?:is|are) aware)(?: now| already)? (?:about (?:your|this|you)|of (?:your|this)|that you){_E}",
        # "Someone is on the way", "A support person will join shortly"
        rf"(?:{_B}(?:{_TEAM}|{_SOMEBODY})|{_FIRST}(?:more )?(?:help|assistance|rescue|they)){_IS} {_WAY}{_END}",
        rf"(?:{_B}(?:{_TEAM}|{_SOMEBODY})|{_FIRST}(?:more )?(?:help|assistance|they)){_SOON} (?:{_COME}|(?:help|assist|contact|call) you|(?:talk|speak) (?:to|with) you|get back to you){_END}",
        # A promise: "A support person will see your request", "Your request will be seen by ..."
        (
            rf"{_B}(?:{_TEAM}|{_SOMEBODY})(?:'ll| will| is going to| should| has| have)(?: (?:soon|now|then|also|already|shortly))?"
            r" (?:see|seen|read|review(?:ed)?|check(?:ed)?|receive[d]?|get|got|look(?:ed)? (?:at|into)|handled?|answer(?:ed)?)"
            r" (?:your|this) (?:request|alert|message|call|question)s?(?![\w'])"
        ),
        rf"{_B}your (?:request|alert|message|call)(?:'ll| will| is going to) be (?:seen|read|reviewed|checked|received|handled|answered)(?: by (?:{_TEAM}|{_SOMEBODY}))?{_END}",
        rf"{_B}{_TEAM} (?:has|have) your (?:request|alert|message){_E}",
        rf"{_B}your (?:request|alert|message) is with (?:{_TEAM}){_E}",
    )),
    re.IGNORECASE,
)
_SERVICES_CLAIMS = re.compile(
    "|".join((
        rf"{_I}(?:call|dial|phon|alert|notif|contact|inform|send|sent|get|request|dispatch)\w*(?: for)?(?: you)? {_SERVICES}{_E}",
        rf"{_I}(?:report|shar|pass|forward|told|tell|sent|send)\w* (?:\w+ ){{1,3}}(?:to|with) {_SERVICES}{_E}",
        rf"^\W*(?:now )?(?:calling|dialing|dialling|contacting|alerting) {_SERVICES}{_END}",
        rf"{_B}{_SERVICES}(?: has| have| was| were| is| are)(?: just| already| now| also)?(?: been| being)? (?:alerted|notified|contacted|informed|dispatched|called|sent){_END}",
        rf"{_B}{_SERVICES}{_IS} {_WAY}{_END}",
        rf"{_B}{_SERVICES}{_SOON} {_COME}{_END}",
    )),
    re.IGNORECASE,
)

# Words before it in the same part of the sentence that make it no claim: "if", "I do not
# know that", "no". In "Do not touch the wire and I have alerted the team", there is a claim.
_PART = r"(?:(?!\b(?:but|while|because|since)\b)[^,;:.!?\n(*\u2013\u2014])*$"
_NO_CLAIM = re.compile(
    rf"\b(?:if|whether|unless|in case)\b{_PART}|\b(?:no|none of|not)\s*$"
    rf"|(?:\b(?:not|never|cannot)|n't)\b(?: \w+)? (?:know|think|say|sure|mean|believe|assume|expect|promise|tell)\b{_PART}",
    re.IGNORECASE,
)
# "Wait until someone is coming." But "until I have called an ambulance" is a promise.
_NOT_YET = re.compile(rf"\b(?:when|once|after|until|as soon as|before|so that)\b{_PART}", re.IGNORECASE)
_FIRST_WORDS = re.compile(rf"{_FIRST}?", re.IGNORECASE)
# The words of a letter, of the caller, or what the camera shows.
_REPORTED = re.compile(
    r"\b(?:says?|reads|written|shows|means|you (?:said|told|called|already|sent)|tell the|(?:i|you)(?: can| could)? (?:see|hear))\b[^.!?\n]*$",
    re.IGNORECASE,
)
_LETTER = re.compile(
    r"\b(?:letter|e-?mail|message|sign|label|card|note|page|screen|text) (?:is|says?|reads|shows|comes)\b", re.IGNORECASE
)
# "Call 911. An ambulance will come." "Press the button, and an operator will help you."
_DO_IT = re.compile(
    r"(?:^|[,;:.!?\n]\s*|\b(?:and|please|then|now|must|should) )(?:call|dial|phone|press|push|pull|tap|go|ask)\b", re.IGNORECASE
)
_WILL = re.compile(r"(?:'ll| will| should| going to)\b", re.IGNORECASE)
_BY_AI = re.compile(rf"\W*(?:{_I}|(?:connecting|transferring|alerting|notifying|contacting|calling|sending)\b)", re.IGNORECASE)

# The whole sentence is one claim, with nothing else in it. Keep this list short.
_ONLY_A_CLAIM = re.compile(
    r"(?:(?:yes|okay|ok|sure),? )?(?:"
    r"i(?:'ve| have)?(?: just| already| now)? sent (?:an|the|another) alert(?: again)?(?: to (?:the|a) support (?:persons?|people|team))?"
    r"|i(?:'ve|'m| have| am| will|'ll)?(?: just| already| now)? (?:alert|notify|alerted|notified|alerting|notifying) (?:the (?:support )?team|the support persons?|a support person|someone|somebody|them)(?: again| now| for you)?"
    r"|i(?:'m| am|'ll| will)(?: now)? connect(?:ing)? you(?: now| to (?:a|the) (?:support )?(?:person|team)(?: now)?)?"
    r"|(?:help|someone|somebody|a support person) is on (?:the|its|their) way(?: now)?"
    r"|(?:help|a support person) is coming(?: now)?"  # "Stop. Someone is coming." can be a car
    r"|i(?:'ve|'m| have| am| will|'ll)?(?: just| already| now)? (?:call|called|calling) (?:911|an ambulance|the police|the fire department|emergency services)(?: now| for you)?"
    r"|(?:an|the) ambulance is on (?:the|its) way"
    r")[.!]?",
    re.IGNORECASE,
)


# "Someone is coming": with a picture, the camera can show it.
_SEEN = re.compile(rf"{_IS} (?:coming|arriving|there|here|near|close)\b", re.IGNORECASE)


def _says(pattern: re.Pattern[str], before: str, head: str) -> bool:
    return pattern.search(f"{before} {head}".strip()) is not None


def find_claim(sentence: str, before: str = "", *, called: bool = False, picture: bool = False) -> Kind | None:
    """The false claim in ``sentence``. ``before``: what the reply said until now.
    ``called``: the caller told that an emergency service is called already, so help is on
    its way. ``picture``: the turn has a picture."""
    text = sentence.replace("\u2019", "'")
    for kind, pattern in ((Kind.SERVICES, _SERVICES_CLAIMS), (Kind.PERSON, _PERSON_CLAIMS)):
        for match in pattern.finditer(text):
            head = text[: _FIRST_WORDS.match(text, match.start()).end()]
            if _NO_CLAIM.search(head) or _REPORTED.search(head):
                continue
            if not _BY_AI.match(match[0]):
                if _NOT_YET.search(head):
                    continue
                if text.rstrip().endswith("?") or _says(_LETTER, before, head):
                    continue
                if picture and _SEEN.search(match[0]):
                    continue
                support = kind is Kind.PERSON and "support" in match[0].lower()
                if not support and _WILL.search(match[0]) and _says(_DO_IT, before, head):
                    continue
                if called and not support:
                    continue
            return kind
    return None


_CONTACTS_YOU = re.compile(r"\b(?:team|person|they|someone|somebody)(?:'ll| will) (?:contact|call|talk to|speak with) you\b", re.IGNORECASE)


class Claims:
    """The false claims in one reply. ``asked``: the caller asks for a person in this turn.
    PersonRequest then says the true result after the reply. ``alert``: what really happened
    in this call. Both are asked late: the answer can start before the turn is complete. ``heard``: our own texts before this turn; Gemma can repeat them. ``requested``: a request for an appointment went out (#2909)."""

    def __init__(
        self,
        *,
        on: bool = True,
        asked: Callable[[], bool] = lambda: False,
        earlier: Earlier = Earlier.NO,
        alert: Callable[[], Alert] = lambda: Alert.NO,
        called: bool = False,
        picture: bool = False,
        heard: str = "",
        requested: bool = False,
    ) -> None:
        self._on = on
        self._asked = asked
        self._earlier = earlier
        self._alert = alert
        self._called = called
        self._picture = picture
        self._heard = heard
        self._requested = requested
        self._replaced: set[Kind] = set()
        self._how = self._again = False

    def check(self, sentence: str, before: str) -> str:
        """The sentence, and the truth after it if it has a claim."""
        words = sentence.strip()
        if not self._on or not words or words in self._heard:
            return sentence
        kind = find_claim(sentence, before, called=self._called, picture=self._picture)
        if kind is None or (kind is Kind.PERSON and self._requested and _CONTACTS_YOU.search(sentence)):
            return sentence
        only = _ONLY_A_CLAIM.fullmatch(words.replace("\u2019", "'")) is not None
        truth = self._truth(kind)
        start = sentence[: len(sentence) - len(sentence.lstrip())]
        if not only:
            if not truth:
                return sentence
            return f"{sentence.rstrip()}{'' if words[-1] in '.!?' else '.'} Correction: {truth}"
        if not truth or kind in self._replaced:
            return ""
        self._replaced.add(kind)
        return start + truth

    def _truth(self, kind: Kind) -> str:
        if kind is Kind.SERVICES:
            return NOT_CALLED
        if self._asked():
            return ""  # PersonRequest says it
        self._how = True
        alert = self._alert()
        if alert is Alert.NO and self._earlier is not Earlier.NO:
            alert = Alert.UNKNOWN
        self._again = alert is not Alert.NO
        return {Alert.NO: NOT_SENT, Alert.UNKNOWN: NOT_KNOWN, Alert.SENT: SENT_EARLIER}[alert]

    def end(self, said: str) -> str:
        """The last words of the reply. A reply is never empty."""
        if self._on and not said.strip():
            return CONTACT
        if self._how and not HOW_TO_ASK.search(said):
            return " " + (SEND_AGAIN if self._again else outage.ASK_PERSON)
        return ""
