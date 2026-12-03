"""Work accounting: a paused trial must not solve/replay usable groups.

Rules under test:
* paused trial: <= 1 LP per involved, CNY-anchored group; no exact rate
  reconstruction; all reasons and usable groups still reported;
* producing trial: <= 2 LP per group; both net-value ends and per-ticket
  replay checks still returned;
* headers ``X-LP-Calls`` / ``X-Rebuilt-Groups`` report actual work;
* one trial reads one committed quote snapshot, corrections show up only in
  the next trial.
"""

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

import app.solver as solver_module
from app.db import Database
from app.main import create_app
from app.models import Balance, Quote
from app.repository import QuoteRepository
from app.solver import TrialBlocked, run_trial


def q(ticket, base, quote, lo, hi):
    return Quote("2026-06", ticket, base, quote, Decimal(lo), Decimal(hi))


@pytest.fixture()
def lp_counter(monkeypatch):
    """Count real linprog calls (and exact rebuilds) for one test."""
    calls = {"lp": 0, "exact": 0}
    real_linprog = solver_module.linprog
    real_exact = solver_module._exact_rates

    def counting_linprog(*args, **kwargs):
        calls["lp"] += 1
        return real_linprog(*args, **kwargs)

    def counting_exact(*args, **kwargs):
        calls["exact"] += 1
        return real_exact(*args, **kwargs)

    monkeypatch.setattr(solver_module, "linprog", counting_linprog)
    monkeypatch.setattr(solver_module, "_exact_rates", counting_exact)
    return calls


def make_client(tmp_path):
    return TestClient(create_app(str(tmp_path / "paused.db")))


def add_quote(client, month, ticket, base, quote, lo, hi):
    r = client.post(
        "/quotes",
        json={
            "month": month,
            "ticket_no": ticket,
            "base_ccy": base,
            "quote_ccy": quote,
            "rate_min": lo,
            "rate_max": hi,
        },
    )
    assert r.status_code == 201, r.text


def trial(client, month, balances):
    return client.post(
        "/trials",
        json={
            "month": month,
            "balances": [{"currency": c, "amount": a} for c, a in balances],
        },
    )


# --------------------------------------------------------------------------- #
# Solver-level work accounting
# --------------------------------------------------------------------------- #


def test_paused_trial_uses_one_lp_per_anchored_group_and_no_rebuild(lp_counter):
    quotes = [
        # usable group: directly CNY-anchored
        q("A", "USD", "CNY", "7", "7"),
        # contradictory group with a valid CNY chain
        q("B", "EUR", "CNY", "7.5", "8.0"),
        q("C", "EUR", "CNY", "9.0", "10.0"),
        # no chain at all: no LP should be spent here
        q("D", "CHF", "JPY", "170", "180"),
        # unrelated group: not involved, never probed
        q("E", "GBP", "CNY", "8.0", "8.1"),
    ]
    with pytest.raises(TrialBlocked) as info:
        run_trial(
            "2026-06",
            quotes,
            [
                Balance("USD", Decimal("1")),
                Balance("EUR", Decimal("1")),
                Balance("CHF", Decimal("1")),
            ],
        )
    exc = info.value
    assert exc.lp_calls == 2  # USD probe + EUR probe; no LP for CHF or GBP
    assert exc.rebuild_groups == 0
    assert lp_counter["lp"] == 2
    assert lp_counter["exact"] == 0  # no replayable rates rebuilt

    codes = sorted(r.code for r in exc.reasons)
    assert codes == ["contradictory_quotes", "missing_conversion_chain"]
    # Usable group listed even though the trial is paused; contradictory EUR
    # group and chainless CHF group are not.
    assert [g.group for g in exc.solved] == ["USD"]

    paid = run_trial(
        "2026-06",
        quotes,
        [Balance("USD", Decimal("1"))],
    )
    assert paid.lp_calls == 2  # one per direction
    assert paid.rebuild_groups == 1
    assert lp_counter["exact"] > 0


def test_producing_trial_uses_at_most_two_lps_per_group(lp_counter):
    quotes = [
        q("A", "USD", "CNY", "7", "7"),
        q("B", "EUR", "CNY", "8", "8"),
        q("C", "USD", "EUR", "0.85", "0.9"),
    ]
    result = run_trial(
        "2026-06",
        quotes,
        [Balance("USD", Decimal("100")), Balance("EUR", Decimal("-80"))],
    )
    body = result.as_dict()
    # One component -> two LPs; both ends still carry replayable rates.
    assert result.lp_calls == 2
    assert result.rebuild_groups == 1
    assert lp_counter["lp"] == 2
    for corner in ("minimum", "maximum"):
        assert body[corner]["rates"]
        assert body[corner]["contributions"]
        assert all(c["satisfied"] for c in body[corner]["quote_checks"])


