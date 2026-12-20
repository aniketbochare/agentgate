"""PII detectors shared by the input screen and the output screen
(ADR 0022). One detector per rule id suffix, so `pii.ssn` on the way in
and `output.pii.ssn` on the way out are provably the same check.

Each detector exposes `redact(text) -> (text, hits)`; "does it fire"
is `hits > 0`, so detection and redaction can never disagree.

Maximum match lengths matter to the stream screen (`output.py`): any
pattern that can contain whitespace must stay shorter than its
holdback window. Grouped cards are 19 chars, phones at most ~17.
"""
from __future__ import annotations

import re
from typing import Callable

SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
CARD_GROUPED = re.compile(r"\b\d{4}([ -])\d{4}\1\d{4}\1\d{4}\b")
CARD_BARE = re.compile(r"\b\d{13,16}\b")
EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
# North-American shape: optional +1, area code (parenthesised or not),
# then 3-4 with a separator between them. A bare 10-digit run does not
# match — order numbers and ids are far more common than phones there.
PHONE = re.compile(r"(?<![\w+])(?:\+?1[ .-]?)?(?:\(\d{3}\)\s?|\d{3}[ .-])\d{3}[ .-]\d{4}(?!\w)")

# Longest whitespace-containing match any detector can produce. The
# stream screen's holdback window must exceed this.
MAX_SPACED_MATCH_CHARS = 20


def luhn_valid(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _redact_ssn(text: str) -> tuple[str, int]:
    return SSN.subn("[REDACTED-SSN]", text)


def _redact_card(text: str) -> tuple[str, int]:
    text, grouped = CARD_GROUPED.subn("[REDACTED-CARD]", text)
    bare = 0

    def _bare_repl(match: re.Match) -> str:
        nonlocal bare
        if luhn_valid(match.group(0)):
            bare += 1
            return "[REDACTED-CARD]"
        return match.group(0)

    text = CARD_BARE.sub(_bare_repl, text)
    return text, grouped + bare


def _redact_email(text: str) -> tuple[str, int]:
    return EMAIL.subn("[REDACTED-EMAIL]", text)


def _redact_phone(text: str) -> tuple[str, int]:
    return PHONE.subn("[REDACTED-PHONE]", text)


# Order matters: SSN and card first, so a card's digit groups are gone
# before the phone pattern looks at them.
PII_DETECTORS: dict[str, Callable[[str], tuple[str, int]]] = {
    "pii.ssn": _redact_ssn,
    "pii.credit_card": _redact_card,
    "pii.email": _redact_email,
    "pii.phone": _redact_phone,
}
