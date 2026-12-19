"""Pydantic models: the ticket schema and every API contract, in one place."""

from __future__ import annotations

import unicodedata
from datetime import date
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
)

TICKET_ID_PATTERN = r"^[A-Z]{1,5}-\d{1,8}$"   # T-1001, NT-1
TAG_PATTERN = r"^[a-z0-9][a-z0-9-]{0,39}$"
CATEGORIES = ("auth", "sync", "render", "billing", "export", "perm", "perf", "api", "general")

Category = Literal["auth", "sync", "render", "billing", "export", "perm", "perf", "api", "general"]
MatchLevel = Literal["strong", "possible", "none"]
Urgency = Literal["high", "medium", "low"]


def _sanitize(value: str) -> str:
    """NFKC-normalise and drop control characters (except newline/tab)."""
    value = unicodedata.normalize("NFKC", value)
    cleaned = "".join(ch for ch in value if ch in "\n\t" or unicodedata.category(ch) != "Cc")
    cleaned = cleaned.strip()
    if not cleaned:
        raise ValueError("must contain visible text")
    return cleaned


def _norm_id(value: object) -> object:
    return value.strip().upper() if isinstance(value, str) else value


CleanStr = Annotated[str, AfterValidator(_sanitize)]
TicketId = Annotated[str, BeforeValidator(_norm_id),
                     StringConstraints(pattern=TICKET_ID_PATTERN, max_length=20)]
Tag = Annotated[str, BeforeValidator(lambda v: v.strip().lower() if isinstance(v, str) else v),
                StringConstraints(pattern=TAG_PATTERN)]
# Length is checked first (clear "at least N characters" errors), then the text is sanitised.
Subject = Annotated[str, StringConstraints(min_length=3, max_length=200), AfterValidator(_sanitize)]
Description = Annotated[str, StringConstraints(min_length=10, max_length=4000),
                        AfterValidator(_sanitize)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# ---------- history ----------
class KBTicket(BaseModel):
    """A resolved ticket in the searchable history (data/tickets.json or resolved here)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    ticket_id: TicketId
    category: str = "general"
    subject: Annotated[str, StringConstraints(min_length=1, max_length=300)]
    description: Annotated[str, StringConstraints(min_length=1, max_length=5000)]
    resolution_notes: Annotated[str, StringConstraints(min_length=1, max_length=5000)]
    tags: list[str] = Field(default_factory=list)
    created_at: date
    status: Literal["resolved"] = "resolved"
    source: Literal["seed", "agent"] = "seed"


# ---------- requests ----------
class NewTicket(StrictModel):
    """The ticket schema for incoming tickets (mirrors data/new_tickets_example.json)."""

    ticket_id: TicketId
    subject: Subject
    description: Description
    category: Category | None = None
    tags: Annotated[list[Tag], Field(max_length=10)] = Field(default_factory=list)
    created_at: date | None = None
    # Optional; when missing, urgency is inferred from the text (see urgency.py).
    priority: Urgency | None = None


class ResolveRequest(StrictModel):
    resolution_notes: Description
    used_ticket_id: TicketId | None = None


class SearchRequest(StrictModel):
    subject: Subject
    description: Description
    k: int = Field(3, ge=1, le=10)


# ---------- responses ----------
class MatchOut(BaseModel):
    ticket_id: str
    subject: str
    category: str
    created_at: date
    score: float
    shared_terms: list[str]
    resolution_notes: str
    ai_pick: bool = False


class AICheck(BaseModel):
    status: str                     # used | disabled | not_needed | <fallback reason>
    confidence: int | None = None
    reason: str | None = None


class SearchResult(BaseModel):
    urgency: Urgency = "medium"
    urgency_source: Literal["given", "rules"] = "rules"
    urgency_reasons: list[str] = Field(default_factory=list)
    match_level: MatchLevel
    recommended_ticket_id: str | None
    decided_by: Literal["keywords", "ai"]
    top_score: float
    suggestion: str | None
    ai: AICheck
    matches: list[MatchOut]
    latency_ms: float = 0.0


class TicketAnalysis(SearchResult):
    ticket_id: str
    outcome: Literal["analyzed", "already_analyzed", "known_ticket"]
    status: Literal["open", "resolved"]
    subject: str
    description: str
    category: str | None = None
    known_ticket: KBTicket | None = None
    resolution_notes: str | None = None
    used_ticket_id: str | None = None
    received_at: str | None = None
    resolved_at: str | None = None


class StatsOut(BaseModel):
    history_size: int
    analyzed: int
    open: int
    resolved: int
    strong: int
    possible: int
    none: int
    suggestion_used: int
    open_high: int
    open_medium: int
    open_low: int
