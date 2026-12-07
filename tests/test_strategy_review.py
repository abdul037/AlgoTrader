"""The strategy review: each key's pooled expectancy with its error range and its day-by-day
readings (roadmap stage 2, 2026-12-07; app/performance/strategy_review.py). Display only: these
tests also pin that the verdicts and their payload are exactly what they were."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.backtesting.batch import _pnl_sumsq
from app.main import create_app
from app.performance import strategy_review as review
from app.performance.strategy_evidence import (
    BACKTEST_RISK_USD,
    VERDICTS_KEY,
    compute_verdicts,
    refresh_verdicts,
)
from app.storage.repositories import RuntimeStateRepository
from tests.conftest import make_settings
from tests.test_phase_gates import _backtest, _db

MONDAY = datetime(2026, 12, 7, 17, 0, tzinfo=UTC)  # 12:00 New York
RISK = BACKTEST_RISK_USD


def _exact_row(results: list[float]) -> dict:
    """A row as the batch backtest writes it from 2026-12-07."""

    wins = [value for value in results if value > 0]
    losses = [value for value in results if value < 0]
    return {
        "number_of_trades": len(results),
        "expectancy_usd": sum(results) / len(results),
        "win_rate": 100.0 * len(wins) / len(results),
        "average_win": sum(wins) / len(wins) if wins else 0.0,
        "average_loss": sum(losses) / len(losses) if losses else 0.0,
        "pnl_sumsq_usd": _pnl_sumsq([{"pnl_usd": value} for value in results]),
    }


def _older_row(results: list[float]) -> dict:
    row = _exact_row(results)
    row.pop("pnl_sumsq_usd")
    return row


def _stats(rows, min_trades=40):
    return review.pool_stats(rows, min_trades=min_trades, risk_usd=RISK)


def test_the_sum_of_squares_a_row_carries() -> None:
    assert _pnl_sumsq([{"pnl_usd": 100.0}, {"pnl_usd": -50.0}, {"pnl_usd": 0.0}]) == 12_500.0
    assert _pnl_sumsq([]) == 0.0
    # A trade without a readable result adds nothing and never raises.
    odd = [{"pnl_usd": None}, {}, {"pnl_usd": "x"}, {"pnl_usd": float("nan")}, None, {"pnl_usd": 3}]
    assert _pnl_sumsq(odd) == 9.0


def test_the_pooled_error_is_the_sample_s_own() -> None:
    first = [150.0, -100.0, -100.0, 200.0, -100.0]
    second = [-100.0, 180.0, -100.0, -100.0, 160.0, -100.0, 90.0]
    pooled = first + second
    stats = _stats([("s:1d", _exact_row(first)), ("s:1d", _exact_row(second))], min_trades=5)
    entry = stats["s:1d"]
    count = len(pooled)
    mean = sum(pooled) / count
    variance = sum((value - mean) ** 2 for value in pooled) / (count - 1)
    error = math.sqrt(variance / count)
    assert entry["n"] == count and entry["exact"] == 1.0
    assert entry["r"] == round(mean / RISK, 4)
    assert entry["se"] == round(error / RISK, 4)
    assert entry["lo"] == round((mean - 1.96 * error) / RISK, 4)
    assert entry["hi"] == round((mean + 1.96 * error) / RISK, 4)
    assert entry["lo"] < entry["r"] < entry["hi"] and entry["label"] == "unclear"


def test_an_older_row_is_estimated_and_reads_narrower() -> None:
    results = [150.0, -100.0, -80.0, 250.0, -120.0, 90.0, -100.0, 40.0]
    exact = _stats([("s:1d", _exact_row(results))], min_trades=5)["s:1d"]
    older = _stats([("s:1d", _older_row(results))], min_trades=5)["s:1d"]
    assert (older["n"], older["r"]) == (exact["n"], exact["r"])
    assert older["exact"] == 0.0 and exact["exact"] == 1.0
    assert 0 < older["se"] < exact["se"]  # the spread among winners and among losers is left out
    mixed = _stats([("s:1d", _exact_row(results)), ("s:1d", _older_row(results))], min_trades=5)
    assert mixed["s:1d"]["exact"] == 0.5


@pytest.mark.parametrize(
    "results, min_trades, label",
    [
        ([-100.0] * 30 + [-90.0] * 30, 40, "negative"),  # every trade loses: the range is below 0
        ([100.0] * 30 + [120.0] * 30, 40, "positive"),
        ([150.0, -100.0] * 30, 40, "unclear"),  # +0.25R a trade, but the range crosses zero
        ([150.0, -100.0] * 10, 40, "few"),  # under the gate's minimum trade count
    ],
)
def test_the_label_reads_the_whole_range(results, min_trades, label) -> None:
    entry = _stats([("s:1d", _exact_row(results))], min_trades=min_trades)["s:1d"]
    assert entry["label"] == label
    if label == "unclear":
        assert entry["lo"] < 0 < entry["hi"] and entry["r"] == 0.25


def test_rows_that_cannot_be_read_never_raise() -> None:
    rows = [
        ("s:1d", {}),
        ("s:1d", {"number_of_trades": "x", "expectancy_usd": None}),
        ("s:1d", None),
        ("one:1d", {"number_of_trades": 1, "expectancy_usd": 50.0, "pnl_sumsq_usd": 2500.0}),
        ("nan:1d", {"number_of_trades": 5, "expectancy_usd": float("nan"), "pnl_sumsq_usd": -1}),
    ]
    stats = _stats(rows)
    assert stats["s:1d"] == {
        "n": 0, "r": None, "se": None, "lo": None, "hi": None, "exact": None, "label": "few"
    }
    assert stats["one:1d"]["r"] == 0.5 and stats["one:1d"]["se"] is None  # one trade: no error
    assert stats["nan:1d"]["r"] == 0.0 and stats["nan:1d"]["exact"] == 0.0
    json.dumps(stats, allow_nan=False)


def test_a_day_s_reading_replaces_that_day_s_and_a_closed_day_adds_none() -> None:
    def stats(value):
        return {"s:1d": {"r": value, "n": 100}, "empty:1d": {"r": None, "n": 0}}

    days = review.with_today({}, stats(0.01), MONDAY)
    assert days == {"s:1d": [["2026-12-07", 0.01, 100]]}
    days = review.with_today(days, stats(0.02), MONDAY.replace(hour=20))  # later that day
    assert days == {"s:1d": [["2026-12-07", 0.02, 100]]}
    days = review.with_today(days, stats(-0.03), MONDAY.replace(day=8))
    assert [entry[:2] for entry in days["s:1d"]] == [["2026-12-07", 0.02], ["2026-12-08", -0.03]]
    # 02:00 UTC on the 9th is still the 8th in New York.
    days = review.with_today(days, stats(-0.04), datetime(2026, 12, 9, 2, 0, tzinfo=UTC))
    assert [entry[:2] for entry in days["s:1d"]] == [["2026-12-07", 0.02], ["2026-12-08", -0.04]]
    # A Saturday and Christmas Day: no bar, no new fold grid, no reading.
    for closed in (datetime(2026, 12, 12, 17, 0, tzinfo=UTC), datetime(2026, 12, 25, 17, 0, tzinfo=UTC)):
        assert review.with_today(days, stats(0.5), closed) == days


def test_the_history_keeps_thirty_days_and_drops_a_key_no_longer_read() -> None:
    days: dict = {"gone:1d": [["2026-09-30", 0.1, 50]], "bad": "x", "worse:1d": [["2026-09-30"], 5]}
    sessions = 0
    for offset in range(70):  # 1 October to 9 December 2026, weekends and Thanksgiving included
        day = datetime(2026, 10, 1, 17, 0, tzinfo=UTC) + timedelta(days=offset)
        before = [entry[0] for entry in days.get("s:1d", [])]
        days = review.with_today(days, {"s:1d": {"r": round(0.001 * offset, 4), "n": 100}}, day)
        sessions += [entry[0] for entry in days["s:1d"]] != before
    assert sessions == 49  # 50 weekdays less Thanksgiving
    assert len(days["s:1d"]) == review.HISTORY_DAYS == 30
    dates = [entry[0] for entry in days["s:1d"]]
    assert dates == sorted(dates) and dates[-1] == "2026-12-09" and "2026-11-26" not in dates
    assert "gone:1d" not in days and "bad" not in days and "worse:1d" not in days


def test_the_refresh_stores_the_review_and_leaves_the_verdicts_as_they_were(
    tmp_path, monkeypatch
) -> None:
    import app.performance.strategy_evidence as evidence

    monkeypatch.setattr(evidence, "utc_now", lambda: MONDAY)
    db = _db(tmp_path)
    for symbol in ("AAPL", "MSFT", "NVDA"):
        _backtest(db, symbol=symbol, strategy="vwap_reclaim", tf="15m", trades=20,
                  expectancy=10.0, holdout_trades=5, holdout_expectancy=4.0)
    _backtest(db, symbol="AAPL", strategy="momentum_breakout", tf="1d", trades=60,
              expectancy=-3.0, holdout_trades=12, holdout_expectancy=1.0)
    settings = SimpleNamespace()
    before = compute_verdicts(db, settings, now=MONDAY)
    rows: list = []
    assert compute_verdicts(db, settings, now=MONDAY, rows_out=rows) == before
    assert sorted(key for key, _ in rows) == ["momentum_breakout:1d"] + ["vwap_reclaim:15m"] * 3

    state = RuntimeStateRepository(db)
    assert refresh_verdicts(db, settings, state) == before
    payload = json.loads(state.get(VERDICTS_KEY))
    assert set(payload) == {"computed_at", "verdicts", "passing_since"}  # nothing added to it
    assert payload["verdicts"] == before
    assert all("se" not in verdict and "label" not in verdict for verdict in before.values())

    stored = json.loads(state.get(review.REVIEW_KEY))
    assert stored["computed_at"] == MONDAY.isoformat() and stored["min_trades"] == 40
    assert stored["keys"]["vwap_reclaim:15m"]["n"] == 60
    assert stored["keys"]["vwap_reclaim:15m"]["r"] == before["vwap_reclaim:15m"]["oos_expectancy_r"]
    assert stored["keys"]["momentum_breakout:1d"]["r"] == -0.03
    assert stored["keys"]["momentum_breakout:1d"]["exact"] == 0.0  # rows from before the field
    assert stored["days"]["vwap_reclaim:15m"] == [["2026-12-07", 0.1, 60]]

    read = review.read_review(state)
    assert read["day_stats"]["vwap_reclaim:15m"] == {
        "days": 1, "min": 0.1, "max": 0.1, "mean": 0.1, "above_zero": 1
    }
    assert read["day_stats"]["momentum_breakout:1d"]["above_zero"] == 0


def test_a_review_that_cannot_be_stored_never_fails_the_verdict_refresh(tmp_path) -> None:
    db = _db(tmp_path)
    _backtest(db, symbol="AAPL", strategy="vwap_reclaim", tf="15m", trades=60,
              expectancy=10.0, holdout_trades=12, holdout_expectancy=4.0)
    real = RuntimeStateRepository(db)

    class _State:
        def get(self, key):
            if key == review.REVIEW_KEY:
                raise RuntimeError("database unavailable")
            return real.get(key)

        def set(self, key, value):
            if key == review.REVIEW_KEY:
                raise RuntimeError("database unavailable")
            real.set(key, value)

    verdicts = refresh_verdicts(db, SimpleNamespace(), _State())
    assert verdicts["vwap_reclaim:15m"]["passed"]
    assert json.loads(real.get(VERDICTS_KEY))["verdicts"] == verdicts
    assert real.get(review.REVIEW_KEY) is None
    assert review.refresh_review([("s:1d", {})], SimpleNamespace(), _State(), MONDAY) is False
    assert review.read_review(SimpleNamespace(get=lambda key: "not json")) == {}
    assert review.read_review(SimpleNamespace(get=lambda key: None)) == {}


def test_the_review_route_needs_the_scorecard_key_and_only_reads(tmp_path) -> None:
    off = TestClient(create_app(settings=make_settings(tmp_path / "off"), enable_background_jobs=False))
    assert off.get("/scorecard/review").status_code == 404  # no token configured: off

    app = create_app(settings=make_settings(tmp_path, scorecard_token="k"), enable_background_jobs=False)
    client = TestClient(app)
    assert client.get("/scorecard/review").status_code == 403
    assert client.get("/scorecard/review", params={"key": "wrong"}).status_code == 403
    empty = client.get("/scorecard/review", params={"key": "k"})
    assert empty.status_code == 200 and empty.json() == {"d": {}}

    state = RuntimeStateRepository(app.state.db)
    rows = [("s:1d", _exact_row([150.0, -100.0] * 30))]
    assert review.refresh_review(rows, SimpleNamespace(), state, MONDAY) is True
    stored = state.get(review.REVIEW_KEY)
    body = client.get("/scorecard/review", params={"key": "k"}).json()["d"]
    assert body["keys"]["s:1d"]["label"] == "unclear" and body["keys"]["s:1d"]["n"] == 60
    assert body["day_stats"]["s:1d"]["days"] == 1
    assert state.get(review.REVIEW_KEY) == stored  # the route wrote nothing
    assert client.post("/scorecard/review", params={"key": "k"}).status_code == 405
