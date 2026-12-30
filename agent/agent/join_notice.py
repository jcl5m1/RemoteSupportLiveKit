"""The caller hears who joins, and can end the call by voice (#2624).

A supporter can join with a join code and a name, without sign-in. The caller
often cannot see the screen, so the agent says the name and "not verified" as
soon as the person is in the room. This is fixed text, not LLM output:

* The name is untrusted. It is not in the prompt, the chat context or the
  transcript, and ``spoken_name`` removes what could change the sentence.
* "Not verified" comes before and after the name, and the caller cannot
  interrupt it by accident.
* **It fails closed.** A supporter without sign-in can send no sound, picture or
  data before the notice is over: the backend gives a room token without that right,
  and the agent gives the right after the notice. Without a working speech service,
  the agent plays a recorded clip. If that also fails, the supporter goes out.
* The right to speak ends with the connection. LiveKit gives the client a token that
  still has it, so the agent takes it away at each new connection.
* The words of the caller stop the notice, and the AI answers them (#2755). Then the
  complete notice plays again, before the supporter can speak. After 2 stops or 30 s it
  plays to its end, so that a television cannot keep the supporter out.
* A supporter with a bad connection must not hurt the caller: there is one notice
  for each person, it stops when the person leaves, and it never closes the call.
  Its audio is made once. A supporter who joins too often goes out.

"Hang up" and "End the call" work at any time, in every mode and with the AI off.
"""

from __future__ import annotations

import asyncio
import enum
import itertools
import logging
import re
import time
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from difflib import SequenceMatcher
from pathlib import Path
from typing import NamedTuple

from livekit import rtc
from livekit.agents import llm, tts, utils
from livekit.agents.types import APIConnectOptions
from livekit.agents.voice import SpeechHandle

from . import UNVERIFIED_SUPPORT_PREFIX
from .state import SessionState

logger = logging.getLogger("support-agent.join")

# The caller's app or screen reader speaks first; do not talk at the same time.
NOTICE_DELAY_SECONDS = 2.0
SPEECH_TIMEOUT_SECONDS = 8.0
CONFIRM_SECONDS = 12.0
# The same question at most so many times, one after the other: the caller possibly
# talks to the supporter. "Hang up" works at any time.
MAX_QUESTIONS = 3
# So long after our text, speech-to-text can still give its echo.
ECHO_SECONDS = 6.0
NOTICE_ECHO_SECONDS = 10.0
MAX_SPOKEN_NAME = 40
# A new connection of one supporter in 60 s. More is no bad connection: it only
# keeps the agent busy, so that it cannot listen to the caller.
MAX_JOINS_PER_MINUTE = 5
# The caller's words can stop the notice so many times, in this time.
# With the last complete notice, a supporter waits about 30 s, also beside a television.
MAX_NOTICE_STOPS = 2
NOTICE_STOP_SECONDS = 20.0
# Then the notice waits for the answer: until it is quiet, or no answer came. It does not
# cut off an answer that plays: it can be the advice for a danger (outage.py).
QUIET_AFTER_ANSWER_SECONDS = 1.0
NO_ANSWER_SECONDS = 6.0
MAX_ANSWER_SECONDS = 20.0
# After the notice: the caller still speaks, speech-to-text has not finished, the SDK has
# not ended the turn.
MAX_WORDS_SECONDS = 8.0
TEXT_SECONDS = 4.0
TURN_SECONDS = 3.0
LATE_SECONDS = 15.0  # for the turn that began before the supporter could speak
MAX_OPEN_SECONDS = 60.0  # older words get no answer
# With a supporter without sign-in in the call, the agent tells the backend that it
# is there. BEAT_LOST_SECONDS is in the backend (services/agent_watch.py).
BEAT_SECONDS = 1.0

NOT_VERIFIED_LOG = "Not verified. A person without sign-in joined the call as your supporter."
VERIFIED_LOG = "A supporter with sign-in joined the call."
_NOTICE_END = (
    "This name is not verified. If you do not know them, say hang up, and I will end the call."
)
# The words of the recorded clip (made with Kokoro, voice af_heart).
CLIP = Path(__file__).with_name("assets") / "not_verified.ogg"
CLIP_TEXT = f"{NOT_VERIFIED_LOG} The name they typed is on the screen. {_NOTICE_END}"
CONFIRM_TEXT = "Do you want to end the call? Say yes."
GOES_ON_TEXT = "The call goes on."
ENDING_TEXT = "Ending the call."

# --- "end the call" -----------------------------------------------------


class EndRequest(enum.IntEnum):
    NO = 0
    ASK = 1  # possibly: ask the caller
    YES = 2


_PERSON = (
    r"(?:him|her|them|it|this(?: (?:man|woman|person|guy|caller|one))?"
    r"|that(?: (?:man|woman|person|guy|caller|one))?)"
)
_CALL = r"(?:the|this|my) (?:phone )?(?:call|line)"
_STRONG = (
    rf"(?:(?:end|stop|finish|close) {_CALL}|disconnect (?:me|the call)"
    rf"|(?:hang up|hangup)(?: (?:the call|the phone|on {_PERSON}))?)"
)
# Only people: "take it out" and "get rid of it" are about things.
_HUMAN = r"(?:him|her|them|(?:this|that) (?:man|woman|person|guy|caller))"
_UNCLEAR = (
    rf"(?:(?:cut|drop|leave|terminate|quit)(?: off)? {_CALL}|disconnect {_PERSON}"
    rf"|get {_HUMAN} (?:off|out of) {_CALL}|kick {_HUMAN} (?:off|out)|get rid of {_HUMAN})"
)
_ONLY_STRONG = re.compile(rf"{_STRONG}(?: {_STRONG})*")
_ONLY_UNCLEAR = re.compile(rf"{_UNCLEAR}(?: {_UNCLEAR})*")
# Without punctuation: "I don't know them hang up". The phrase must be at the end:
# "I hang up my coat" is an ordinary sentence.
_AT_THE_END = re.compile(
    r"(.+?) (?:(?:please|can you|could you|will you|would you|just|so|then|now) )*"
    rf"(?:({_STRONG})|{_UNCLEAR})(?: {_STRONG}| {_UNCLEAR})*"
)
# "Hang up I don't know them."
_AT_THE_START = re.compile(
    rf"(?:{_STRONG}|{_UNCLEAR}) ((?:please |because )?(?:i|we|who|never|this|he|she)\b.*)"
)
# "End call" is the name of the button, which a screen reader says aloud.
# Speech-to-text often writes "in the call" or "and the call" for "end the call".
# So the notice tells the caller to say "hang up".
_WEAK = frozenset({"end call", "and the call", "in the call", "end the", "disconnect"})
_LEAD = re.compile(
    r"^(?:um+|uh+|er+|ah|oh|well|so|and|then|yes|yeah|yep|no|hey|hi|ok|okay|stop|wait|please|just"
    r"|now|assistant|agent|ai|let's|let us|go ahead and|i said"
    r"|(?:can|could|would|will) (?:you|we|i)"
    r"|i (?:do )?(?:want|need|wish) (?:you )?to|i(?:'d| would) like (?:you )?to)\s+"
)
_TAIL = re.compile(
    r"\s+(?:please|now|right now|right away|at once|already|quickly|immediately|assistant|agent|for me|thanks|thank you|yes)$"
)
_POLITE = re.compile(r"\b(?:can|could|would|will) you\b|\bplease\b")
_NEGATION = r"(?:don't|dont|do not|not|never|won't|can't|cannot|shouldn't|didn't|did not)"
_ENDS_NEGATED = re.compile(rf"\b{_NEGATION}$")
_ONLY_NEGATED = re.compile(_NEGATION)
# The word before the phrase gives it another meaning: "he had to hang up".
_OTHER_MEANING = re.compile(
    rf"\b(?:{_NEGATION}|to|if|when|will|would|did|does|do|should|must|may|might|always|say|said|can|could"
    r"|says|i|you|they|we|he|she|people|who|the|a|my)$"
)
# "The name is hang up", but also "I don't know who that is hang up".
_MAYBE_OTHER_MEANING = re.compile(r"\b(?:is|are|that|which)$")
# The caller does not know the person: then "hang up" at the end is clear.
_STRANGER = re.compile(
    rf"\b{_NEGATION} (?:really |even )?(?:know|trust|want|recogni[sz]e)\b|\bwho (?:is|are)\b"
    r"|\bnever heard\b|\bstranger\b|\bwrong person\b|\bnot (?:my|the)\b"
)

