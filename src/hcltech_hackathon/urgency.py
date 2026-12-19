"""Ticket urgency: how soon an agent should pick a ticket up.

The data has no priority field, so urgency is either
  - given  : set by the helpdesk / agent (NewTicket.priority), always respected, or
  - rules  : inferred from the ticket text with transparent keyword rules (no AI).

  high   (red)    money taken wrongly, customer blocked from the product, security, outage
  medium (yellow) a feature is broken, wrong or slow
  low    (green)  no urgency signal: cosmetic, how-to, nice-to-have

Every inferred level comes with the reasons that triggered it, so agents can trust (or
override) it, and the rules can be tuned from real tickets.
"""

from __future__ import annotations

import re
from typing import Literal

Urgency = Literal["high", "medium", "low"]
URGENCY_ORDER: dict[str, int] = {"high": 0, "medium": 1, "low": 2}

_RULES: tuple[tuple[Urgency, str, re.Pattern[str]], ...] = tuple(
    (level, label, re.compile(pattern))
    for level, label, pattern in (
        ("high", "money: customer charged wrongly",
         r"\b(charged twice|double[- ]?charg\w*|two charges|duplicate charge\w*|overcharg\w*"
         r"|billed twice|charged (the )?wrong|wrong amount|refund\w*)\b"),
        ("high", "access blocked: customer can't get in",
         r"\b((cant|cannot|can not|unable to|not able to)\s+(log\s?in|login|sign\s?in|access"
         r"|get into)|locked out|account (is )?locked|login (fails|failing|broken)"
         r"|(sso|login|log in|sign in)\b.{0,60}\b(blank page|empty page|rejected|redirect\w*)"
         r"|(2fa|mfa|otp|verification) code\b.{0,40}\b(not|never))\b"),
        ("high", "security: possible unauthorised access",
         r"\b(security|breach|leak\w*|unauthori[sz]ed|former employee|still (has|have) access"
         r"|revok\w*|old key still works|(can|could) (edit|modify|delete)\b.{0,40}\b"
         r"(shouldnt|should not|not supposed))\b"),
        ("high", "outage: many users or production affected",
         r"\b(outage|is down|site down|all (our )?users|everyone|nobody can|production"
         r"|data loss|lost (all )?data)\b"),
        ("medium", "broken: a feature fails or shows wrong data",
         r"\b(fail\w*|error\w*|500|not (working|loading|syncing|updating|saving|arriving)"
         r"|never (arrives|loads|finishes)|stuck|missing|empty|blank|wrong|incorrect"
         r"|(dont|doesnt|do not|does not) (match|add up)|duplicate\w*|not reflected"
         r"|not applied|stopped)\b"),
        ("medium", "slow: performance problem",
         r"\b(slow\w*|takes over|times? out|timeout|unresponsive|spinning|hangs?|lag\w*"
         r"|backed up|delay\w*)\b"),
    )
)
_APOSTROPHE_RE = re.compile(r"['\u2019]")


def assess(subject: str, description: str,
           given: Urgency | None = None) -> tuple[Urgency, str, list[str]]:
    """Return (urgency, source, reasons). source is 'given' or 'rules'."""
    if given is not None:
        return given, "given", ["set by the requester"]
    text = _APOSTROPHE_RE.sub("", f"{subject} {description}".lower())
    hits = [(level, label) for level, label, rx in _RULES if rx.search(text)]
    if not hits:
        return "low", "rules", ["no urgency signals (cosmetic, question or nice-to-have)"]
    level = min((h[0] for h in hits), key=URGENCY_ORDER.__getitem__)
    return level, "rules", [label for lv, label in hits if lv == level]
