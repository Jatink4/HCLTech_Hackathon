"""SQLite repository. All SQL lives here; one short-lived connection per operation."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .schemas import KBTicket

SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_tickets (
  ticket_id        TEXT PRIMARY KEY,
  category         TEXT NOT NULL,
  subject          TEXT NOT NULL,
  description      TEXT NOT NULL,
  resolution_notes TEXT NOT NULL,
  tags_json        TEXT NOT NULL DEFAULT '[]',
  created_at       TEXT NOT NULL,
  source           TEXT NOT NULL CHECK (source IN ('seed','agent'))
);

CREATE TABLE IF NOT EXISTS new_tickets (
  ticket_id             TEXT PRIMARY KEY,
  subject               TEXT NOT NULL,
  description           TEXT NOT NULL,
  category              TEXT,
  tags_json             TEXT NOT NULL DEFAULT '[]',
  content_hash          TEXT NOT NULL,
  status                TEXT NOT NULL CHECK (status IN ('open','resolved')),
  match_level           TEXT NOT NULL CHECK (match_level IN ('strong','possible','none')),
  urgency               TEXT NOT NULL DEFAULT 'medium' CHECK (urgency IN ('high','medium','low')),
  urgency_source        TEXT,
  urgency_reasons_json  TEXT NOT NULL DEFAULT '[]',
  recommended_ticket_id TEXT,
  top_score             REAL NOT NULL,
  decided_by            TEXT NOT NULL,
  ai_status             TEXT,
  ai_confidence         INTEGER,
  ai_reason             TEXT,
  suggestion            TEXT,
  matches_json          TEXT NOT NULL,
  resolution_notes      TEXT,
  used_ticket_id        TEXT,
  received_at           TEXT NOT NULL,
  resolved_at           TEXT
);
CREATE INDEX IF NOT EXISTS ix_new_tickets_status ON new_tickets(status, received_at);
"""

# Columns added after the first release: (table, column, SQL type). Additive only.
_ADDED_COLUMNS = (
    ("new_tickets", "urgency", "TEXT NOT NULL DEFAULT 'medium'"),
    ("new_tickets", "urgency_source", "TEXT"),
    ("new_tickets", "urgency_reasons_json", "TEXT NOT NULL DEFAULT '[]'"),
)
_URGENCY_SORT = "CASE urgency WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END"

_NEW_COLS = (
    "ticket_id, subject, description, category, tags_json, content_hash, status, match_level, "
    "urgency, urgency_source, urgency_reasons_json, "
    "recommended_ticket_id, top_score, decided_by, ai_status, ai_confidence, ai_reason, "
    "suggestion, matches_json, resolution_notes, used_ticket_id, received_at, resolved_at"
)


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class DuplicateTicketError(Exception):
    """Raised when inserting a ticket_id that already exists (e.g. a concurrent re-submit)."""