# --- the answer to "Do you want to end the call? Say yes." ---------------
#
# An answer is only words about this question, from the phrases below. All other words
# ("There is a fire", "Yes, he is in my house", each other language) are for the AI
# (#2751). So the phrases need no list of emergencies. If in doubt, leave a phrase out:
# the call goes on, and the caller can say "hang up" again.


class Answer(enum.Enum):
    YES = "yes"
    NO = "no"
    UNCLEAR = "unclear"  # ask again
    NONE = "none"  # noise, or the question from the speaker of the phone: wait
    OTHER = "other"  # not about the question


_NOISE = r"(?:um+|uh+|er+|erm|ah+|oh+|hm+|mm+)"
_WHO = (
    r"(?:him|her|them|it|(?:this|that|the)"
    r"(?: (?:man|woman|person|guy|caller|one|supporter|name|voice))?)"
)
_PERSON = r"(?:him|her|them|(?:this|that|the) (?:man|woman|person|guy|caller|one|supporter|name))"
_IS = r"(?:(?:he|she|it|this|that|they|who)(?:'s| is| was|'re| are))"
_KIN = (
    r"(?:(?:my|a|the) (?:\w+ )?(?:friend|son|daughter|husband|wife|partner|mother|father|mom|dad"
    r"|brother|sister|neighbou?r|helper|nurse|doctor|colleague|supporter|family))"
)
# "Yes", and words that change nothing.
_YES = r"(?:yes|yeah|yep|yup|yea|yah)"
_AGREE = (
    rf"(?:{_YES}|{_NOISE}|well|so|and|then|but|because|really|actually|sure|ok|okay|please|thanks"
    r"|thank you|now|right now|right|immediately|just|of course|absolutely|definitely"
    r"|correct|exactly|all right|alright|affirmative|go ahead|you can|i think so|i do|do it|do that"
    r"|let's do (?:it|that)|i (?:do )?want (?:to|that|it)|i(?:'d| would) like (?:to|that)|i would"
    r"|(?:i'm|i am) sure|that(?:'s| is) (?:right|correct|what i want)|i sa(?:id|y)"
    r"|sir|ma'am|hey|assistant|agent)"
)
# The caller does not know or want the person.
_NOT_KNOWN = (
    rf"(?:(?:(?:i|we) )?(?:(?:really|still) )?{_NEGATION}(?: (?:really|even|think i|actually|ever))*"
    rf" (?:know|trust|recogni[sz]e|want|like|believe) (?:{_PERSON}"
    r"|who (?:he|she|it|this|that|they|him|her)(?: (?:is|are|was))?)(?: at all| anymore| here)?"
    rf"|(?:(?:i|we) )?{_NEGATION} want to (?:keep talking|continue|stay|wait|(?:talk|speak)(?: (?:to|with) {_WHO})?)"
    rf"|{_NEGATION} let {_PERSON} (?:talk|speak|stay)"
    r"|(?:i have )?no (?:idea|clue)(?: who (?:he|she|it|this|that|they)(?: is| are)?)?"
    r"|(?:i'm |i am )?not sure who (?:he|she|it|this|that|they)(?: is| are)?"
    rf"|(?:{_IS} )?not {_KIN}|(?:he|she|it|that|they) (?:isn't|aren't) {_KIN}"
    rf"|{_IS} (?:a stranger|the wrong person)|never heard of {_WHO})"
)
# Not "disconnect it": that can be a cable.
_END_IT = (
    rf"(?:(?:{_STRONG}|(?!disconnect (?:it|this|that)$|disconnect (?:it|this|that) ){_UNCLEAR}"
    r"|end call|and the call|disconnect(?! (?:it|this|that)\b)|end (?:it|this|that))"
    r"(?: right away| at once| already| immediately| quickly)?)"
)
# About the question, but not clear.
_NEGATED_END = (
    rf"(?:(?:i )?{_NEGATION} (?:(?:please|ever|you|just|want to|want you to) )*"
    rf"(?:{_END_IT}|stop (?:it|this|that))|(?:i )?{_NEGATION} (?:do|want) (?:it|that|this))"
)
_REFUSE = rf"(?:{_NEGATED_END}|no|nope|nah|not|not (?:now|yet)|(?:please )?(?:don't|do not))"
_WAIT = (
    r"(?:(?:keep|leave) (?:the call|it)(?: going| on| open)?|keep (?:going|talking)|continue|stay"
    r"|(?:continue|stay (?:on|in)) (?:the|this) (?:call|line|phone)|wait|hold on"
    r"|(?:wait |just |in )?(?:a|one) (?:moment|minute|second)|(?:maybe )?later|maybe|perhaps"
    r"|(?:after|when|until) (?:we|i) (?:finish|are done|am done|are finished|am finished)"
    r"|i want to (?:keep talking|continue|stay|talk|wait)"
    r"|(?:stop|disconnect) (?:it|this|that)|right away|all right|alright|(?:don't|do not) wait"
    rf"|(?:i |we )?{_NEGATION} (?:know|trust|like|believe) (?:it|this|that)"
    rf"|(?:i|we) (?:do )?(?:know|trust|like) {_WHO}|{_IS} (?:fine|okay|ok|{_KIN})"
    rf"|(?:he|she|they|let {_WHO}) (?:(?:can|should|may) )?(?:stay|talk|speak))"
)
# "Go on" only alone: "I don't want to go on" is not about the call.
_WHAT = (
    r"(?:go on|what|what (?:did you say|do you mean|was that|is that|question)|pardon|excuse me|sorry"
    r"|(?:(?:can|could) you )?(?:repeat|say) (?:that|it)(?: again)?|again|i mean|huh|mhm"
    rf"|who is {_WHO}|who(?:'s| is) (?:this|that)|who|hello|hi|i (?:don't|do not) know|bye|goodbye|bye bye"
    r"|i(?:'m| am) not sure)"
)
_CLEAR = rf"(?:{_AGREE}|{_NOT_KNOWN}|{_END_IT})"
_ANY = rf"(?:{_CLEAR}|{_REFUSE}|{_WAIT}|{_WHAT})"
_IS_CLEAR = re.compile(rf"{_CLEAR}(?: {_CLEAR})*")
_IS_ANSWER = re.compile(rf"{_ANY}(?: {_ANY})*")
_IS_NOISE = re.compile(rf"{_NOISE}(?: {_NOISE})*")
_STARTS_YES = re.compile(rf"(?:(?:{_NOISE}|well|so|oh|hey|assistant|agent|i sa(?:id|y)) )*{_YES}\b ?")
# Not a phrase above: "I don't want to go on" is not about the call.
_ONLY_NO = re.compile(r"(?:(?:no|nope|nah) )*(?:please )?i (?:don't|do not)(?: want to)?")
_STARTS_NO = re.compile(rf"(?:(?:{_NOISE}|well|so) )*(?:no|nope|nah)\b(?! idea)")
_ENDS_NO = re.compile(r"(?:no|nope|absolutely not|of course not)(?: thanks| thank you)?$")
_HAS_NEGATED_END = re.compile(rf"\b{_NEGATED_END}\b|(?:^|please )(?:don't|do not)$")
# "No, go ahead" and "No, end it" say two things.
_BUT_DO = re.compile(r"\b(?:do it|do that|go ahead|i do|end (?:it|this|that))\b")
# Without "yes", only a complete answer with polite words around it. "No, okay" is none.
_POLITE_WORD = rf"(?:{_NOISE}|please|thanks|thank you|hey|assistant|agent|well|so|then|now|i sa(?:id|y))"
_YES_WORD = (
    r"(?:sure|ok|okay|i do|do it|do that|let's do (?:it|that)|(?:i want to )?end it"
    r"|correct|right|of course|absolutely|definitely|go ahead|exactly|affirmative|please do)"
)
_ONLY_YES = re.compile(
    rf"(?:{_POLITE_WORD} )*{_YES_WORD}(?: (?:{_YES_WORD}|{_POLITE_WORD}))*"
)
# "Yes, but ...": the sentence is not over.
_CUT_OFF = re.compile(r"\b(?:but|because|and|so|then|just)$")
# A request to end the call that says nothing else. Only this ends the call.
_ASKING = (
    rf"(?:{_CLEAR}|no|stop|wait|(?:can|could|would|will) (?:you|we)|let's|i (?:want|need|wish) you to"
    r"|i need to|go ahead and|do not worry|who is (?:this|that)|for me|(?:i )?(?:don't|do not) want (?:this|that|it)|right this second)"
)
_ONLY_END = re.compile(rf"{_ASKING}(?: {_ASKING})*")
_DIRECT = re.compile(rf"\b{_STRONG}\b")
MAX_ANSWER_WORDS = 25