def test_contradictory_anchored_group_is_not_usable():
    """A group with a CNY chain but contradictory quotes must not appear as
    usable, and it still yields a contradiction reason."""
    with pytest.raises(TrialBlocked) as info:
        run_trial(
            "2026-06",
            [q("A", "EUR", "CNY", "7.5", "8.0"), q("B", "EUR", "CNY", "9", "10")],
            [Balance("EUR", Decimal("1"))],
        )
    assert info.value.lp_calls == 1
    assert info.value.solved == []
    assert [r.code for r in info.value.reasons] == ["contradictory_quotes"]


def test_pause_with_no_anchored_groups_spends_no_lp():
    with pytest.raises(TrialBlocked) as info:
        run_trial(
            "2026-06",
            [q("A", "CHF", "JPY", "170", "180")],
            [Balance("CHF", Decimal("1"))],
        )
    assert info.value.lp_calls == 0
    assert info.value.solved == []


# --------------------------------------------------------------------------- #
# HTTP headers and payload shape
# --------------------------------------------------------------------------- #


def test_blocked_trial_headers_report_work_and_keep_shape(tmp_path, lp_counter):
    with make_client(tmp_path) as client:
        add_quote(client, "2026-06", "A", "USD", "CNY", "7", "7")
        add_quote(client, "2026-06", "B", "EUR", "CNY", "7.5", "8.0")
        add_quote(client, "2026-06", "C", "EUR", "CNY", "9.0", "10.0")
        add_quote(client, "2026-06", "D", "CHF", "JPY", "170", "180")

        r = trial(
            client,
            "2026-06",
            [("USD", "1"), ("EUR", "1"), ("CHF", "1")],
        )
        assert r.status_code == 409
        assert r.headers["X-LP-Calls"] == "2"
        assert r.headers["X-Rebuilt-Groups"] == "0"
        err = r.json()["error"]
        assert err["code"] == "trial_blocked"
        assert err["quotes_read"] == 4
        assert "minimum" not in err and "maximum" not in err
        assert sorted(x["code"] for x in err["reasons"]) == [
            "contradictory_quotes",
            "missing_conversion_chain",
        ]
        assert err["solved_groups"] == [{"id": "USD", "currencies": ["USD"]}]


def test_successful_trial_headers_report_work_and_full_payload(tmp_path):
    with make_client(tmp_path) as client:
        add_quote(client, "2026-06", "A", "USD", "CNY", "6.9", "7.1")
        add_quote(client, "2026-06", "B", "EUR", "CNY", "7.5", "8.0")

        r = trial(client, "2026-06", [("USD", "1000"), ("EUR", "1000")])
        assert r.status_code == 200
        assert r.headers["X-LP-Calls"] == "4"  # 2 groups x 2 directions
        assert r.headers["X-Rebuilt-Groups"] == "2"
        body = r.json()
        assert body["quotes_read"] == 2
        for corner in ("minimum", "maximum"):
            assert body[corner]["cny_net_exact"]
            assert body[corner]["rates"]
            assert all(c["satisfied"] for c in body[corner]["quote_checks"])


# --------------------------------------------------------------------------- #
# Snapshot semantics: one committed quote set per trial
# --------------------------------------------------------------------------- #


def test_correction_is_only_visible_to_the_next_trial(tmp_path):
    db = Database(str(tmp_path / "snap.db"))
    repo = QuoteRepository(db)
    try:
        repo.upsert_quote(
            Quote("2026-06", "A", "USD", "CNY", Decimal("6.9"), Decimal("7.1")),
            expect_new=True,
        )
        old = repo.list_quotes("2026-06")
        repo.upsert_quote(
            Quote("2026-06", "A", "USD", "CNY", Decimal("7.5"), Decimal("7.5"))
        )
        first = run_trial(
            "2026-06", old, [Balance("USD", Decimal("1000"))]
        )
        assert first.as_dict()["minimum"]["cny_net"] == "6900"
        # The same snapshot still produces the same numbers, even though the
        # stored quote has already changed.
        again = run_trial("2026-06", old, [Balance("USD", Decimal("1000"))])
        assert again.as_dict()["maximum"]["cny_net"] == "7100"

        fresh = run_trial(
            "2026-06",
            repo.list_quotes("2026-06"),
            [Balance("USD", Decimal("1000"))],
        )
        assert fresh.as_dict()["minimum"]["cny_net"] == "7500"
        assert fresh.as_dict()["maximum"]["cny_net"] == "7500"
    finally:
        db.close()
