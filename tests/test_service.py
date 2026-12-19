"""Service: ticket-ID checks, analysis, the learning loop, privacy of logs."""

from __future__ import annotations

import logging

import pytest

from hcltech_hackathon.schemas import ResolveRequest
from hcltech_hackathon.service import (
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    TicketService,
    build_service,
)
from tests.conftest import NT1, NT2, NT3, NT4, ticket


# ---------------------------------------------------------------- analysis
def test_new_ticket_is_analysed_and_stored(service: TicketService) -> None:
    a, created = service.analyze(ticket("NT-3", NT3))
    assert created and a.outcome == "analyzed" and a.status == "open"
    assert a.match_level == "strong" and a.recommended_ticket_id == "T-1303"
    assert a.suggestion == "Refunded the duplicate charge and added idempotency keys to the " \
                           "retry logic."
    assert [m.ticket_id for m in a.matches][0] == "T-1303" and len(a.matches) == 3
    assert service.get("NT-3").match_level == "strong"


def test_no_close_match_gives_no_suggestion(service: TicketService) -> None:
    a, _ = service.analyze(ticket("NT-4", NT4))
    assert a.match_level == "none" and a.recommended_ticket_id is None and a.suggestion is None
    assert a.matches  # closest tickets are still shown for context


# ---------------------------------------------------------------- ticket-ID checks (step 1)
def test_resubmitting_same_ticket_is_idempotent(service: TicketService) -> None:
    service.analyze(ticket("NT-2", NT2))
    again, created = service.analyze(ticket("nt-2", NT2))  # ID is normalised to NT-2
    assert not created and again.outcome == "already_analyzed"
    assert service.repo.stats()["analyzed"] == 1


def test_whitespace_and_case_changes_count_as_the_same_text(service: TicketService) -> None:
    service.analyze(ticket("NT-2", NT2))
    same = (NT2[0].upper(), "  " + NT2[1].replace(" ", "   "))
    assert service.analyze(ticket("NT-2", same))[0].outcome == "already_analyzed"


def test_same_id_with_different_text_is_rejected(service: TicketService) -> None:
    service.analyze(ticket("NT-1", NT1))
    with pytest.raises(ConflictError, match="different"):
        service.analyze(ticket("NT-1", NT4))


def test_known_past_ticket_id_returns_it_without_search(service: TicketService) -> None:
    kb = service.repo.kb_get("T-1303")
    a, created = service.analyze(ticket("T-1303", (kb.subject, kb.description)))
    assert not created and a.outcome == "known_ticket" and a.status == "resolved"
    assert a.known_ticket.ticket_id == "T-1303" and a.resolution_notes == kb.resolution_notes
    assert service.repo.stats()["analyzed"] == 0  # nothing new was stored


def test_past_ticket_id_with_other_subject_is_rejected(service: TicketService) -> None:
    with pytest.raises(ConflictError, match="existing resolved ticket"):
        service.analyze(ticket("T-1303", NT1))


# ---------------------------------------------------------------- learning loop
def test_resolved_ticket_becomes_searchable(service: TicketService) -> None:
    service.analyze(ticket("NT-4", NT4))
    service.resolve("NT-4", ResolveRequest(
        resolution_notes="Snowflake blocked our IPs. Allow-listed our egress IPs in Snowflake."))
    assert service.matcher.size == 41
    a, _ = service.analyze(ticket("NT-5", ("Snowflake sync failing with connection error",
                                           "Their Snowflake warehouse integration is failing.")))
    assert a.recommended_ticket_id == "NT-4" and a.match_level in ("strong", "possible")
    assert a.suggestion == "Allow-listed our egress IPs in Snowflake."


def test_resolve_records_which_past_ticket_helped(service: TicketService) -> None:
    service.analyze(ticket("NT-3", NT3))
    r = service.resolve("NT-3", ResolveRequest(resolution_notes="Refunded the duplicate charge.",
                                               used_ticket_id="T-1303"))
    assert r.status == "resolved" and r.used_ticket_id == "T-1303" and r.resolved_at
    assert service.repo.kb_get("NT-3").category == "billing"  # from the recommended ticket
    assert service.repo.stats()["suggestion_used"] == 1


def test_resolve_errors(service: TicketService) -> None:
    with pytest.raises(NotFoundError):
        service.resolve("NT-99", ResolveRequest(resolution_notes="Fixed the thing for them."))
    service.analyze(ticket("NT-3", NT3))
    with pytest.raises(InvalidRequestError):
        service.resolve("NT-3", ResolveRequest(resolution_notes="Refunded the duplicate.",
                                               used_ticket_id="T-9999"))
    service.resolve("NT-3", ResolveRequest(resolution_notes="Refunded the duplicate."))
    with pytest.raises(ConflictError, match="already resolved"):
        service.resolve("NT-3", ResolveRequest(resolution_notes="Refunded it again."))


def test_resolution_is_redacted_before_it_joins_the_history(service: TicketService) -> None:
    service.analyze(ticket("NT-7", ("Charged twice, card 4111 1111 1111 1111",
                                    "Email jane.doe@acme.test says she was billed twice.")))
    service.resolve("NT-7", ResolveRequest(
        resolution_notes="Refunded; confirmed with jane.doe@acme.test on +1 415-555-0134."))
    kb = service.repo.kb_get("NT-7")
    text = f"{kb.subject} {kb.description} {kb.resolution_notes}"
    assert "4111" not in text and "jane.doe" not in text and "555-0134" not in text
    assert "[EMAIL]" in kb.resolution_notes
    # The agent's own record keeps the original text; only the shared history is redacted.
    assert "jane.doe" in service.get("NT-7").resolution_notes


def test_history_survives_restart(settings) -> None:
    s1 = build_service(settings)
    s1.analyze(ticket("NT-4", NT4))
    s1.resolve("NT-4", ResolveRequest(resolution_notes="Allow-listed our egress IPs."))
    s2 = build_service(settings)  # same DB file: no re-seed, new ticket still searchable
    assert s2.matcher.size == 41 and s2.get("NT-4").status == "resolved"


# ---------------------------------------------------------------- observability
def test_logs_never_contain_ticket_text(service: TicketService, caplog) -> None:
    caplog.set_level(logging.INFO)
    service.analyze(ticket("NT-1", NT1))
    service.resolve("NT-1", ResolveRequest(resolution_notes="Whitelisted our mail domain."))
    logged = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert "ticket_analyzed" in logged and "ticket_resolved" in logged
    assert "password reset email" not in logged and "Whitelisted" not in logged
