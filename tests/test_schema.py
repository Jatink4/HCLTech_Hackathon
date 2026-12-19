"""Ticket schema validation (ticket ID first) and text guardrails."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from hcltech_hackathon import guardrails as g
from hcltech_hackathon.schemas import NewTicket, ResolveRequest

OK = {"ticket_id": "NT-1", "subject": "Login broken", "description": "Users cannot log in today."}


# ---------------------------------------------------------------- ticket ID
@pytest.mark.parametrize(("raw", "expected"), [
    ("NT-1", "NT-1"), ("T-1001", "T-1001"), (" nt-42 ", "NT-42"),
    ("ABCDE-12345678", "ABCDE-12345678"),
])
def test_valid_ticket_ids_are_normalised(raw: str, expected: str) -> None:
    assert NewTicket(**{**OK, "ticket_id": raw}).ticket_id == expected


@pytest.mark.parametrize("bad", [
    "", "NT1", "NT-", "-12", "NT-1a", "N T-1", "TOOLONG-1", "NT-123456789", "NT-1; DROP TABLE",
    "../T-1", 12, None,
])
def test_invalid_ticket_ids_are_rejected(bad: object) -> None:
    with pytest.raises(ValidationError) as e:
        NewTicket(**{**OK, "ticket_id": bad})
    assert e.value.errors()[0]["loc"] == ("ticket_id",)


def test_ticket_id_is_required() -> None:
    with pytest.raises(ValidationError):
        NewTicket(subject=OK["subject"], description=OK["description"])


# ---------------------------------------------------------------- other fields
@pytest.mark.parametrize(("field", "value"), [
    ("subject", "ab"), ("subject", "x" * 201), ("description", "too short"),
    ("description", "x" * 4001), ("description", "   \n\t  "), ("category", "marketing"),
    ("tags", ["Not A Slug!"]), ("tags", [f"t{i}" for i in range(11)]), ("created_at", "yesterday"),
    ("priority", "urgent"),
])
def test_field_limits(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        NewTicket(**{**OK, field: value})


def test_unknown_fields_are_rejected() -> None:
    with pytest.raises(ValidationError, match="extra"):
        NewTicket(**OK, assignee="bob")


def test_control_characters_are_stripped_and_tags_lowercased() -> None:
    t = NewTicket(**{**OK, "subject": "Login\x00 broken\x07", "tags": [" SSO ", "okta"],
                     "category": "auth", "created_at": "2025-12-01"})
    assert t.subject == "Login broken" and t.tags == ["sso", "okta"]


def test_resolve_request_validation() -> None:
    assert ResolveRequest(resolution_notes="Refunded the charge.", used_ticket_id="t-1303"
                          ).used_ticket_id == "T-1303"
    with pytest.raises(ValidationError):
        ResolveRequest(resolution_notes="short")


# ---------------------------------------------------------------- guardrails
@pytest.mark.parametrize(("text", "placeholder"), [
    ("mail me at jane.doe@acme.test", "[EMAIL]"),
    ("card 4111 1111 1111 1111 please", "[CARD]"),
    ("call +1 415-555-0134", "[PHONE]"),
    ("key sk-live_abcdefghijklmnop", "[SECRET]"),
])
def test_redact_replaces_pii(text: str, placeholder: str) -> None:
    assert placeholder in g.redact(text)


@pytest.mark.parametrize("text", [
    "see T-1104 from 2025-10-03", "HTTP 500 on /v2/orders", "order 1234 5678 9012 3456",
])
def test_redact_leaves_non_pii_alone(text: str) -> None:
    assert g.redact(text) == text  # the last one fails Luhn, so it is not a card


def test_fix_line_takes_the_fix_not_the_cause() -> None:
    notes = ("A retry mechanism double-charged the card. "
             "Refunded the duplicate charge and added idempotency keys.")
    assert g.fix_line(notes) == "Refunded the duplicate charge and added idempotency keys."
    assert g.fix_line("Restarted the job.") == "Restarted the job."
    assert len(g.fix_line("x" * 500)) == 220
