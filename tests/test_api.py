"""HTTP API: auth, status codes for the ticket-ID checks, validation, CORS, config."""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from hcltech_hackathon.api import create_app
from hcltech_hackathon.config import Settings
from tests.conftest import API_KEY, NT1, NT3, NT4, body


def test_health_needs_no_key(settings: Settings) -> None:
    with TestClient(create_app(settings)) as c:
        r = c.get("/health")
    assert r.status_code == 200
    assert r.json() | {"version": "x"} == {"history_size": 40, "ai": "disabled", "db": "ok",
                                           "status": "ok", "version": "x"}


@pytest.mark.parametrize("key", [None, "wrong-key-0123456789"])
def test_api_requires_valid_key(settings: Settings, key: str | None) -> None:
    with TestClient(create_app(settings)) as c:
        headers = {"X-API-Key": key} if key else {}
        assert c.post("/api/tickets", json=body("NT-3", NT3), headers=headers).status_code == 401


def test_ticket_status_codes_follow_the_id_check(client: TestClient) -> None:
    r = client.post("/api/tickets", json=body("NT-3", NT3))
    assert r.status_code == 201 and r.json()["outcome"] == "analyzed"
    assert r.json()["match_level"] == "strong"
    r = client.post("/api/tickets", json=body("nt-3", NT3))
    assert r.status_code == 200 and r.json()["outcome"] == "already_analyzed"
    r = client.post("/api/tickets", json=body("NT-3", NT4))
    assert r.status_code == 409 and r.json()["error"] == "conflict"
    past = client.get("/api/history/T-1201").json()
    r = client.post("/api/tickets", json={"ticket_id": "T-1201", "subject": past["subject"],
                                          "description": past["description"]})
    assert r.status_code == 200 and r.json()["outcome"] == "known_ticket"


def test_validation_errors_name_the_field_but_never_echo_input(client: TestClient) -> None:
    secret = "jane.doe@acme.test 4111 1111 1111 1111"
    r = client.post("/api/tickets", json={"ticket_id": "bad id", "subject": secret,
                                          "description": "x", "assignee": "bob"})
    assert r.status_code == 422
    fields = {d["field"] for d in r.json()["detail"]}
    assert {"ticket_id", "description", "assignee"} <= fields
    assert "jane.doe" not in r.text and "4111" not in r.text and "bad id" not in r.text


def test_full_agent_flow_over_http(client: TestClient) -> None:
    client.post("/api/tickets", json=body("NT-4", NT4, category="sync"))
    client.post("/api/tickets", json=body("NT-1", NT1))
    open_ids = [t["ticket_id"] for t in client.get("/api/tickets?status=open").json()]
    assert set(open_ids) == {"NT-1", "NT-4"}

    r = client.post("/api/tickets/nt-4/resolve",
                    json={"resolution_notes": "Allow-listed our egress IPs in Snowflake."})
    assert r.status_code == 200 and r.json()["status"] == "resolved"
    assert client.get("/api/history/NT-4").json()["category"] == "sync"
    assert client.post("/api/tickets/NT-4/resolve",
                       json={"resolution_notes": "Again and again."}).status_code == 409
    assert client.post("/api/tickets/NT-1/resolve", json={
        "resolution_notes": "Mail domain was blocked.", "used_ticket_id": "T-9999"}
    ).status_code == 422

    stats = client.get("/api/stats").json()
    assert stats == {"history_size": 41, "analyzed": 2, "open": 1, "resolved": 1,
                     "strong": 0, "possible": 1, "none": 1, "suggestion_used": 0,
                     "open_high": 1, "open_medium": 0, "open_low": 0}


def test_search_saves_nothing(client: TestClient) -> None:
    r = client.post("/api/search", json={"subject": NT3[0], "description": NT3[1], "k": 5})
    assert r.status_code == 200 and len(r.json()["matches"]) == 5
    assert r.json()["recommended_ticket_id"] == "T-1303"
    assert client.get("/api/stats").json()["analyzed"] == 0


@pytest.mark.parametrize("path", ["/api/tickets/NT-404", "/api/history/T-9999"])
def test_unknown_ids_return_404(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 404


def test_malformed_path_id_returns_422(client: TestClient) -> None:
    assert client.get("/api/history/not-an-id").status_code == 422


def test_request_id_generated_and_echoed(client: TestClient) -> None:
    assert uuid.UUID(client.get("/health").headers["X-Request-ID"])
    rid = str(uuid.uuid4())
    assert client.get("/health", headers={"X-Request-ID": rid}).headers["X-Request-ID"] == rid


def test_cors_allows_only_configured_origins(client: TestClient) -> None:
    pre = {"Access-Control-Request-Method": "POST"}
    ok = client.options("/api/tickets", headers={"Origin": "http://allowed.example", **pre})
    bad = client.options("/api/tickets", headers={"Origin": "http://evil.example", **pre})
    assert ok.headers.get("access-control-allow-origin") == "http://allowed.example"
    assert "access-control-allow-origin" not in bad.headers


@pytest.mark.parametrize("overrides", [
    {"api_key": "short"},
    {"cors_origins": ["*"]},
    {"strong_match_min": 0.4, "possible_match_min": 0.5},
    {"top_k": 0},
])
def test_settings_reject_unsafe_config(tmp_path, overrides: dict) -> None:
    base = {"_env_file": None, "api_key": API_KEY, "db_path": tmp_path / "x.db"}
    with pytest.raises(ValidationError):
        Settings(**{**base, **overrides})


def test_cors_origins_parse_from_comma_string(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CORS_ORIGINS", "http://a.example, http://b.example")
    s = Settings(_env_file=None, api_key=API_KEY, db_path=tmp_path / "x.db")
    assert s.cors_origins == ["http://a.example", "http://b.example"]
