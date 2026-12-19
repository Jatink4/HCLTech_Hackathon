"""Urgency: given priority wins; otherwise transparent text rules; open queue sorted by it."""

from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from hcltech_hackathon.service import build_service
from hcltech_hackathon.urgency import assess
from tests.conftest import NT1, NT2, NT3, NT4, ROOT, body, ticket


@pytest.mark.parametrize(("subject_desc", "expected", "reason_word"), [
    (NT1, "high", "access blocked"),      # can't log in
    (NT3, "high", "money"),               # charged twice
    (NT2, "medium", "broken"),            # chart empty
    (NT4, "medium", "broken"),            # integration failing
    (("Former employee can still open dashboards", "Please revoke their access now"),
     "high", "security"),
    (("Dashboard is down for all users", "Nobody in our company can open it"), "high", "outage"),
    (("Dashboards are slow today", "Pages take 20 seconds to open"), "medium", "slow"),
    (("Widgets overlap on small screens", "Layout looks odd on a 13 inch laptop"), "low",
     "no urgency"),
    (("How do I change the logo color?", "Question about branding settings"), "low",
     "no urgency"),
])
def test_rules(subject_desc: tuple[str, str], expected: str, reason_word: str) -> None:
    level, source, reasons = assess(*subject_desc)
    assert level == expected and source == "rules"
    assert any(reason_word in r for r in reasons)


def test_given_priority_always_wins() -> None:
    assert assess(*NT3, given="low") == ("low", "given", ["set by the requester"])


def test_history_spread_is_sensible() -> None:
    tickets = json.loads((ROOT / "data" / "tickets.json").read_text(encoding="utf-8"))["tickets"]
    levels = {t["ticket_id"]: assess(t["subject"], t["description"])[0] for t in tickets}
    assert levels["T-1303"] == levels["T-1004"] == levels["T-1502"] == "high"
    assert levels["T-1202"] == "low"
    assert sum(v == "high" for v in levels.values()) <= 10  # "high" must stay rare to mean much


def test_open_queue_is_most_urgent_first_then_longest_waiting(client: TestClient) -> None:
    client.post("/api/tickets", json=body("NT-2", NT2))                    # medium
    client.post("/api/tickets", json=body("NT-4", NT4, priority="low"))    # given low
    client.post("/api/tickets", json=body("NT-3", NT3))                    # high
    client.post("/api/tickets", json=body("NT-1", NT1))                    # high (newer)
    rows = client.get("/api/tickets?status=open").json()
    assert [(r["ticket_id"], r["urgency"]) for r in rows] == [
        ("NT-3", "high"), ("NT-1", "high"), ("NT-2", "medium"), ("NT-4", "low")]
    assert rows[3]["urgency_source"] == "given"
    only_high = client.get("/api/tickets?status=open&urgency=high").json()
    assert {r["ticket_id"] for r in only_high} == {"NT-1", "NT-3"}
    stats = client.get("/api/stats").json()
    assert (stats["open_high"], stats["open_medium"], stats["open_low"]) == (2, 1, 1)


def test_search_and_known_ticket_show_urgency(service) -> None:
    assert service.search(*NT3).urgency == "high"
    kb = service.repo.kb_get("T-1202")
    a, _ = service.analyze(ticket("T-1202", (kb.subject, kb.description)))
    assert a.outcome == "known_ticket" and a.urgency == "low"


def test_old_database_gets_urgency_backfilled(settings) -> None:
    """A tickets DB created before urgency existed is migrated and back-filled on start."""
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(settings.db_path)
    con.executescript("""
      CREATE TABLE new_tickets (ticket_id TEXT PRIMARY KEY, subject TEXT NOT NULL,
        description TEXT NOT NULL, category TEXT, tags_json TEXT NOT NULL DEFAULT '[]',
        content_hash TEXT NOT NULL, status TEXT NOT NULL, match_level TEXT NOT NULL,
        recommended_ticket_id TEXT, top_score REAL NOT NULL, decided_by TEXT NOT NULL,
        ai_status TEXT, ai_confidence INTEGER, ai_reason TEXT, suggestion TEXT,
        matches_json TEXT NOT NULL, resolution_notes TEXT, used_ticket_id TEXT,
        received_at TEXT NOT NULL, resolved_at TEXT);
    """)
    con.execute("INSERT INTO new_tickets (ticket_id, subject, description, content_hash, status,"
                " match_level, top_score, decided_by, matches_json, received_at) VALUES"
                " ('NT-3', ?, ?, 'h', 'open', 'strong', 0.79, 'keywords', '[]', '2026-01-01')",
                NT3)
    con.commit()
    con.close()
    s = build_service(settings)
    a = s.get("NT-3")
    assert a.urgency == "high" and a.urgency_source == "rules" and a.urgency_reasons
