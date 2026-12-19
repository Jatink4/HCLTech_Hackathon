"""Command line: show similar past tickets for a file of new tickets. No server, nothing saved.

Usage:
  uv run python -m hcltech_hackathon.cli data/new_tickets_example.json
  uv run python -m hcltech_hackathon.cli data/new_tickets_example.json --ai --json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from pydantic import ValidationError

from .ai import AIService, GroqProvider
from .matcher import Matcher
from .schemas import NewTicket
from .seed import load_seed
from .service import decide, to_search_result
from .urgency import assess

LABEL = {"strong": "STRONG MATCH", "possible": "POSSIBLE MATCH - check root cause",
         "none": "NO CLOSE MATCH"}


def _live_ai() -> AIService:
    from dotenv import dotenv_values  # shipped with pydantic-settings

    env = {**dotenv_values(".env"), **os.environ}
    key = (env.get("GROQ_API_KEY") or "").strip()
    if not key:
        raise SystemExit("--ai needs GROQ_API_KEY in .env or the environment")
    return AIService(GroqProvider(key, env.get("GROQ_MODEL") or "openai/gpt-oss-120b",
                                  "https://api.groq.com/openai/v1", 15.0))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Find similar past tickets for new tickets")
    ap.add_argument("file", type=Path, help='JSON with {"new_tickets": [...]} or a list')
    ap.add_argument("--history", type=Path, default=Path("data/tickets.json"))
    ap.add_argument("-k", type=int, default=3)
    ap.add_argument("--strong", type=float, default=0.70)
    ap.add_argument("--possible", type=float, default=0.45)
    ap.add_argument("--ai", action="store_true", help="add the Groq check (needs GROQ_API_KEY)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of text")
    args = ap.parse_args(argv)

    raw = json.loads(args.file.read_text(encoding="utf-8"))
    records = raw.get("new_tickets", []) if isinstance(raw, dict) else raw
    matcher = Matcher(load_seed(args.history), args.strong, args.possible)
    ai = _live_ai() if args.ai else AIService(None)

    out, exit_code = [], 0
    for i, rec in enumerate(records):
        try:
            t = NewTicket.model_validate(rec)  # schema + ticket-ID format first
        except ValidationError as e:
            fields = ", ".join(".".join(map(str, err["loc"])) for err in e.errors())
            print(f"[{i}] INVALID ticket ({fields})", file=sys.stderr)
            exit_code = 2
            continue
        sr = to_search_result(decide(matcher, ai, t.subject, t.description, k=args.k),
                              assess(t.subject, t.description, t.priority))
        out.append({"ticket_id": t.ticket_id, "subject": t.subject, **sr.model_dump(mode="json")})

    if args.json:
        print(json.dumps(out, indent=2))
        return exit_code
    order = {"high": 0, "medium": 1, "low": 2}
    for r in sorted(out, key=lambda r: order[r["urgency"]]):  # most urgent first
        print(f"\n[{r['urgency'].upper():6}] {r['ticket_id']}  {r['subject']}")
        print(f"  urgency: {'; '.join(r['urgency_reasons'])}")
        print(f"  -> {LABEL[r['match_level']]}  (top score {r['top_score']:.0%},"
              f" decided by {r['decided_by']}, ai: {r['ai']['status']})")
        if r["ai"]["status"] == "used":
            print(f"  AI check ({r['ai']['confidence']}% sure): {r['ai']['reason']}")
        if r["suggestion"]:
            print(f"  Suggested next step: {r['suggestion']}")
        for m in r["matches"]:
            star = "*" if m["ticket_id"] == r["recommended_ticket_id"] else " "
            print(f"  {star} {m['ticket_id']:7} {m['score']:4.0%}  {m['subject']}")
            print(f"      matched on: {', '.join(m['shared_terms']) or '-'}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
