"""Text guardrails: PII redaction and the deterministic one-line suggestion."""

from __future__ import annotations

import re

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")
_CARD_RE = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")
_PHONE_RE = re.compile(
    r"(?<![\w-])(?:\+?\d{1,3}[\s.-]?)?(?:\(\d{3}\)|\d{3})[\s.-]?\d{3}[\s.-]?\d{4}(?![\w-])"
)
_SECRET_RE = re.compile(r"\b(?:sk|pk|gsk|ghp)[-_][A-Za-z0-9_-]{12,}\b")
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")


def _luhn_ok(digits: str) -> bool:
    total, parity = 0, len(digits) % 2
    for i, ch in enumerate(digits):
        d = int(ch)
        if i % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def redact(text: str) -> str:
    """Replace emails, Luhn-valid card numbers, phone numbers and API keys with placeholders."""

    def card(m: re.Match[str]) -> str:
        digits = re.sub(r"\D", "", m.group(0))
        return "[CARD]" if 13 <= len(digits) <= 19 and _luhn_ok(digits) else m.group(0)

    text = _SECRET_RE.sub("[SECRET]", text)
    text = _EMAIL_RE.sub("[EMAIL]", text)
    text = _CARD_RE.sub(card, text)
    return _PHONE_RE.sub("[PHONE]", text)


def fix_line(resolution: str, limit: int = 220) -> str:
    """Rule-based one-line suggestion from a past resolution.

    Resolution notes in the data are "<cause>. <what we did>." - the last sentence is the fix,
    which is what the agent needs next. A one-sentence note is returned as is.
    """
    sentence = _SENTENCE_RE.split(resolution.strip())[-1]
    return sentence if len(sentence) <= limit else sentence[: limit - 1].rstrip() + "…"