class Repository:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def conn(self) -> Iterator[sqlite3.Connection]:
        con = sqlite3.connect(self.db_path, timeout=5.0)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA busy_timeout=5000")
        try:
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def migrate(self) -> None:
        with self.conn() as c:
            c.executescript(SCHEMA)
            for table, col, sql_type in _ADDED_COLUMNS:
                existing = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
                if col not in existing:  # names come from the constant above, not user input
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {sql_type}")

    def new_missing_urgency(self) -> list[dict[str, Any]]:
        """Rows saved before urgency existed (urgency_source is NULL)."""
        with self.conn() as c:
            return [dict(r) for r in c.execute(
                "SELECT ticket_id, subject, description FROM new_tickets"
                " WHERE urgency_source IS NULL").fetchall()]

    def new_set_urgency(self, ticket_id: str, urgency: str, source: str,
                        reasons: list[str]) -> None:
        with self.conn() as c:
            c.execute("UPDATE new_tickets SET urgency=?, urgency_source=?, urgency_reasons_json=?"
                      " WHERE ticket_id=?", (urgency, source, json.dumps(reasons), ticket_id))

    def ping(self) -> bool:
        with self.conn() as c:
            return c.execute("SELECT 1").fetchone()[0] == 1

    # ------------------------------------------------------------ history
    def kb_count(self) -> int:
        with self.conn() as c:
            return c.execute("SELECT COUNT(*) FROM kb_tickets").fetchone()[0]

    def kb_insert_ignore(self, tickets: list[KBTicket]) -> int:
        rows = [
            (t.ticket_id, t.category, t.subject, t.description, t.resolution_notes,
             json.dumps(t.tags), t.created_at.isoformat(), t.source)
            for t in tickets
        ]
        with self.conn() as c:
            before = c.total_changes
            c.executemany(
                "INSERT OR IGNORE INTO kb_tickets (ticket_id, category, subject, description,"
                " resolution_notes, tags_json, created_at, source) VALUES (?,?,?,?,?,?,?,?)",
                rows,
            )
            return c.total_changes - before

    def kb_get(self, ticket_id: str) -> KBTicket | None:
        with self.conn() as c:
            r = c.execute("SELECT * FROM kb_tickets WHERE ticket_id=?", (ticket_id,)).fetchone()
        return _to_kb(r) if r else None

    def kb_all(self) -> list[KBTicket]:
        with self.conn() as c:
            rows = c.execute("SELECT * FROM kb_tickets ORDER BY ticket_id").fetchall()
        return [_to_kb(r) for r in rows]

    # ------------------------------------------------------------ new tickets
    def new_insert(self, row: dict[str, Any]) -> None:
        cols = _NEW_COLS.split(", ")
        placeholders = ",".join("?" * len(cols))
        with self.conn() as c:
            try:
                c.execute(f"INSERT INTO new_tickets ({_NEW_COLS}) VALUES ({placeholders})",  # noqa: S608
                          [row.get(col) for col in cols])
            except sqlite3.IntegrityError as e:
                raise DuplicateTicketError(str(e)) from e

    def new_get(self, ticket_id: str) -> dict[str, Any] | None:
        with self.conn() as c:
            r = c.execute(f"SELECT {_NEW_COLS} FROM new_tickets WHERE ticket_id=?",  # noqa: S608
                          (ticket_id,)).fetchone()
        return dict(r) if r else None

    def new_list(self, *, status: str | None = None, urgency: str | None = None,
                 limit: int = 100) -> list[dict[str, Any]]:
        """Open tickets: most urgent first, then oldest first (waiting longest).
        Other lists: newest first."""
        sql = f"SELECT {_NEW_COLS} FROM new_tickets"  # noqa: S608
        where, args = [], []
        if status:
            where.append("status=?")
            args.append(status)
        if urgency:
            where.append("urgency=?")
            args.append(urgency)
        if where:
            sql += " WHERE " + " AND ".join(where)
        if status == "open":
            sql += f" ORDER BY {_URGENCY_SORT}, received_at ASC, rowid ASC LIMIT ?"
        else:
            sql += " ORDER BY COALESCE(resolved_at, received_at) DESC, ticket_id DESC LIMIT ?"
        with self.conn() as c:
            return [dict(r) for r in c.execute(sql, (*args, limit)).fetchall()]

    def resolve(self, ticket_id: str, *, resolution_notes: str, used_ticket_id: str | None,
                kb_ticket: KBTicket) -> bool:
        """Mark resolved AND add to the history in one transaction. False if it wasn't open."""
        t = kb_ticket
        with self.conn() as c:
            cur = c.execute(
                "UPDATE new_tickets SET status='resolved', resolution_notes=?, used_ticket_id=?,"
                " resolved_at=? WHERE ticket_id=? AND status='open'",
                (resolution_notes, used_ticket_id, utcnow(), ticket_id),
            )
            if cur.rowcount != 1:
                return False
            c.execute(
                "INSERT OR REPLACE INTO kb_tickets (ticket_id, category, subject, description,"
                " resolution_notes, tags_json, created_at, source) VALUES (?,?,?,?,?,?,?,?)",
                (t.ticket_id, t.category, t.subject, t.description, t.resolution_notes,
                 json.dumps(t.tags), t.created_at.isoformat(), t.source),
            )
            return True

    def stats(self) -> dict[str, int]:
        with self.conn() as c:
            by_status = dict(c.execute(
                "SELECT status, COUNT(*) FROM new_tickets GROUP BY status").fetchall())
            by_level = dict(c.execute(
                "SELECT match_level, COUNT(*) FROM new_tickets GROUP BY match_level").fetchall())
            used = c.execute(
                "SELECT COUNT(*) FROM new_tickets WHERE status='resolved'"
                " AND used_ticket_id IS NOT NULL").fetchone()[0]
            open_by_urgency = dict(c.execute(
                "SELECT urgency, COUNT(*) FROM new_tickets WHERE status='open'"
                " GROUP BY urgency").fetchall())
        return {
            "analyzed": sum(by_status.values()),
            "open": by_status.get("open", 0),
            "resolved": by_status.get("resolved", 0),
            "strong": by_level.get("strong", 0),
            "possible": by_level.get("possible", 0),
            "none": by_level.get("none", 0),
            "suggestion_used": used,
            "open_high": open_by_urgency.get("high", 0),
            "open_medium": open_by_urgency.get("medium", 0),
            "open_low": open_by_urgency.get("low", 0),
        }


def _to_kb(r: sqlite3.Row) -> KBTicket:
    return KBTicket(
        ticket_id=r["ticket_id"], category=r["category"], subject=r["subject"],
        description=r["description"], resolution_notes=r["resolution_notes"],
        tags=json.loads(r["tags_json"]), created_at=r["created_at"][:10], source=r["source"],
    )
