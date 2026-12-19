"""Business logic: validate a new ticket by ID, find similar past tickets, learn from resolutions.

Flow for a new ticket (see docs/hld.md §6):
  1. ticket-ID check  - already analysed? a known past ticket? same ID with different text?
     + urgency        - given priority, or inferred from the text (urgency.py)
  2. keyword search   - top-k past tickets (TF-IDF over normalised text)
  3. optional AI      - "same root cause?" + one-line suggestion; any failure -> keyword result
  4. save + return    - the agent sees matches, label and suggestion
Resolving a ticket adds it (PII-redacted) to the searchable history immediately.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal

from .ai import AIService, GroqProvider
from .config import Settings
from .db import DuplicateTicketError, Repository, utcnow
from .guardrails import fix_line, redact
from .logging_utils import get_logger
from .matcher import Level, Matcher, MatchResult, ScoredTicket
from .schemas import (
    AICheck,
    KBTicket,
    MatchOut,
    NewTicket,
    ResolveRequest,
    SearchResult,
    TicketAnalysis,
)
from .seed import load_seed
from .urgency import Urgency, assess

log = get_logger(__name__)


class NotFoundError(LookupError):
    pass


class ConflictError(RuntimeError):
    pass


class InvalidRequestError(ValueError):
    pass


# ---------------------------------------------------------------------------- decision
@dataclass
class Decision:
    result: MatchResult
    level: Level
    recommended: ScoredTicket | None
    decided_by: Literal["keywords", "ai"] = "keywords"
    ai_status: str = "disabled"
    ai_confidence: int | None = None
    ai_reason: str | None = None
    ai_pick: str | None = None
    suggestion: str | None = None
    latency_ms: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)


def decide(matcher: Matcher, ai: AIService, subject: str, description: str, *, k: int = 3,
           ai_min_score: float = 0.15, ai_min_confidence: int = 85) -> Decision:
    """Keyword search first; optional LLM check; deterministic fallback on any AI failure."""
    t0 = time.perf_counter()
    result = matcher.match(subject, description, k=max(k, 3))
    level = matcher.level(result.top_score)
    d = Decision(result=result, level=level,
                 recommended=result.best if level != "none" else None)

    if not ai.enabled:
        d.ai_status = "disabled"
    elif not result.top or result.top_score < ai_min_score:
        d.ai_status = "not_needed"  # nothing close enough to be worth asking about
    else:
        out = ai.check(subject, description, [m.ticket for m in result.top[:3]])
        if not out.used or out.verdict is None:
            d.ai_status = out.fallback_reason or "unavailable"
        else:
            v = out.verdict
            d.ai_status, d.ai_confidence, d.ai_reason = "used", v.confidence, v.reason
            confident = v.confidence >= ai_min_confidence
            if v.same_issue and confident:
                d.level, d.decided_by, d.ai_pick = "strong", "ai", v.best_ticket_id
                d.recommended = next(m for m in result.top
                                     if m.ticket.ticket_id == v.best_ticket_id)
                d.suggestion = v.suggestion or None
            elif not v.same_issue:
                # AI says different root cause: don't push the old fix as the next step.
                d.extra["ai_rejected"] = True
                if confident and d.level == "strong":  # and if it is sure, never call it strong
                    d.level, d.decided_by = "possible", "ai"

    if d.suggestion is None and d.recommended and not d.extra.get("ai_rejected"):
        d.suggestion = fix_line(d.recommended.ticket.resolution_notes)
    shown = result.top[:k]
    if d.recommended and d.recommended not in shown:  # AI picked a candidate beyond k
        shown = (*shown, d.recommended)
    d.result = MatchResult(top=shown)
    d.latency_ms = round((time.perf_counter() - t0) * 1000, 2)
    return d


def _matches_out(d: Decision) -> list[MatchOut]:
    return [
        MatchOut(ticket_id=m.ticket.ticket_id, subject=m.ticket.subject,
                 category=m.ticket.category, created_at=m.ticket.created_at, score=m.score,
                 shared_terms=list(m.shared_terms), resolution_notes=m.ticket.resolution_notes,
                 ai_pick=m.ticket.ticket_id == d.ai_pick)
        for m in d.result.top
    ]


def to_search_result(d: Decision,
                     urgency: tuple[Urgency, str, list[str]] | None = None) -> SearchResult:
    u, u_source, u_reasons = urgency or ("medium", "rules", [])
    return SearchResult(
        urgency=u, urgency_source=u_source, urgency_reasons=u_reasons,  # type: ignore[arg-type]
        match_level=d.level,
        recommended_ticket_id=d.recommended.ticket.ticket_id if d.recommended else None,
        decided_by=d.decided_by, top_score=d.result.top_score, suggestion=d.suggestion,
        ai=AICheck(status=d.ai_status, confidence=d.ai_confidence, reason=d.ai_reason),
        matches=_matches_out(d), latency_ms=d.latency_ms,
    )


def content_hash(subject: str, description: str) -> str:
    canon = " ".join(subject.split()).casefold() + "\n" + " ".join(description.split()).casefold()
    return hashlib.sha256(canon.encode()).hexdigest()


# ---------------------------------------------------------------------------- service
class TicketService:
    def __init__(self, repo: Repository, matcher: Matcher, ai: AIService,
                 settings: Settings) -> None:
        self.repo, self.matcher, self.ai, self.s = repo, matcher, ai, settings

    def _decide(self, subject: str, description: str, k: int | None = None) -> Decision:
        return decide(self.matcher, self.ai, subject, description, k=k or self.s.top_k,
                      ai_min_score=self.s.ai_min_score,
                      ai_min_confidence=self.s.ai_min_confidence)

    # -------------------------------------------------------------- read-only search
    def search(self, subject: str, description: str, k: int | None = None) -> SearchResult:
        return to_search_result(self._decide(subject, description, k),
                                assess(subject, description))

    # -------------------------------------------------------------- new ticket
    def analyze(self, t: NewTicket) -> tuple[TicketAnalysis, bool]:
        """Return (analysis, created). Ticket-ID checks run before any search."""
        h = content_hash(t.subject, t.description)

        existing = self.repo.new_get(t.ticket_id)
        if existing is not None:
            return self._from_existing(existing, h), False

        known = self.repo.kb_get(t.ticket_id)
        if known is not None:
            return self._known(t, known), False

        d = self._decide(t.subject, t.description)
        sr = to_search_result(d, assess(t.subject, t.description, t.priority))
        row = {
            "ticket_id": t.ticket_id, "subject": t.subject, "description": t.description,
            "category": t.category, "tags_json": json.dumps(t.tags), "content_hash": h,
            "status": "open", "match_level": sr.match_level, "urgency": sr.urgency,
            "urgency_source": sr.urgency_source,
            "urgency_reasons_json": json.dumps(sr.urgency_reasons),
            "recommended_ticket_id": sr.recommended_ticket_id, "top_score": sr.top_score,
            "decided_by": sr.decided_by, "ai_status": sr.ai.status,
            "ai_confidence": sr.ai.confidence, "ai_reason": sr.ai.reason,
            "suggestion": sr.suggestion,
            "matches_json": json.dumps([m.model_dump(mode="json") for m in sr.matches]),
            "received_at": utcnow(),
        }
        try:
            self.repo.new_insert(row)
        except DuplicateTicketError:
            # Lost a race with an identical concurrent submit: answer like a re-submit.
            return self._from_existing(self.repo.new_get(t.ticket_id) or row, h), False
        log.info("ticket_analyzed", extra={
            "ticket_id": t.ticket_id, "level": sr.match_level, "urgency": sr.urgency,
            "top_ticket": sr.matches[0].ticket_id if sr.matches else None,
            "top_score": sr.top_score, "decided_by": sr.decided_by, "ai_status": sr.ai.status,
            "latency_ms": sr.latency_ms,
        })
        return self._row_to_analysis(row | {"resolution_notes": None, "used_ticket_id": None,
                                            "resolved_at": None}, "analyzed", sr.latency_ms), True

    def _from_existing(self, row: dict[str, Any], h: str) -> TicketAnalysis:
        if row["content_hash"] != h:
            log.info("ticket_id_conflict", extra={"ticket_id": row["ticket_id"]})
            raise ConflictError(f"ticket_id {row['ticket_id']} was already submitted with "
                                "different subject/description; use a new ticket_id")
        return self._row_to_analysis(row, "already_analyzed")

    def _known(self, t: NewTicket, kb: KBTicket) -> TicketAnalysis:
        if " ".join(kb.subject.split()).casefold() != " ".join(t.subject.split()).casefold():
            raise ConflictError(f"ticket_id {t.ticket_id} belongs to an existing resolved "
                                f"ticket with a different subject; use a new ticket_id")
        match = MatchOut(ticket_id=kb.ticket_id, subject=kb.subject, category=kb.category,
                         created_at=kb.created_at, score=1.0, shared_terms=[],
                         resolution_notes=kb.resolution_notes)
        u, u_source, u_reasons = assess(kb.subject, kb.description, t.priority)
        return TicketAnalysis(
            urgency=u, urgency_source=u_source, urgency_reasons=u_reasons,  # type: ignore[arg-type]
            ticket_id=kb.ticket_id, outcome="known_ticket", status="resolved",
            subject=kb.subject, description=kb.description, category=kb.category,
            match_level="strong", recommended_ticket_id=kb.ticket_id, decided_by="keywords",
            top_score=1.0, suggestion=fix_line(kb.resolution_notes),
            ai=AICheck(status="not_needed"), matches=[match], known_ticket=kb,
            resolution_notes=kb.resolution_notes,
        )

    @staticmethod
    def _row_to_analysis(row: dict[str, Any], outcome: str,
                         latency_ms: float = 0.0) -> TicketAnalysis:
        return TicketAnalysis(
            ticket_id=row["ticket_id"], outcome=outcome, status=row["status"],  # type: ignore[arg-type]
            subject=row["subject"], description=row["description"], category=row["category"],
            urgency=row.get("urgency") or "medium",
            urgency_source=row.get("urgency_source") or "rules",
            urgency_reasons=json.loads(row.get("urgency_reasons_json") or "[]"),
            match_level=row["match_level"], recommended_ticket_id=row["recommended_ticket_id"],
            decided_by=row["decided_by"], top_score=row["top_score"],
            suggestion=row["suggestion"],
            ai=AICheck(status=row["ai_status"] or "disabled", confidence=row["ai_confidence"],
                       reason=row["ai_reason"]),
            matches=[MatchOut(**m) for m in json.loads(row["matches_json"])],
            resolution_notes=row["resolution_notes"], used_ticket_id=row["used_ticket_id"],
            received_at=row["received_at"], resolved_at=row["resolved_at"],
            latency_ms=latency_ms,
        )

    # -------------------------------------------------------------- reads
    def get(self, ticket_id: str) -> TicketAnalysis:
        row = self.repo.new_get(ticket_id)
        if row is None:
            raise NotFoundError(f"ticket {ticket_id} has not been analysed")
        return self._row_to_analysis(row, "already_analyzed")

    def list(self, status: str | None = None, urgency: str | None = None,
             limit: int = 100) -> list[TicketAnalysis]:
        """Open tickets come most urgent first, then longest waiting."""
        return [self._row_to_analysis(r, "already_analyzed")
                for r in self.repo.new_list(status=status, urgency=urgency, limit=limit)]

    def history_get(self, ticket_id: str) -> KBTicket:
        t = self.repo.kb_get(ticket_id)
        if t is None:
            raise NotFoundError(f"ticket {ticket_id} is not in the history")
        return t

    # -------------------------------------------------------------- learning loop
    def resolve(self, ticket_id: str, req: ResolveRequest) -> TicketAnalysis:
        row = self.repo.new_get(ticket_id)
        if row is None:
            raise NotFoundError(f"ticket {ticket_id} has not been analysed")
        if row["status"] != "open":
            raise ConflictError(f"ticket {ticket_id} is already resolved")
        if req.used_ticket_id is not None:
            if req.used_ticket_id == ticket_id or self.repo.kb_get(req.used_ticket_id) is None:
                raise InvalidRequestError(
                    f"used_ticket_id {req.used_ticket_id} is not a ticket in the history")

        rec = row["recommended_ticket_id"] and self.repo.kb_get(row["recommended_ticket_id"])
        category = row["category"] or (rec.category if rec else None) or "general"
        kb = KBTicket(
            ticket_id=ticket_id, category=category, subject=redact(row["subject"]),
            description=redact(row["description"]),
            resolution_notes=redact(req.resolution_notes),
            tags=json.loads(row["tags_json"]), created_at=date.today(), source="agent",
        )
        if not self.repo.resolve(ticket_id, resolution_notes=req.resolution_notes,
                                 used_ticket_id=req.used_ticket_id, kb_ticket=kb):
            raise ConflictError(f"ticket {ticket_id} is already resolved")
        self.matcher.rebuild(self.repo.kb_all())
        log.info("ticket_resolved", extra={"ticket_id": ticket_id,
                                           "used_ticket_id": req.used_ticket_id,
                                           "history_size": self.matcher.size})
        return self.get(ticket_id)


# ---------------------------------------------------------------------------- factory
def build_ai(s: Settings) -> AIService:
    key = s.groq_key
    if not key:
        log.warning("ai_disabled", extra={"reason": "GROQ_API_KEY not set; keyword matching only"})
        return AIService(None)
    return AIService(GroqProvider(key, s.groq_model, s.groq_base_url, s.ai_timeout_s))


def build_service(s: Settings, ai_provider: Any = None) -> TicketService:
    repo = Repository(s.db_path)
    repo.migrate()
    for row in repo.new_missing_urgency():  # tickets saved before urgency existed
        repo.new_set_urgency(row["ticket_id"], *assess(row["subject"], row["description"]))
    if repo.kb_count() == 0:
        added = repo.kb_insert_ignore(load_seed(s.seed_path))
        log.info("history_seeded", extra={"tickets": added, "path": str(s.seed_path)})
    matcher = Matcher(repo.kb_all(), s.strong_match_min, s.possible_match_min)
    ai = AIService(ai_provider) if ai_provider is not None else build_ai(s)
    return TicketService(repo, matcher, ai, s)
