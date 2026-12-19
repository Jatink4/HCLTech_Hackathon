"""The golden-set evaluation runs in CI: quality gates and the AI path (with an oracle)."""

from __future__ import annotations

import json

from evals.run_evals import GOLDEN, run
from hcltech_hackathon.ai import AIService


def test_keyword_mode_meets_gates() -> None:
    report = run()
    assert all(report["gates"].values()), report["gates"]
    m = report["metrics"]
    assert m["wrong_strong"] == 0 and m["recall_at_3"] == 1.0
    assert m["level_matches_expected"] == m["cases"]


def test_stricter_threshold_never_creates_wrong_strong_labels() -> None:
    assert run(strong=0.80)["metrics"]["wrong_strong"] == 0


class OracleAI:
    """Answers like a perfect judge using the golden labels (tests the AI wiring, not Groq)."""

    name = "oracle"

    def __init__(self) -> None:
        cases = json.loads(GOLDEN.read_text(encoding="utf-8"))["cases"]
        self.answers = {c["subject"]: c["expected_ticket"] for c in cases}

    def complete_json(self, system: str, user: str) -> str:
        subject = user.split("Subject: ", 1)[1].split("\n", 1)[0]
        expected = self.answers[subject]
        first = user.split('<past_ticket id="', 1)[1].split('"', 1)[0]
        return json.dumps({"best_ticket_id": expected or first, "same_issue": bool(expected),
                           "confidence": 95, "reason": "oracle",
                           "suggestion": "Apply the past fix." if expected else ""})


def test_ai_mode_fixes_hard_paraphrases_without_wrong_strong_labels() -> None:
    m = run(ai=AIService(OracleAI()))["metrics"]
    assert m["wrong_strong"] == 0
    assert m["ai_upgrades_correct"] >= 3            # G16-G18 (+ the "possible" rephrasings)
    assert m["strong_rate_on_genuine"] == 1.0       # every genuine repeat ends up strong
