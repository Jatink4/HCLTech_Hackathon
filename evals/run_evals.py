"""Golden-set evaluation of similar-ticket search.

Usage:
  uv run python -m evals.run_evals                 # keyword search only (offline, deterministic)
  uv run python -m evals.run_evals --ai            # + live Groq check (needs GROQ_API_KEY)
  options: --strong 0.70 --possible 0.45 --no-gate --pace 8
  (--pace: seconds between AI calls; Groq's free tier allows ~8k tokens/min and ~100 requests/day)

Gates (exit code 1 if any fails):
  wrong_strong == 0                 a "strong" label on the wrong ticket (or where none applies)
  top1_correct_standard >= 11/12    keyword ranking quality (keyword mode)
  recall_at_3 >= 0.90               the right ticket is among the 3 shown (keyword mode)
  latency p95 < 50 ms               keyword search speed (keyword mode)
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from pathlib import Path
from typing import Any

from hcltech_hackathon.ai import AIService, GroqProvider
from hcltech_hackathon.matcher import Matcher
from hcltech_hackathon.seed import load_seed
from hcltech_hackathon.service import decide

ROOT = Path(__file__).resolve().parent.parent
GOLDEN = ROOT / "evals" / "golden_dataset.json"
SEED = ROOT / "data" / "tickets.json"


def live_ai() -> AIService:
    from dotenv import dotenv_values  # shipped with pydantic-settings

    env = {**dotenv_values(ROOT / ".env"), **os.environ}
    key = (env.get("GROQ_API_KEY") or "").strip()
    if not key:
        raise SystemExit("--ai needs GROQ_API_KEY in .env or the environment")
    return AIService(GroqProvider(key, env.get("GROQ_MODEL") or "openai/gpt-oss-120b",
                                  "https://api.groq.com/openai/v1", 15.0))


def run(strong: float = 0.70, possible: float = 0.45, ai: AIService | None = None,
        ai_min_score: float = 0.15, ai_min_confidence: int = 85,
        pace_s: float = 0.0) -> dict[str, Any]:
    matcher = Matcher(load_seed(SEED), strong, possible)
    ai = ai or AIService(None)
    cases = json.loads(GOLDEN.read_text(encoding="utf-8"))["cases"]
    rows, latencies = [], []
    for i, c in enumerate(cases):
        if ai.enabled and pace_s and i:
            time.sleep(pace_s)  # stay under the provider's rate limit
        t0 = time.perf_counter()
        d = decide(matcher, ai, c["subject"], c["description"], k=3,
                   ai_min_score=ai_min_score, ai_min_confidence=ai_min_confidence)
        latencies.append((time.perf_counter() - t0) * 1000)
        shown = [m.ticket.ticket_id for m in d.result.top]
        rec = d.recommended.ticket.ticket_id if d.recommended else None
        expected = c["expected_ticket"]
        rows.append({
            "id": c["id"], "kind": c["kind"], "shown": shown, "recommended": rec,
            "score": d.result.top_score, "level": d.level, "decided_by": d.decided_by,
            "ai_status": d.ai_status, "ai_confidence": d.ai_confidence,
            "expected_ticket": expected, "expected_level": c["expected_level"],
            "top1": expected is not None and bool(shown) and shown[0] == expected,
            "in_top3": expected is not None and expected in shown,
            "level_ok": d.level == c["expected_level"],
            "wrong_strong": d.level == "strong" and (expected is None or rec != expected),
            # AI turned a non-strong keyword result into a correct strong one
            "ai_upgrade": (d.decided_by == "ai" and d.level == "strong" and rec == expected
                           and c["expected_level"] != "strong"),
            "ai_confirm": (d.decided_by == "ai" and d.level == "strong" and rec == expected
                           and c["expected_level"] == "strong"),
            "ai_downgrade": d.decided_by == "ai" and d.level != "strong",
        })
    standard = [r for r in rows if r["expected_ticket"] and r["kind"] != "paraphrase_hard"]
    genuine = [r for r in rows if r["expected_ticket"]]
    lat = sorted(latencies)
    metrics = {
        "mode": "keywords+ai" if ai.enabled else "keywords",
        "cases": len(rows),
        "wrong_strong": sum(r["wrong_strong"] for r in rows),
        "top1_correct_standard": sum(r["top1"] for r in standard),
        "standard_cases": len(standard),
        "top1_correct_genuine": sum(r["top1"] for r in genuine),
        "recall_at_3": round(sum(r["in_top3"] for r in genuine) / len(genuine), 3),
        "strong_rate_on_genuine": round(
            sum(r["level"] == "strong" for r in genuine) / len(genuine), 3),
        "level_matches_expected": sum(r["level_ok"] for r in rows),
        "ai_upgrades_correct": sum(r["ai_upgrade"] for r in rows),
        "ai_confirms": sum(r["ai_confirm"] for r in rows),
        "ai_downgrades": sum(r["ai_downgrade"] for r in rows),
        "ai_calls": sum(r["ai_status"] == "used" for r in rows),
        "ai_fallbacks": sum(r["ai_status"] not in ("used", "not_needed", "disabled")
                            for r in rows),
        "latency_ms_p50": round(statistics.median(latencies), 2),
        "latency_ms_p95": round(lat[max(0, round(0.95 * len(lat)) - 1)], 2),
    }
    gates = {"wrong_strong == 0": metrics["wrong_strong"] == 0}
    if not ai.enabled:
        gates["top1_correct_standard >= 11"] = metrics["top1_correct_standard"] >= 11
        gates["recall_at_3 >= 0.90"] = metrics["recall_at_3"] >= 0.90
        gates["latency_ms_p95 < 50"] = metrics["latency_ms_p95"] < 50
    return {"metrics": metrics, "gates": gates, "rows": rows}


def main() -> int:
    ap = argparse.ArgumentParser(description="Golden-set evaluation of similar-ticket search")
    ap.add_argument("--strong", type=float, default=0.70)
    ap.add_argument("--possible", type=float, default=0.45)
    ap.add_argument("--ai", action="store_true", help="add the live Groq check")
    ap.add_argument("--no-gate", action="store_true")
    ap.add_argument("--pace", type=float, default=8.0, help="seconds between AI calls (--ai)")
    args = ap.parse_args()
    report = run(args.strong, args.possible, live_ai() if args.ai else None,
                 pace_s=args.pace)

    print(f"{'id':4} {'kind':15} {'shown (top 3)':26} {'kw':>5} {'level':9} {'by':8} "
          f"{'ai%':>4} {'expected':9} result")
    for r in report["rows"]:
        verdict = ("WRONG STRONG" if r["wrong_strong"] else "AI upgrade" if r["ai_upgrade"]
                   else "AI confirms" if r["ai_confirm"]
                   else "AI downgrade" if r["ai_downgrade"]
                   else "ok" if r["level_ok"] else "level differs")
        print(f"{r['id']:4} {r['kind']:15} {','.join(r['shown']):26} {r['score']:5.2f} "
              f"{r['level']:9} {r['decided_by']:8} {str(r['ai_confidence'] or '-'):>4} "
              f"{str(r['expected_ticket']):9} {verdict}")
    print(json.dumps(report["metrics"], indent=2))
    for name, ok in report["gates"].items():
        print(f"[{'PASS' if ok else 'FAIL'}] {name}")

    out = ROOT / "evals" / "reports" / f"{report['metrics']['mode']}-latest.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return 0 if args.no_gate or all(report["gates"].values()) else 1


if __name__ == "__main__":
    sys.exit(main())