# The words of a frightened caller. Next to a direct "hang up", they change nothing, but
# only with a supporter without sign-in. A short closed list: "fire", "blood" or an
# illness are never in it, because these words are for the AI.
_HE_IS = r"(?:(?:he|she|it|this|that)(?:'s| is)|they(?:'re| are))"
_FEAR = re.compile(
    # Speech-to-text often writes "helps" or "helped" for "Help!" before "Hang up!".
    r"\b(?:(?:please )?help(?:s|ed)?(?: me)?(?: please)?|quick(?:ly)?|hurry(?: up)?"
    r"|oh my god|oh god|for god's sake|stop it|good ?bye|bye(?: bye)?"
    rf"|(?:he|she|they) (?:scares?|frightens?) me|{_HE_IS} (?:scaring|frightening) me"
    r"|(?:i'm|i am) (?:(?:so|very|really) )?(?:scared|afraid|frightened)(?: of (?:him|her|them))?"
    rf"|{_HE_IS} (?:a )?(?:scam|scammers?))\b",
    re.IGNORECASE,
)
# Our question from the speaker of the phone. Without "say", the "yes" is possibly ours.
_QUESTION_CUT = re.compile(r"(?:do )?you want to end the call (?!say yes\b)(.+)")


def _has_other_signs(text: str) -> bool:
    """Digits, or letters that are not ASCII: ``_words`` does not keep them."""
    return any(ch.isdigit() or (ch.isalpha() and not ch.isascii()) for ch in text)


def _only_end(text: str) -> bool:
    words = _words(text)
    return (
        not _has_other_signs(text)
        and len(words.split()) <= MAX_ANSWER_WORDS
        and _ONLY_END.fullmatch(words) is not None
    )


def _without_fear(text: str) -> str:
    """ "Help! Hang up!" is "Hang up!". With other words, the text stays as it is."""
    rest = _FEAR.sub(" ", text.replace("\u2019", "'"))
    return rest if _DIRECT.search(_words(rest)) and _only_end(rest) else text


def _own_words_removed(words: str) -> str:
    """Without the agent's question, which the phone can hear from its own speaker."""
    question = _words(CONFIRM_TEXT).split()
    for start in range(len(question) - 1):  # each end of the question: "... say yes"
        end = " ".join(question[start:])
        if words == end or words.startswith(f"{end} "):
            return words[len(end) :].strip()
    return words


def _is_part(words: str, text: str) -> bool:
    """Words from the speaker of the phone: a part of our text, with at most one wrong
    word. Not with a word more: that can be the caller."""
    heard, own = words.split(), _words(text).split()
    size = len(heard)
    if size < 2:
        return False
    for start in range(len(own) - size + 1):
        part = own[start : start + size]
        wrong = [i for i in range(size) if heard[i] != part[i]]
        if not wrong:
            return True
        # Not the first or the last word: that can be the caller ("fire, end the call").
        # But the last word of our text can be wrong: "say guess".
        inside = 0 < wrong[0] < size - 1 or (wrong[0] == size - 1 and start + size == len(own))
        if len(wrong) == 1 and size >= 3 and inside:
            return True
    return False


def _without_own_text(text: str, spoken: Iterable[str]) -> str:
    """Without our own texts at the start, if more words follow."""
    sentences = [s for own in spoken for s in re.findall(r"[^.?]+", own)]
    found = True
    while found:
        found = False
        for sentence in sentences:
            match = re.match(rf"\W*{re.escape(sentence.strip())}\b\W*", text, re.IGNORECASE)
            if match is not None:
                text, found = text[match.end() :], True
    return text


def answer_to_question(text: str, clear: EndRequest) -> Answer:
    """``clear`` is the ``end_request`` of the text."""
    if _has_other_signs(text):  # "911", another language
        return Answer.OTHER
    words = _words(text)
    words = _own_words_removed(words)
    if not words or _IS_NOISE.fullmatch(words):
        return Answer.NONE
    short = len(words.split()) <= MAX_ANSWER_WORDS
    about = short and _IS_ANSWER.fullmatch(words) is not None
    if (yes := _STARTS_YES.match(words)) is not None:
        if _HAS_NEGATED_END.search(words):
            return Answer.UNCLEAR if about else Answer.OTHER
        if clear is EndRequest.YES and _only_end(words):
            return Answer.YES
        if not about:
            return Answer.OTHER
        rest = words[yes.end() :]
        is_clear = not rest or (_IS_CLEAR.fullmatch(rest) and not _CUT_OFF.search(rest))
        return Answer.YES if is_clear else Answer.UNCLEAR
    if (clear is EndRequest.YES and _only_end(words)) or _ONLY_YES.fullmatch(words):
        return Answer.YES
    if _is_part(words, CONFIRM_TEXT):
        return Answer.NONE
    if _ONLY_NO.fullmatch(words):
        return Answer.NO
    if not about:
        return Answer.OTHER
    if _STARTS_NO.match(words) and _BUT_DO.search(words) and not _HAS_NEGATED_END.search(words):
        return Answer.UNCLEAR
    if _STARTS_NO.match(words) or _ENDS_NO.search(words) or _HAS_NEGATED_END.search(words):
        return Answer.NO
    if clear is EndRequest.ASK and _only_end(words) and not _not_clear(words):
        return Answer.YES  # "Disconnect.", "Kick him out."
    return Answer.UNCLEAR


