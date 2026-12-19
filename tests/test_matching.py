"""Core search logic: seed data, normalisation, ranking and match levels."""

from __future__ import annotations

import json

import pytest

from hcltech_hackathon.matcher import Matcher
from hcltech_hackathon.schemas import KBTicket
from hcltech_hackathon.seed import SeedError, load_seed
from hcltech_hackathon.textnorm import normalize
from tests.conftest import NT1, NT2, NT3, NT4, ROOT


@pytest.fixture(scope="module")
def kb() -> list[KBTicket]:
    return load_seed(ROOT / "data" / "tickets.json")


@pytest.fixture(scope="module")
def matcher(kb: list[KBTicket]) -> Matcher:
    return Matcher(kb, 0.70, 0.45)


# ---------------------------------------------------------------- data integrity
def test_seed_loads_all_40_resolved_tickets(kb: list[KBTicket]) -> None:
    assert len(kb) == 40 and len({t.ticket_id for t in kb}) == 40
    assert {t.category for t in kb} == {"auth", "sync", "render", "billing", "export", "perm",
                                        "perf", "api"}


def test_seed_skips_unresolved_and_rejects_duplicates(tmp_path) -> None:
    recs = json.loads((ROOT / "data" / "tickets.json").read_text(encoding="utf-8"))["tickets"]
    open_one = {**recs[1], "status": "open"}
    f = tmp_path / "s.json"
    f.write_text(json.dumps({"tickets": [recs[0], open_one]}), encoding="utf-8")
    assert [t.ticket_id for t in load_seed(f)] == [recs[0]["ticket_id"]]
    f.write_text(json.dumps({"tickets": [recs[0], recs[0]]}), encoding="utf-8")
    with pytest.raises(SeedError, match="duplicate"):
        load_seed(f)


@pytest.mark.parametrize("content", ["[]", '{"tickets": [{"ticket_id": "bad id"}]}', "not json"])
def test_seed_rejects_wrong_shape(tmp_path, content: str) -> None:
    f = tmp_path / "bad.json"
    f.write_text(content, encoding="utf-8")
    with pytest.raises(SeedError):
        load_seed(f)


# ---------------------------------------------------------------- normalisation
def test_word_order_is_ignored() -> None:
    assert sorted(normalize("charged twice billing cycle").split()) == sorted(
        normalize("billing cycle twice charged").split())


def test_synonyms_stems_and_contractions() -> None:
    assert normalize("I was double charged") == normalize("charged twice")
    assert normalize("sign in") == normalize("login")
    assert normalize("charges") == normalize("charged") == normalize("charging")
    assert normalize("it's blank and can't load") == normalize("empty load")


# ---------------------------------------------------------------- the 4 example tickets
def test_nt3_double_charge_is_strong_match(matcher: Matcher) -> None:
    r = matcher.match(*NT3)
    assert r.best.ticket.ticket_id == "T-1303" and matcher.level(r.top_score) == "strong"


def test_nt2_blank_chart_is_possible_match(matcher: Matcher) -> None:
    r = matcher.match(*NT2)
    assert r.best.ticket.ticket_id == "T-1201" and matcher.level(r.top_score) == "possible"
    assert {"chart", "revenue"} <= set(r.best.shared_terms)


def test_edge_nt1_lexical_trap_is_never_strong(matcher: Matcher) -> None:
    """NT-1 shares 'password reset' with T-1001 but the cause differs (missing email)."""
    r = matcher.match(*NT1)
    assert r.best.ticket.ticket_id == "T-1001"
    assert matcher.level(r.top_score) == "possible"
    assert "T-1403" in [m.ticket.ticket_id for m in r.top]  # the "email stopped arriving" hint


def test_edge_nt4_novel_snowflake_has_no_close_match(matcher: Matcher) -> None:
    r = matcher.match(*NT4)
    assert matcher.level(r.top_score) == "none"
    assert all(m.ticket.category == "sync" for m in r.top)  # closest context is still relevant


# ---------------------------------------------------------------- ranking behaviour
def test_exact_and_jumbled_repeat(matcher: Matcher, kb: list[KBTicket]) -> None:
    t = next(t for t in kb if t.ticket_id == "T-1303")
    assert matcher.match(t.subject, t.description).top_score == pytest.approx(1.0)
    # Single words are order-free; multi-word synonym phrases only match in order.
    jumbled = " ".join(reversed(f"{t.subject} {t.description}".split()))
    r = matcher.match(jumbled, "")
    assert r.best.ticket.ticket_id == "T-1303" and r.top_score >= 0.95


def test_shared_terms_are_readable_words(matcher: Matcher) -> None:
    terms = matcher.match(*NT1).top[1].shared_terms
    assert terms and all(len(w) > 1 and "'" not in w for w in terms)
    assert "email" in terms


def test_gibberish_matches_nothing(matcher: Matcher) -> None:
    r = matcher.match("asdf qwer", "zxcv lorem ipsum hjkl")
    assert r.top == () and matcher.level(r.top_score) == "none"


def test_ties_break_deterministically_by_ticket_id(kb: list[KBTicket]) -> None:
    twins = [kb[0].model_copy(update={"ticket_id": tid}) for tid in ("T-9002", "T-9001")]
    r = Matcher(twins, 0.7, 0.45).match(kb[0].subject, kb[0].description)
    assert [s.ticket.ticket_id for s in r.top] == ["T-9001", "T-9002"]


def test_rebuild_makes_new_resolution_searchable(kb: list[KBTicket]) -> None:
    m = Matcher(kb, 0.70, 0.45)
    new = KBTicket(ticket_id="NT-4", subject=NT4[0], description=NT4[1],
                   resolution_notes="Allow-listed our egress IPs in Snowflake.",
                   created_at="2025-12-01", source="agent")
    m.rebuild([*kb, new])
    r = m.match("Snowflake sync failing", "Our Snowflake warehouse integration keeps failing")
    assert r.best.ticket.ticket_id == "NT-4"


def test_empty_history_returns_no_matches() -> None:
    m = Matcher([], 0.7, 0.45)
    assert m.size == 0 and m.match("anything", "at all").top == ()
