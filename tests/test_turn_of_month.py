"""The turn-of-the-month study on SPY (roadmap stage 3, candidate 4; app/research/turn_of_month.py).

Research only. The rule is pinned as fixed in OPS_LOG on 2026-12-11 before any outcome was seen
(bought at the close of the second-to-last session of a month, sold at the close of the third
session of the next), on made-up prices worked out by hand.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.dashboard import scorecard
from app.main import create_app
from app.research import fund_trend, turn_of_month
from app.research.fund_trend import COST_BPS, FEE_USD, START_VALUE
from app.research.turn_of_month import simulate, study
from tests.conftest import make_settings
from tests.test_fund_trend import _frame

RATE = COST_BPS / 10_000.0
NOW = datetime(2026, 12, 11, 7, 0, tzinfo=UTC)


def _table(closes: pd.Series) -> pd.DataFrame:
    return fund_trend.closes_table({"SPY": _frame(closes)}, ("SPY",))


def _sessions(start: str, end: str) -> pd.DatetimeIndex:
    return pd.bdate_range(start, end)


def test_the_rule_is_the_one_fixed_before_the_test() -> None:
    assert (turn_of_month.SYMBOL, turn_of_month.BUY_SESSIONS_BEFORE_END, turn_of_month.SELL_SESSION) == ("SPY", 2, 3)
    assert turn_of_month.HELD_BACK_FROM == (2023, 12) and (START_VALUE, FEE_USD, COST_BPS) == (10_000.0, 1.0, 5.0)


def test_it_earns_the_last_session_of_a_month_and_the_first_three_of_the_next_and_nothing_else() -> None:
    # Four months of sessions. Every session moves SPY by its own amount: +1% on the four
    # sessions the rule should earn at each turn, and -3% or +2% on its neighbours, which it
    # must not earn (the second-to-last session's own move, and the fourth session's).
    days = _sessions("2020-01-01", "2020-04-30")
    months = {key: list(group) for key, group in pd.Series(days, index=days).groupby([days.year, days.month])}
    move = dict.fromkeys(days, 0.0)
    for sessions in months.values():
        move[sessions[-1]] = 0.01  # the last session of the month: earned
        move[sessions[-2]] = -0.03  # the day it is bought at the close: not earned
        for day in sessions[:3]:
            move[day] = 0.01  # the first three sessions: earned (when held from last month)
        move[sessions[3]] = 0.02  # the fourth session: not earned
    closes = pd.Series(100.0 * np.cumprod([1.0 + move[day] for day in days]), index=days)
    run = simulate(_table(closes), datetime(2020, 5, 15, tzinfo=UTC))

    jan, feb, mar, apr = (months[(2020, month)] for month in (1, 2, 3, 4))
    assert run["ends"] == [jan[-1], feb[-1], mar[-1], apr[-1]]
    # January, the first month in the data, is never bought in. February: in at the close of
    # its second-to-last session, so only its last session (+1%) is earned by the month-end.
    bought = (START_VALUE - FEE_USD) / (1.0 + RATE)
    assert run["strategy"][0] == START_VALUE
    assert run["strategy"][1] == pytest.approx(bought * 1.01)
    # March: out at the third session's close (three more +1%), then in again for its last one.
    proceeds = bought * 1.01**4
    cash = proceeds - FEE_USD - proceeds * RATE
    again = (cash - FEE_USD) / (1.0 + RATE)
    assert run["strategy"][2] == pytest.approx(again * 1.01)
    cash = again * 1.01**4 * (1.0 - RATE) - FEE_USD
    assert run["strategy"][3] == pytest.approx((cash - FEE_USD) / (1.0 + RATE) * 1.01)
    assert [(day, side) for day, _, side, _ in run["trades"]] == [
        (feb[-2], "buy"), (mar[2], "sell"), (mar[-2], "buy"), (apr[2], "sell"), (apr[-2], "buy"),
    ]
    assert run["costs"] == pytest.approx(
        (START_VALUE - bought) + (FEE_USD + proceeds * RATE) + (proceeds - FEE_USD - proceeds * RATE - again)
        + (FEE_USD + again * 1.01**4 * RATE) + (cash - (cash - FEE_USD) / (1.0 + RATE))
    )
    # SPY held: bought at the first month-end, at the same costs, never sold.
    assert run["benchmark"] == pytest.approx(
        [START_VALUE] + [bought / closes[jan[-1]] * closes[end] for end in (feb[-1], mar[-1], apr[-1])]
    )
    # Nine sessions earned: February's last; March's first three and last; April's the same.
    assert run["share_of_sessions_held"] == pytest.approx(9 / (len(feb) + len(mar) + len(apr)))


def test_a_month_in_progress_and_a_broken_month_are_not_used() -> None:
    days = _sessions("2020-01-01", "2020-04-30")
    closes = pd.Series(np.linspace(100.0, 110.0, len(days)), index=days)
    mid_april = simulate(_table(closes), datetime(2020, 4, 20, tzinfo=UTC))
    assert [(end.year, end.month) for end in mid_april["ends"]] == [(2020, 1), (2020, 2), (2020, 3)]
    broken = closes.drop([day for day in days if day.month == 3][5:])
    with pytest.raises(ValueError, match="2020-03 has 5 sessions"):
        simulate(_table(broken), datetime(2020, 5, 15, tzinfo=UTC))
    with pytest.raises(ValueError, match="fewer than three complete months"):
        simulate(_table(closes), datetime(2020, 3, 2, tzinfo=UTC))


def _spy(seed: int = 4, years: int = 9, end: str = "2026-12-10") -> pd.DataFrame:
    rng = np.random.RandomState(seed)
    days = pd.bdate_range(end=end, periods=252 * years)
    return _frame(pd.Series(100.0 * np.exp(np.cumsum(rng.normal(0.0003, 0.011, len(days)))), index=days))


def test_the_held_back_period_is_hidden_unless_asked_for() -> None:
    daily = _spy()
    shown = study(daily, now=NOW)
    assert set(shown) == {
        "computed_at", "research_only", "symbol", "rule", "data", "first_month_end", "share_of_sessions_held",
        "test", "held_back",
    }
    assert shown["held_back"] == {"hidden": True, "from": "2023-12", "to": "2026-11"}
    assert shown["test"]["to"] == "2023-11" and set(shown["test"]) == {
        "from", "to", "strategy", "benchmark", "monthly_gap_to_benchmark_pct", "years", "trades", "mark",
    }
    assert 0.17 < shown["share_of_sessions_held"] < 0.21  # four sessions in about twenty-one
    later = daily.copy()
    after = later["timestamp"] > pd.Timestamp("2023-12-01", tz="UTC")
    later.loc[after, "close"] = later.loc[after, "close"] * 1.7
    assert study(later, now=NOW) == shown  # later prices cannot change the default answer

    full = study(daily, now=NOW, include_held_back=True)
    json.dumps(full, allow_nan=False)
    assert full["test"] == shown["test"]
    assert full["held_back"]["strategy"]["months"] == 36 and full["held_back"]["from"] == "2023-12"
    assert full["passed"] is (full["test"]["mark"]["passed"] and full["held_back"]["mark"]["passed"])
    assert set(full["test"]["mark"]) == {"return_positive", "per_risk_above_benchmark", "worst_fall_smaller", "passed"}
    # Two trades a month but the first: in near the end, out at the next month's third session.
    months = full["test"]["strategy"]["months"] + 36
    assert full["test"]["trades"] + full["held_back"]["trades"] == 2 * months - 1 and full["costs_usd"] > 0


@pytest.mark.parametrize(("test_passed", "held_back_passed"), [(True, True), (True, False), (False, True), (False, False)])
def test_it_passes_only_when_both_periods_do(monkeypatch, test_passed, held_back_passed) -> None:
    marks = iter([test_passed, held_back_passed])  # the test period is worked out first

    def period(run, first, last):
        return {"from": "a", "to": "b", "mark": {"passed": next(marks)}}

    monkeypatch.setattr(turn_of_month, "_period", period)
    assert study(_spy(), now=NOW, include_held_back=True)["passed"] is (test_passed and held_back_passed)


def test_it_refuses_a_history_that_is_stale_or_stops_short_of_the_last_month_end() -> None:
    with pytest.raises(ValueError, match="days ago"):
        study(_spy(), now=datetime(2027, 1, 5, tzinfo=UTC))
    with pytest.raises(ValueError, match="SPY has no close on 2026-11-30"):
        study(_spy(end="2026-11-25"), now=datetime(2026, 12, 3, 15, 0, tzinfo=UTC))
    with pytest.raises(ValueError, match="too short"):
        study(_spy(years=4), now=NOW)


def test_the_route_needs_the_key_and_touches_no_database(tmp_path, monkeypatch) -> None:
    daily = _spy(end=str(pd.Timestamp.now(tz="America/New_York").date()))
    calls = []

    def loader(symbol, **kwargs):
        calls.append((symbol, kwargs))
        return daily

    monkeypatch.setattr(scorecard, "_fund_loader", lambda: loader)
    monkeypatch.setattr(scorecard, "_spy_prices", {"at": 0.0, "daily": None})
    off = TestClient(create_app(settings=make_settings(tmp_path / "off"), enable_background_jobs=False))
    assert off.get("/scorecard/turn-of-month").status_code == 404
    app = create_app(settings=make_settings(tmp_path, scorecard_token="k"), enable_background_jobs=False)
    client = TestClient(app)
    assert client.get("/scorecard/turn-of-month", params={"key": "wrong"}).status_code == 403
    assert client.post("/scorecard/turn-of-month", params={"key": "k"}).status_code == 405
    assert calls == []
    opened = []
    connect = app.state.db.connect
    monkeypatch.setattr(app.state.db, "connect", lambda *args, **kwargs: opened.append(1) or connect(*args, **kwargs))
    first = client.get("/scorecard/turn-of-month", params={"key": "k"}).json()["d"]
    assert first["held_back"]["hidden"] is True
    assert calls == [("SPY", {"period": "max", "interval": "1d", "auto_adjust": True})]
    full = client.get("/scorecard/turn-of-month", params={"key": "k", "held_back": "1"}).json()["d"]
    assert "strategy" in full["held_back"] and len(calls) == 1  # prices kept in memory
    client.get("/scorecard/turn-of-month", params={"key": "k", "refresh": "1"})
    assert len(calls) == 2 and opened == []

    def failing(symbol, **kwargs):
        raise RuntimeError("Too Many Requests")

    monkeypatch.setattr(scorecard, "_fund_loader", lambda: failing)
    refused = client.get("/scorecard/turn-of-month", params={"key": "k", "refresh": "1"})
    assert refused.status_code == 502 and refused.json() == {"error": "RuntimeError: Too Many Requests"}