def _words(text: str) -> str:
    return " ".join(re.findall(r"[a-z']+", text.lower().replace("\u2019", "'")))


def _core(words: str) -> str:
    """Without the polite words around it. Look for the phrase before each step:
    "stop the call" starts with a lead word."""
    while not (_ONLY_STRONG.fullmatch(words) or _ONLY_UNCLEAR.fullmatch(words)):
        shorter = _TAIL.sub("", words)
        if shorter == words:
            shorter = _LEAD.sub("", words)
        if shorter == words:
            break
        words = shorter
    return words


def _clause_request(words: str) -> EndRequest:
    """One part of a sentence, without punctuation."""
    core = _core(words)
    if _ONLY_STRONG.fullmatch(core):
        return EndRequest.YES
    if words in _WEAK or core in _WEAK or _ONLY_UNCLEAR.fullmatch(core):
        return EndRequest.ASK
    match = _AT_THE_START.fullmatch(core)
    if match is not None and _STRANGER.search(match[1]):
        return EndRequest.ASK
    match = _AT_THE_END.fullmatch(core)
    if match is None or _OTHER_MEANING.search(match[1]):
        return EndRequest.NO
    stranger = _STRANGER.search(match[1])
    if _MAYBE_OTHER_MEANING.search(match[1]):
        return EndRequest.ASK if stranger else EndRequest.NO
    return EndRequest.YES if stranger and match[2] is not None else EndRequest.ASK


def end_request(text: str) -> EndRequest:
    """Does the caller ask to end the call? A clear request is a sentence of its
    own, with polite words around it, or comes after "I don't know them". "Do not
    hang up" is not a request. If the words can have another meaning, the agent
    asks."""
    found = EndRequest.NO
    text = text.lower().replace("\u2019", "'")
    if re.search(r"\bbutton\b|\bdouble.?tap\b", text):
        return EndRequest.NO  # the screen reader of the caller
    for sentence, mark in re.findall(r"([^.!?;]+)([.!?;]*)", text):
        only_lead_words = True
        stranger = False
        before = ""
        for clause in sentence.split(","):
            words = _words(clause)
            if not words:
                continue
            result = _clause_request(words)
            if result is EndRequest.YES:
                question = "?" in mark and not _POLITE.search(words)
                if question or not (only_lead_words or stranger):
                    result = EndRequest.ASK
            if _ENDS_NEGATED.search(before):
                # "Don't, hang up": no. "No, I don't, hang up": ask.
                only_no = _ONLY_NEGATED.fullmatch(_core(before))
                result = EndRequest.NO if only_no else min(result, EndRequest.ASK)
            found = max(found, result)
            only_lead_words = only_lead_words and _core(f"{words} x") == "x"
            stranger = stranger or bool(_STRANGER.search(words))
            before = words
    return min(found, EndRequest.ASK) if _not_clear(_words(text)) else found


# "I don't know them" is the only negation in a clear request.
_ANY_NEGATION = re.compile(rf"\b(?:{_NEGATION}|\w+n't)\b")
_DOUBT = re.compile(r"\b(?:if|when|unless|until|before|after)\b")


def _not_clear(words: str) -> bool:
    rest = _STRANGER.sub("", words)
    # "No, hang up" is clear, "Hang up? No." is not.
    last = max((m.end() for m in re.finditer(rf"\b(?:{_STRONG})\b", rest)), default=0)
    return bool(
        _ANY_NEGATION.search(rest)
        or _DOUBT.search(rest)
        or re.search(r"\b(?:no|wait|not)\b", rest[last:])
    )


# Any words about the end of a call. While a supporter without sign-in is there,
# the agent asks about each sentence with such words that is not a clear request: a
# question too much is fine, silence is not. So the rules above need no more cases.
_END_WORDS = re.compile(
    r"\b(?:hang(?:s|ing)? (?:\w+ ){0,2}up|hung up|hangup|hang app|disconnect\w*"
    r"|(?:end|stop|leav|finish|clos|cut|drop|terminat|quit)\w*(?: \w+){0,3} call(?:ing)?\b"
    r"|(?:and|in the) call$|^end (?:it|this|that)$"
    r"|(?:end|stop) (?:it|this|that) (?:now|please)|(?:want|like) to (?:end|stop) (?:it|this|that)"
    r"|(?:get|getting|got) rid of|go away|get out|(?:kick|remove|throw|send|make|get) (?:him|her|them|that|this)\b"
    r"|(?:don't|do not) (?:know|trust|want) (?:him|her|them)\b)"
)


def has_end_words(text: str) -> bool:
    words = _words(text)
    # Not the agent's own words from the speaker of the phone, but what comes after.
    if len(words.split()) >= 6 and any(words in _words(t) for t in (CLIP_TEXT, CONFIRM_TEXT)):
        return False
    for own in (
        "if you do not know them say hang up and i will end the call",
        "say hang up and i will end the call",
        _words(CONFIRM_TEXT),
    ):
        words = words.replace(own, " ")
    return bool(_END_WORDS.search(words))


# The notice without the name: the person typed it, and it could be a word of the caller.
_NOTICE_WORDS = f"{_words(CLIP_TEXT)} | the name they typed is | they typed a name that i cannot read"


def _is_notice_echo(words: str) -> bool:
    """A part of the notice, from the speaker of the phone, also with wrong words."""
    if f" {words} " in f" {_NOTICE_WORDS} ":
        return True
    heard = words.split()
    if words.startswith("the name they typed is ") and len(heard) <= 10:
        return True
    match = SequenceMatcher(None, heard, _NOTICE_WORDS.split(), autojunk=False)
    same = sum(b.size for b in match.get_matching_blocks() if b.size >= 2)
    # "If you do not help me I will die" has two thirds of its words from the notice.
    return same >= 3 and same >= 0.7 * len(heard)


# One or two words of the caller inside our own words. Others there are an error of
# speech-to-text.
_SHORT = re.compile(rf"fire|911|{_STRONG}|{_FEAR.pattern}")


def _without_notice(text: str, name: str = "") -> str:
    """The caller's own words, if the text also has a part of the notice from the speaker
    of the phone: "... joined the call. There is a fire. The name they typed is ..."

    The person typed the name, and it can be a sentence of the caller ("Hang up"). So it is
    an echo only directly after "The name they typed is"."""
    if said := re.findall(r"[\w']+", name):
        pattern = r"\W+".join(map(re.escape, said))
        text = re.sub(rf"(\btyped is)\W+{pattern}\b", r"\1", text, flags=re.IGNORECASE)
    # Speech-to-text often writes our "do not" as "don't".
    text = re.sub(r"\b(if you) don['\u2019]t (know them)\b", r"\1 do not \2", text, flags=re.IGNORECASE)
    notice = _NOTICE_WORDS
    heard = list(re.finditer(r"[\w']+", text.lower().replace("\u2019", "'")))
    own = re.findall(r"[\w']+", notice.lower())
    kept = [True] * len(heard)

    def mark(start: int, end: int, smallest: int) -> None:
        part = [m[0] for m in heard[start:end]]
        blocks = SequenceMatcher(None, part, own, autojunk=False).get_matching_blocks()
        best = max(blocks, key=lambda b: b.size)
        if best.size < smallest:
            return
        first = start + best.a
        kept[first : first + best.size] = [False] * best.size
        mark(start, first, 3)
        mark(first + best.size, end, 3)

    mark(0, len(heard), 5)
    if all(kept):
        return text
    parts = []
    for ours, group in itertools.groupby(range(len(heard)), key=lambda n: not kept[n]):
        run = list(group)
        start, end = heard[run[0]].start(), heard[run[-1]].end()
        before, after = text[:start].rstrip(), text[end:].lstrip()
        sentence = (not before or before[-1] in ".!?") and (not after or after[0] in ".!?")
        # One or two words in a sentence of ours are an error of speech-to-text. Often it
        # does not know the name: "The name they typed is day in a fox."
        wrong_name = len(run) <= 4 and re.search(r"\btyped is$", before, re.IGNORECASE)
        words = " ".join(heard[n][0] for n in run)
        # Without the "say" of our text, it is not clear who said this.
        ours = ours or (words == "hang up" and re.search(r"\bknow them\W*$", before, re.IGNORECASE))
        if not ours and not wrong_name and (len(run) >= 3 or sentence or _SHORT.fullmatch(words)):
            parts.append(text[start:end])
    return ". ".join(parts)


