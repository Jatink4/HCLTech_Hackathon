"""The command-line flow on the provided example file."""

from __future__ import annotations

import json

from hcltech_hackathon.cli import main
from tests.conftest import ROOT

EXAMPLES = ROOT / "data" / "new_tickets_example.json"
HISTORY = ROOT / "data" / "tickets.json"


def test_cli_text_output_on_example_tickets(capsys) -> None:
    assert main([str(EXAMPLES), "--history", str(HISTORY)]) == 0
    out = capsys.readouterr().out
    for tid in ("NT-1", "NT-2", "NT-3", "NT-4"):
        assert tid in out
    assert "STRONG MATCH" in out and "NO CLOSE MATCH" in out and "T-1303" in out


def test_cli_json_output(capsys) -> None:
    assert main([str(EXAMPLES), "--history", str(HISTORY), "--json"]) == 0
    rows = {r["ticket_id"]: r for r in json.loads(capsys.readouterr().out)}
    assert rows["NT-3"]["recommended_ticket_id"] == "T-1303"
    assert rows["NT-2"]["recommended_ticket_id"] == "T-1201"
    assert rows["NT-1"]["match_level"] == "possible"
    assert rows["NT-4"]["match_level"] == "none"


def test_cli_reports_invalid_tickets(tmp_path, capsys) -> None:
    f = tmp_path / "t.json"
    f.write_text(json.dumps({"new_tickets": [
        {"ticket_id": "bad id", "subject": "Login", "description": "Cannot log in at all."},
        {"ticket_id": "NT-9", "subject": "Charged twice", "description": "Two charges on card."},
    ]}), encoding="utf-8")
    assert main([str(f), "--history", str(HISTORY)]) == 2
    captured = capsys.readouterr()
    assert "INVALID" in captured.err and "ticket_id" in captured.err and "NT-9" in captured.out
