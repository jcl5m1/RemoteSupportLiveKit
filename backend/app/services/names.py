"""The name that each person gives before a call (#2624).

A name is untrusted text. It goes into LiveKit tokens, the database, screens
and speech, so every name goes through ``clean_name`` first. The clients must
still escape it.
"""

from __future__ import annotations

import re
import unicodedata

from fastapi import HTTPException, status

MAX_NAME_LENGTH = 64

# Zero-width (non-)joiners are format characters, but Persian and Indic names
# need them. All other format characters can hide or reorder text.
_JOINERS = "‌‍"
# Letters and marks that show nothing (Unicode: Default_Ignorable_Code_Point).
_INVISIBLE = frozenset("\u034f\u115f\u1160\u17b4\u17b5\u180b\u180c\u180d\u180f\u3164\uffa0") | {
    chr(c) for c in range(0xFE00, 0xFE10)
}
# A supporter without sign-in must not claim a role or a check. The first list is
# for a part of one word, the second for one or more whole words together.
_CLAIM_PARTS = ("verif", "veryf", "google", "support", "official", "operator")
_CLAIMS = frozenset(
    {"verified", "veryfied", "verify", "verifies", "signedin", "admin", "google", "support",
     "official", "operator"}
)
_LATIN = re.compile(r"^LATIN .*\b(?:LETTER|CAPITAL) (?:DOTLESS )?([A-Z])\b")
# Older apps send this word when the person typed nothing.
_PLACEHOLDERS = frozenset({"guest"})


def clean_name(raw: str | None) -> str | None:
    """One line, no control or direction characters, at most 64 characters.
    None if no letter or digit is left."""
    chars = []
    for ch in unicodedata.normalize("NFKC", raw or ""):
        category = unicodedata.category(ch)
        if ch.isspace() or category == "Cc":
            chars.append(" ")
        elif (category[0] != "C" or ch in _JOINERS) and ch not in _INVISIBLE:
            chars.append(ch)
    name = " ".join("".join(chars).split())[:MAX_NAME_LENGTH].strip()
    return name if any(ch.isalnum() for ch in name) else None


def _refuse(code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={"error": {"code": code, "message": message, "details": {}}},
    )


def require_name(*candidates: str | None) -> str:
    """The first usable name, or ``400 name_required``."""
    for raw in candidates:
        name = clean_name(raw)
        if name is not None and name.casefold() not in _PLACEHOLDERS:
            return name
    raise _refuse("name_required", "Enter your name to join the call.")


def _claims_something(name: str) -> bool:
    words = [w for w in (_plain_letters(w) for w in name.split()) if w]
    if any(part in word for part in _CLAIM_PARTS for word in words):
        return True
    # "V e r i f i e d" and "signed in". Not a search in the joined text: the name
    # "Oliver Ifill" has the letters v, e, r, i, f.
    return any(
        "".join(words[i:j]) in _CLAIMS
        for i in range(len(words))
        for j in range(i + 1, len(words) + 1)
    )


def _plain_letters(word: str) -> str:
    """a-z only; accents and small capitals become the plain letter."""
    found = (_LATIN.match(unicodedata.name(ch, "")) for ch in word)
    return "".join(m[1].lower() for m in found if m)


def _mixes_scripts(word: str) -> bool:
    """Latin with Cyrillic or Greek in one word: look-alike letters, not a name."""
    scripts = {unicodedata.name(ch, "").split(" ")[0] for ch in word if ch.isalpha()}
    return "LATIN" in scripts and bool(scripts & {"CYRILLIC", "GREEK"})


def require_unverified_name(raw: str | None) -> str:
    """Name of a supporter without sign-in. It must not claim to be verified:
    the caller hears it next to the words "not verified"."""
    name = require_name(raw)
    if _claims_something(name) or any(map(_mixes_scripts, name.split())):
        raise _refuse(
            "name_not_allowed",
            "Enter only your own name, without other words such as support or verified.",
        )
    return name
