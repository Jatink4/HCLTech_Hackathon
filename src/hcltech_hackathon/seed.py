"""Load and validate the historical ticket file (data/tickets.json)."""

from __future__ import annotations

import json
from pathlib import Path

from .schemas import KBTicket

REQUIRED = frozenset({"ticket_id", "subject", "description", "resolution_notes", "status",
                      "created_at"})


class SeedError(ValueError):
    pass


def load_seed(path: Path) -> list[KBTicket]:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise SeedError(f"cannot read seed file {path}: {e}") from e
    records = raw.get("tickets") if isinstance(raw, dict) else None
    if not isinstance(records, list):
        raise SeedError("seed file must be an object with a 'tickets' list")
    tickets: list[KBTicket] = []
    seen: set[str] = set()
    for i, rec in enumerate(records):
        if not isinstance(rec, dict):
            raise SeedError(f"ticket at index {i} is not an object")
        missing = REQUIRED - rec.keys()
        if missing:  # a malformed record is an error, never silently skipped
            raise SeedError(f"ticket at index {i} is missing {sorted(missing)}")
        if rec.get("status") != "resolved" or not str(rec.get("resolution_notes", "")).strip():
            continue  # only solved tickets have a fix worth showing
        try:
            t = KBTicket(**{**rec, "source": "seed"})
        except Exception as e:  # pydantic ValidationError, missing key
            raise SeedError(f"invalid ticket at index {i}: {e}") from e
        if t.ticket_id in seen:
            raise SeedError(f"duplicate ticket_id {t.ticket_id}")
        seen.add(t.ticket_id)
        tickets.append(t)
    return tickets