# "Say hang up, and I will end the call", also with a wrong word.
_NOTICE_END_WORDS = re.compile(
    r"\bsay hang up(?: and (?:i )?(?:\w+ )?end the call)?\b|\bi \w+ end the call\b"
    r"|\byou (?:do not|don't) know them hang up\b"
    # "This name is not- End the call.": the "not" is ours.
    r"|\bthis name is not\b"
)


def _end_words_in_echo(text: str) -> bool:
    """An echo of the notice, and one more "end the call". It is not sure who said it, so
    this is only a reason to ask."""
    words = _NOTICE_END_WORDS.sub(" ", _words(text))
    return _DIRECT.search(words) is not None and not _HAS_NEGATED_END.search(words)


# --- the notice ---------------------------------------------------------


def spoken_name(raw: str) -> str:
    """Only words: without punctuation, a name cannot make a new sentence. It
    also cannot say that it is verified. (The backend refuses such names; this
    is the second check.)"""
    chars = [
        ch if unicodedata.category(ch)[0] in "LMN" or ch in "'\u2019-" else " "
        for ch in unicodedata.normalize("NFKC", raw)
    ]
    name = " ".join("".join(chars).split())
    words = [re.sub(r"[\W_]", "", w) for w in name.lower().split()]
    if any(re.search("verif|veryf", w) for w in words):
        return ""
    # Also "veri fied": the voice reads it as one word. (Not a search in the joined
    # text: "Oliver Ifill" is a name.)
    joined = {"".join(words[i:j]) for i in range(len(words)) for j in range(i, len(words) + 1)}
    if joined & {"verified", "veryfied", "verifies", "signedin"}:
        return ""
    return name[:MAX_SPOKEN_NAME].strip()


def notice_text(name: str, *, verified: bool) -> str:
    said = spoken_name(name)
    if verified:
        return f"{said or 'A supporter'} joined the call. This supporter is signed in."
    named = f"The name they typed is {said}." if said else "They typed a name that I cannot read."
    return f"{NOT_VERIFIED_LOG} {named} {_NOTICE_END}"


async def synthesize(engine: tts.TTS, text: str) -> list[rtc.AudioFrame]:
    """All the audio of ``text``, or an error. Unlike the agent's normal voice, it
    never falls back to tones."""
    options = APIConnectOptions(max_retry=0, timeout=SPEECH_TIMEOUT_SECONDS)
    if engine.capabilities.streaming:
        stream = engine.stream(conn_options=options)
        stream.push_text(text)
        stream.end_input()
    else:
        stream = engine.synthesize(text, conn_options=options)
    async with stream:
        frames = [ev.frame async for ev in stream]
    if sum(f.duration for f in frames) < 0.03 * len(text):
        raise RuntimeError("the speech service gave too little audio")
    return frames


async def clip_frames() -> list[rtc.AudioFrame]:
    return [f async for f in utils.audio.audio_frames_from_file(str(CLIP), sample_rate=24000)]


async def _iterate(frames: list[rtc.AudioFrame]) -> AsyncIterator[rtc.AudioFrame]:
    for frame in frames:
        yield frame


def _plain(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.lower()))


class _Open(NamedTuple):
    """Words of the caller that wait for an answer."""

    text: str
    final: str  # with the echo of the notice, as in the turn of the SDK
    at: float


class JoinNotice:
    def __init__(
        self,
        *,
        session,
        state: SessionState,
        sink,
        room: rtc.Room,
        speech: tts.TTS | None,
        permit_speech: Callable[[str, bool], Awaitable[object]],
        remove_supporter: Callable[[str], Awaitable[object]],
        # Does the AI answer these words? (AI off, or a support person leads: no.)
        answers: Callable[[str], bool] = lambda text: True,
        # The supporter can speak now, or not any more: ``state.supporter_waits``.
        on_gate: Callable[[], Awaitable[object]] | None = None,
        delete_room: Callable[[], Awaitable[object]],
        on_error: Callable[[BaseException], None],
        wants_person: Callable[[str], bool] = lambda text: False,
        delay: float = NOTICE_DELAY_SECONDS,
    ) -> None:
        self._session = session
        self._state = state
        self._sink = sink
        self._room = room
        self._speech = speech
        self._permit_speech = permit_speech
        self._wants_person = wants_person
        self._answers = answers
        self._on_gate = on_gate
        self._notice_speech: SpeechHandle | None = None  # while it plays or waits
        self._notice_stops = 0  # of the present notice
        self._notice_since = 0.0
        self._notice_stopped_at = 0.0
        self._notice_ended_at = 0.0
        self._notice_name = ""
        self._other_words_at = 0.0  # words for the AI while the supporter waits
        # These words, until the SDK passed the turn to the AI. It drops a turn while the
        # notice plays to its end, so the notice then gives them to the AI.
        self._open_words: list[_Open] = []
        self._final = ""  # the last text of speech-to-text, also with an echo
        self.given: str | None = None  # id of the turn that this class gave to the AI
        self._late_until = 0.0  # words that began before the supporter could speak
        self._speech_ended_at = self._text_at = 0.0  # of the caller
        self._remove_supporter = remove_supporter
        self._delete_room = delete_room
        self._on_error = on_error
        self._delay = delay
        self._ending = False
        self._confirm_until = 0.0
        self._questions = 0  # one after the other, without a clear answer
        self._asking: object | None = None  # the question that is open
        self._asked_again = False  # after "He scares me, hang up": only one time
        self._spoken: dict[str, float] = {}  # our last texts: an echo can come
        # The question and the texts after an answer, while they play or wait.
        self._answer_speeches: set[SpeechHandle] = set()
        self._answer_tasks: set[asyncio.Task] = set()
        self._end_is_sure = False
        self._claimed_until = 0.0
        self._last_words = ("", 0.0)
        self._speaking = 0  # texts that play or wait
        self._permitted: dict[str, str] = {}  # sid by identity, after the notice
        self._restore = False  # the backend possibly took a right away
        self._beat_task: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()
        self._notices: dict[str, tuple[str, asyncio.Task]] = {}  # sid, task; by identity
        self._joins: dict[str, list[float]] = {}  # by identity
        self._permissions: dict[str, asyncio.Lock] = {}  # by identity
        self._audio: dict[str, asyncio.Task[tuple[str, list[rtc.AudioFrame]]]] = {}  # by name

    def attach(self) -> None:
        @self._room.on("participant_connected")
        def _on_connect(p: rtc.RemoteParticipant) -> None:
            if p.identity.startswith("support-"):
                now = time.monotonic()
                joins = [t for t in self._joins.get(p.identity, []) if now - t < 60]
                too_often = len(joins) >= MAX_JOINS_PER_MINUTE
                # A refused join does not count, so the person can soon come back.
                self._joins[p.identity] = joins if too_often else [*joins, now]
                self._start_notice(p, too_often=too_often)
            elif p.identity == self._state.caller_identity:
                # The caller was away and could have missed it.
                self._announce_present()

        @self._room.on("participant_disconnected")
        def _on_disconnect(p: rtc.RemoteParticipant) -> None:
            if self._permitted.get(p.identity) == p.sid:
                del self._permitted[p.identity]
            sid, notice = self._notices.get(p.identity, ("", None))
            if notice is not None and sid == p.sid:  # not the notice of a newer connection
                del self._notices[p.identity]
                notice.cancel()
            self._update_gate()
            if self._open_words and not self._state.supporter_waits:
                self._spawn(self._answer_open_words())

        @self._session.on("user_input_transcribed")
        def _on_speech(ev) -> None:
            if ev.is_final:
                self._text_at = time.monotonic()
                self._on_words(ev.transcript or "")

        @self._session.on("user_state_changed")
        def _on_user_state(ev) -> None:
            if ev.old_state == "speaking":
                self._speech_ended_at = time.monotonic()

        self._announce_present()

    def claims(self, text: str) -> bool:
        """These words can be for this class: do not send them to the LLM. Without
        a side effect, because the LLM request can start before the end of the turn."""
        # The first two: the question is open, or the caller has just answered it.
        until = max(self._confirm_until, self._claimed_until)
        return time.monotonic() < until or self._request(text) is not EndRequest.NO

    def question_open(self) -> bool:
        """"Do you want to end the call?", or its answer: the next "yes" is for it."""
        return bool(self._answer_tasks) or time.monotonic() < self._confirm_until

    def _person_first(self, text: str) -> bool:
        """A request for a person: person_request.py takes the turn. Not while a supporter
        without sign-in is there: then the end of the call is more important."""
        return self._wants_person(text) and not self._unverified_here()

    def _request(self, text: str) -> EndRequest:
        """Outside the question. Only words that say nothing else end the call. If the
        AI answers the words, it gets each text without a direct "hang up"."""
        if self._unverified_here():
            text = _without_fear(text)
        request = end_request(text)
        words = _words(text)
        if request is not EndRequest.NO and _only_end(text):
            return request
        if request is not EndRequest.NO and self._person_first(text):
            return EndRequest.NO  # "Hang up and get me a person"
        if request is not EndRequest.NO and _DIRECT.search(words):
            return EndRequest.ASK
        if self._answers(text):
            return EndRequest.NO
        end_words = self._unverified_here() and has_end_words(text)
        return EndRequest.ASK if request is not EndRequest.NO or end_words else EndRequest.NO

    def _unverified_here(self) -> bool:
        return any(
            i.startswith(UNVERIFIED_SUPPORT_PREFIX) for i in self._room.remote_participants
        )

    def claims_turn(self) -> bool:
        """The last words of the caller were for this class: no reply to them."""
        claimed = time.monotonic() < self._claimed_until
        self._claimed_until = 0.0
        return claimed

    def _on_words(self, text: str) -> None:
        now = time.monotonic()
        before, at = self._last_words
        if self._ending and self._end_is_sure:
            return  # a clear request ends the call, whatever comes next
        spoken = [own for own, said in self._spoken.items() if now - said < ECHO_SECONDS]
        more = text
        if not _is_part(_words(text), CONFIRM_TEXT):  # that is for answer_to_question
            more = _without_own_text(text, spoken)
        if (more != text and not _words(more)) or (
            end_request(text) is EndRequest.NO
            and any(_is_part(_words(text), own) for own in spoken if own != CONFIRM_TEXT)
        ):
            return  # only the echo of our text
        self._final = text
        notice_echo = (
            self._notice_speech is not None or now - self._notice_ended_at < NOTICE_ECHO_SECONDS
        )
        if notice_echo and not (rest := _without_notice(text, self._notice_name)):
            if self._ending or self._questions >= MAX_QUESTIONS or not _end_words_in_echo(text):
                self._claim_echo(now)
            else:
                self._ask_caller(now)
            return
        if notice_echo:
            text = more = rest
        question = None if _has_other_signs(text) else _QUESTION_CUT.fullmatch(_words(text))
        text = _without_fear(more) if self._unverified_here() else more
        words = _words(text)
        clear = end_request(text)
        request = self._request(text)
        confirming = now < self._confirm_until
        # The text after an answer still plays: "Yes ... there is a fire", in two parts.
        if confirming or self._answer_tasks:
            answer = answer_to_question(text, clear)
            if question and answer_to_question(question[1], EndRequest.NO) is Answer.YES:
                answer = Answer.UNCLEAR  # "Do you want to end the call? Yes."
            if words and now - at < 4 and not _own_words_removed(f"{before} {words}"):
                answer = Answer.NONE  # "Do you want to end the call? Say", "yes"
            if (
                answer is Answer.OTHER
                and not self._asked_again
                and clear is not EndRequest.NO
                and _DIRECT.search(words)
                and not self._answers(text)
                and not self._person_first(text)
            ):
                # "He scares me, hang up", and the AI does not answer: ask one more time.
                self._asked_again = True
                answer = Answer.UNCLEAR
            if answer is Answer.OTHER:
                self._last_words = (words, now)
                self._let_through(text)
                return
            if self._ending and (answer is Answer.NO or words.startswith("wait")):
                self._stop_answers()  # "Yes ... no, wait"
                self._say_goes_on(now)
                return
        if self._ending:
            return
        if not words:
            if answer_to_question(text, clear) is Answer.OTHER:  # "911", another language
                self._claimed_until = 0.0
                self._stop_notice(text)
            return
        self._last_words = (words, now)
        if now - at < 4 and _ENDS_NEGATED.search(before):
            # "Do not ... hang up", with a pause
            clear = EndRequest.NO
            request = min(request, EndRequest.ASK) if self._unverified_here() else clear
        if confirming:
            if answer is Answer.NONE:
                self._claimed_until = now + 5
                return  # the question stays open
            request = {Answer.YES: EndRequest.YES, Answer.NO: EndRequest.NO}.get(
                answer, EndRequest.ASK
            )
            if request is EndRequest.ASK and self._questions >= MAX_QUESTIONS:
                request = EndRequest.NO
        else:
            self._questions = 0
            self._asked_again = False
        if request is EndRequest.NO and not confirming:
            if notice_echo and _is_notice_echo(words):
                self._claim_echo(now)
                return
            self._claimed_until = 0.0  # "No." and more words in the same turn
            if answer_to_question(text, clear) is Answer.OTHER:
                self._stop_notice(text)
            return
        self._confirm_until = 0.0
        self._asking = None
        logger.info("the caller possibly asked to end the call: %s", request.name)
        if request is EndRequest.YES:
            self._claimed_until = now + 5
            self._ending = True
            # Only an answer can go on with other words.
            self._end_is_sure = not confirming or clear is EndRequest.YES
            self._spawn_answer(self._end_call())
        elif request is EndRequest.ASK:
            self._ask_caller(now)
        else:
            self._say_goes_on(now)

    def _ask_caller(self, now: float) -> None:
        self._claimed_until = now + 5
        self._questions += 1
        self._confirm_until = now + CONFIRM_SECONDS
        self._asking = question = object()
        self._stop_notice()
        self._spawn_answer(self._ask(question))

    def _claim_echo(self, now: float) -> None:
        """Not a turn, but the caller's own words in the same turn count more."""
        if now - self._notice_stopped_at > 5 and not self._open_words:
            self._claimed_until = now + 5

    def _spawn_answer(self, coro) -> None:
        task = self._spawn(coro)
        self._answer_tasks.add(task)
        task.add_done_callback(self._answer_tasks.discard)

    def _say_goes_on(self, now: float) -> None:
        self._claimed_until = now + 5
        self._spawn_answer(self._say(GOES_ON_TEXT, answer=True))

    def _stop_answers(self) -> None:
        """Close the question and stop its texts. The SDK drops a turn while a speech
        plays that cannot be interrupted. Not a notice about a supporter."""
        self._confirm_until = self._claimed_until = 0.0
        self._asking = None
        self._questions = 0
        self._asked_again = False
        if self._ending:
            self._ending = False
            self._notice_again()  # the end of the call had stopped it
        for speech in self._answer_speeches:
            if not speech.done():
                speech.allow_interruptions = True
                speech.interrupt()
        self._answer_speeches = set()
        for task in list(self._answer_tasks):
            task.cancel()
        self._answer_tasks = set()

    def _let_through(self, text: str) -> None:
        """The caller speaks about something else: the call goes on, and the turn takes
        its normal way (main.py)."""
        logger.info("no answer to the question: the words are a normal turn")
        self._stop_answers()
        self._stop_notice(text)
        if not self._answers(text) and not self._person_first(text):
            # Nobody answers, so say that the question is over. Not before the text about
            # a support person: the SDK drops a turn while this speech plays.
            self._spawn_answer(self._say(GOES_ON_TEXT, answer=True))

    def _stop_notice(self, text: str | None = None) -> None:
        """The caller speaks: the notice stops and plays again later (``_announce``).
        ``text``: only if the AI answers these words. None: for our own question."""
        now = time.monotonic()
        if not self._state.supporter_waits or (text is not None and not self._answers(text)):
            return
        self._other_words_at = now
        if text is not None:
            self._open_words.append(_Open(text, self._final, now))
        speech = self._notice_speech
        if (
            speech is None
            or speech.done()
            or self._notice_stops >= MAX_NOTICE_STOPS
            or now - self._notice_since > NOTICE_STOP_SECONDS
        ):
            return
        logger.info("the caller speaks: the notice stops and plays again")
        self._notice_stops += 1
        self._notice_stopped_at = now
        speech.allow_interruptions = True  # else the SDK drops the turn
        speech.interrupt()

    async def _wait_for_answer(self) -> None:
        """Until the AI answered the last words of the caller."""
        start = now = quiet_since = time.monotonic()
        # Also a television speaks without end: later, wait only for an answer that comes.
        patient = max(self._notice_since + NOTICE_STOP_SECONDS, start + NO_ANSWER_SECONDS)
        answered = False
        while now < start + MAX_ANSWER_SECONDS and not self._ending:
            speech = self._session.current_speech
            answered = answered or speech is not None
            state = self._session.agent_state
            caller_speaks = self._session.user_state == "speaking"
            if caller_speaks and now > patient and state != "speaking":
                return  # these words would stop the next answer too
            if (
                speech is not None
                or state in ("thinking", "speaking")
                or now < self._confirm_until
                or (now < patient and self._words_come(now))
            ):
                quiet_since = now
            elif now - quiet_since > (
                QUIET_AFTER_ANSWER_SECONDS if answered else NO_ANSWER_SECONDS
            ):
                return
            await asyncio.sleep(0.05)
            now = time.monotonic()

    def _words_come(self, now: float) -> bool:
        """The caller speaks, their text is not there yet, or the SDK can still end the turn."""
        no_text = self._speech_ended_at > self._text_at
        return (
            self._session.user_state == "speaking"
            or (no_text and now - self._speech_ended_at < TEXT_SECONDS)
            or (bool(self._open_words) and now - self._open_words[-1].at < TURN_SECONDS)
        )

    def turn_passed(self, text: str) -> None:
        """The SDK gave this turn of the caller to the AI. It possibly dropped older words."""
        turn = f" {_plain(text)} "
        self._open_words = [w for w in self._open_words if f" {_plain(w.final)} " not in turn]
        self._late_until = 0.0

    def words_began_early(self) -> bool:
        """The caller began to speak before the supporter could: the AI answers this turn."""
        return time.monotonic() < self._late_until

    async def _answer_open_words(self) -> None:
        """Words near the end of the notice, or during a notice that did not stop."""
        start = now = time.monotonic()
        while now < start + MAX_WORDS_SECONDS and not self._ending:
            if not self._words_come(now):
                break
            await asyncio.sleep(0.05)
            now = time.monotonic()
        words, self._open_words = self._open_words, []
        text = " ".join(w.text for w in words if now - w.at < MAX_OPEN_SECONDS)
        if self._ending or self._caller_here() is None:
            return
        try:
            if text and self._answers(text):
                logger.info("the caller spoke during the notice: the AI answers now")
                self._claimed_until = 0.0
                message = llm.ChatMessage(role="user", content=[text])
                self.given = message.id  # checked: "Hang up, there is a fire" is for the AI
                self._session.generate_reply(user_input=message)
                await asyncio.sleep(0)
            if text or self._other_words_at > start:
                await self._wait_for_answer()
        except Exception as exc:  # not a reason to remove the supporter
            logger.exception("no answer to the words during the notice")
            self._on_error(exc)

    def _update_gate(self) -> None:
        """Does each supporter wait for the notice? Then no support person leads."""
        supporters = [
            p for i, p in self._room.remote_participants.items() if i.startswith("support-")
        ]
        waits = bool(supporters) and all(
            p.identity.startswith(UNVERIFIED_SUPPORT_PREFIX)
            and self._permitted.get(p.identity) != p.sid
            for p in supporters
        )
        if waits != self._state.supporter_waits:
            self._state.supporter_waits = waits
            if self._on_gate is not None:
                self._spawn(self._on_gate())

    def _notice_again(self) -> None:
        for p in self._room.remote_participants.values():
            if (
                p.identity.startswith(UNVERIFIED_SUPPORT_PREFIX)
                and self._permitted.get(p.identity) != p.sid
            ):
                self._start_notice(p)

    def _announce_present(self) -> None:
        for p in self._room.remote_participants.values():
            if p.identity.startswith("support-"):
                self._start_notice(p)

    def _start_notice(self, p: rtc.RemoteParticipant, *, too_often: bool = False) -> None:
        """One notice for each person: a new join replaces the old one."""
        self._permitted.pop(p.identity, None)
        if (old := self._notices.get(p.identity)) is not None:
            old[1].cancel()
        self._notices[p.identity] = (p.sid, self._spawn(self._announce(p, too_often)))
        self._update_gate()

    def _caller_here(self) -> rtc.RemoteParticipant | None:
        return self._room.remote_participants.get(self._state.caller_identity)

    def _still_here(self, p: rtc.RemoteParticipant) -> bool:
        now = self._room.remote_participants.get(p.identity)
        return now is not None and now.sid == p.sid

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(self._guard(coro))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _guard(self, coro) -> None:
        try:
            await coro
        except Exception as exc:
            logger.exception("join notice failed")
            self._on_error(exc)

    async def _permit(self, identity: str, allowed: bool) -> None:
        """One change at a time, also if the notice is cancelled: a late "yes" for
        the old connection must not come after the "no" for the new one."""
        lock = self._permissions.setdefault(identity, asyncio.Lock())

        async def change() -> None:
            async with lock:
                await self._permit_speech(identity, allowed)

        await asyncio.shield(asyncio.create_task(change()))

    async def _announce(self, p: rtc.RemoteParticipant, too_often: bool) -> None:
        # Both values are in the token that the backend signed.
        verified = p.attributes.get("verified") == "true" and not p.identity.startswith(
            UNVERIFIED_SUPPORT_PREFIX
        )
        if verified:
            # A bad connection: wait until it is quiet, but always say who is there.
            await asyncio.sleep(self._delay * (5 if too_often else 1))
            await self._say(notice_text(p.name or "", verified=True))
            self._log_notice(VERIFIED_LOG)
            return
        caller = self._caller_here()
        try:
            if too_often:
                raise RuntimeError("the supporter joins too often")
            await self._permit(p.identity, False)
            if caller is None:
                return  # nobody hears it; the notice starts when the caller is back
            joined = self._notice_since = time.monotonic()
            self._notice_stops = 0
            self._notice_name = spoken_name(p.name or "")
            _, audio = await asyncio.gather(
                asyncio.sleep(self._delay), self._notice_audio(p.name or "")
            )
            if self._other_words_at > joined:
                await self._wait_for_answer()  # the notice must not cut it off
            while True:
                if self._ending:
                    return
                stops = self._notice_stops
                if await self._play(*audio):
                    break
                if self._notice_stops == stops:
                    raise RuntimeError("the notice did not play to its end")
                await self._wait_for_answer()
            await self._answer_open_words()
            if self._ending:
                return
            if self._caller_here() is not caller:
                return  # the caller left during the notice; it starts again
            self._log_notice(NOT_VERIFIED_LOG)
            await self._permit(p.identity, True)
            if self._still_here(p):
                self._permitted[p.identity] = p.sid
            if self._words_come(now := time.monotonic()):
                self._late_until = now + LATE_SECONDS
            self._update_gate()
        except Exception as exc:
            if self._ending or not self._still_here(p):
                return
            logger.exception("no notice, or no permission: remove the supporter")
            self._on_error(exc)
            # Not the call: the supporter is silent, so the caller is safe.
            await self._remove_supporter(p.identity)

    def start_heartbeat(self) -> None:
        async def loop() -> None:
            while True:
                try:
                    await self.beat()
                except Exception:
                    logger.exception("agent heartbeat failed")
                await asyncio.sleep(BEAT_SECONDS)

        self._beat_task = asyncio.create_task(loop())

    async def stop_heartbeat(self) -> None:
        if self._beat_task is not None:
            self._beat_task.cancel()

    async def beat(self) -> None:
        """Tell the backend that this agent works. Without these calls, the backend
        silences a supporter without sign-in. If only the connection to the backend
        was away, the caller heard the notice and this agent the whole time: then the
        same connection of the supporter gets the right back, without a new notice."""
        if not self._unverified_here():
            self._restore = False
            return
        try:
            answer = await self._state.beat(self._room.local_participant.identity)
        except Exception as exc:  # noqa: BLE001 -- the next one tries again
            if not self._restore:
                logger.warning("agent heartbeat not sent: %s", type(exc).__name__)
            self._restore = True
            return
        if not answer.get("active"):
            return  # another agent is in the call now
        if not (answer.get("silenced") or self._restore):
            return
        self._restore = True  # until all of it worked
        for identity, sid in list(self._permitted.items()):
            person = self._room.remote_participants.get(identity)
            if self._ending or self._caller_here() is None:
                return
            if (
                person is not None
                and person.sid == sid
                and self._permitted.get(identity) == sid
            ):
                await self._permit(identity, True)
        self._restore = False

    def _log_notice(self, text: str) -> None:
        self._sink.emit(role="agent", identity="agent", source="agent_llm", text=text)
        logger.info("announced the supporter: %s", text)

    async def _notice_audio(self, name: str) -> tuple[str, list[rtc.AudioFrame]]:
        """Made once for each name, also if the first notice is cancelled."""
        if name not in self._audio:
            self._audio[name] = asyncio.create_task(self._make_audio(name))
        return await asyncio.shield(self._audio[name])

    async def _make_audio(self, name: str) -> tuple[str, list[rtc.AudioFrame]]:
        if self._speech is not None:
            text = notice_text(name, verified=False)
            try:
                return text, await asyncio.wait_for(
                    synthesize(self._speech, text), SPEECH_TIMEOUT_SECONDS
                )
            except Exception as exc:
                logger.exception("no speech for the notice: play the recorded clip")
                self._on_error(exc)
        return CLIP_TEXT, await clip_frames()

    async def _play(self, text: str, frames: list[rtc.AudioFrame]) -> bool:
        """True if the caller heard all of it."""
        try:
            self._session.interrupt()
        except RuntimeError:
            pass  # another notice is on; this one follows it
        seconds = sum(f.duration for f in frames)
        try:
            return await self._speak(
                text, timeout=2 * seconds + 15, notice=True, audio=_iterate(frames)
            )
        finally:
            self._notice_ended_at = time.monotonic()

    async def _say(self, text: str, *, answer: bool = False) -> None:
        await self._speak(text, timeout=30, answer=answer)

    async def say_fixed(self, text: str) -> None:
        """Fixed text of person_request.py. The caller can interrupt it."""
        await self._speak(text, timeout=30, interruptible=True)

    async def _speak(
        self,
        text: str,
        *,
        timeout: float,
        answer: bool = False,
        notice: bool = False,
        interruptible: bool = False,
        **options,
    ) -> bool:
        """Speak also with the AI off, then restore the switch.

        The caller cannot interrupt the texts of this class: the end of the caller's own
        turn ("Disconnect.") would stop the answer to it.
        """
        self._session.output.set_audio_enabled(True)
        self._speaking += 1
        if answer:
            self._spoken[text] = time.monotonic()
        handle = None
        try:
            handle = self._session.say(
                text, allow_interruptions=interruptible, add_to_chat_ctx=False, **options
            )
            if answer:
                self._answer_speeches.add(handle)
            if notice:
                self._notice_speech = handle
            await asyncio.wait_for(handle.wait_for_playout(), timeout)
            return not handle.interrupted
        finally:
            if handle is not None and not handle.done():
                handle.interrupt(force=True)  # too slow, or the person left
            self._answer_speeches.discard(handle)
            if answer:
                self._spoken[text] = time.monotonic()
            if self._notice_speech is handle:  # not the one of a newer notice
                self._notice_speech = None
            self._speaking -= 1
            if not self._state.ai_enabled and not self._speaking:
                self._session.output.set_audio_enabled(False)

    async def _ask(self, question: object) -> None:
        await self._say(CONFIRM_TEXT, answer=True)
        if self._asking is question:  # not if the caller answered during the question
            self._confirm_until = time.monotonic() + CONFIRM_SECONDS

    async def _end_call(self) -> None:
        logger.info("the caller asked to end the call")
        try:
            self._session.interrupt(force=True)
            await asyncio.wait_for(self._say(ENDING_TEXT, answer=True), timeout=5)
        except Exception:
            logger.exception("could not say that the call ends")
        self._end_is_sure = True  # now it ends, whatever comes next
        try:
            await self._state.end_call()
        except Exception as exc:
            logger.exception("the backend did not end the call: close the room")
            self._on_error(exc)
            try:
                await self._delete_room()
            except Exception:
                logger.exception("could not close the room")
                self._ending = False  # the caller can ask again
                self._notice_again()
