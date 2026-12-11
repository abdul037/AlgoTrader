"""The fund trend-following study (roadmap stage 3, candidate 2; app/research/fund_trend.py).

Research only. These tests pin the rule exactly as it was fixed in OPS_LOG on 2026-12-11 before
any price was seen (basket, 10-month average, next-session trade, costs, a tenth at entry, the
36 months held back, the three-part mark), on made-up prices worked out by hand, and that the
route computes it without touching the database.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.dashboard import scorecard
from app.main import create_app
from app.research import fund_trend
from app.research.fund_trend import (
    AVERAGE_MONTHS,
    COST_BPS,
    FEE_USD,
    FUNDS,
    HELD_BACK_MONTHS,
    START_VALUE,
    closes_table,
    simulate,
    study,
)
from tests.conftest import make_settings

RATE = COST_BPS / 10_000.0
PAIR = ("SPY", "BBB")


def _frame(closes: pd.Series) -> pd.DataFrame:
    """A daily frame as the bot's Yahoo loader returns it (midnight New York, in UTC)."""

    stamps = closes.index.tz_localize("America/New_York").tz_convert("UTC")
    values = closes.to_numpy(dtype=float)
    return pd.DataFrame(
        {"timestamp": stamps, "open": values, "high": values, "low": values, "close": values, "volume": 1.0}
    )


def _stepped(month_closes: list[float], start: str = "2020-01-01", first_day: dict[int, float] | None = None) -> pd.Series:
    """Daily closes that hold one value through a month and take the month's own value on its
    last session: so a fund bought on the first session of a month pays the previous month-end's
    close and earns exactly that month's move. ``first_day`` overrides a month's FIRST session."""

    days = pd.bdate_range(start, periods=23 * len(month_closes) + 5)
    months = sorted({(day.year, day.month) for day in days})[: len(month_closes)]
    out = {}
    for place, (year, month) in enumerate(months):
        mine = [day for day in days if (day.year, day.month) == (year, month)]
        before = month_closes[place - 1] if place else month_closes[0]
        for day in mine[:-1]:
            out[day] = before
        if first_day and place in first_day:
            out[mine[0]] = first_day[place]
            for day in mine[1:-1]:
                out[day] = first_day[place]
        out[mine[-1]] = month_closes[place]
    return pd.Series(out)


def _run(spy: list[float], other: list[float], **kwargs):
    daily = {"SPY": _frame(_stepped(spy, **kwargs)), "BBB": _frame(_stepped(other))}
    table = closes_table(daily, PAIR)
    last = table.index[-1]
    now = datetime(last.year + (last.month == 12), last.month % 12 + 1, 15, tzinfo=UTC)
    return table, simulate(table, fund_trend._month_ends(table, now), PAIR)


def _buy(spend: float) -> float:
    return (spend - FEE_USD) / (1.0 + RATE)


# --------------------------------------------------------------------------- what was fixed


def test_the_basket_and_the_numbers_are_the_ones_fixed_before_the_test() -> None:
    assert FUNDS == ("SPY", "QQQ", "IWM", "EFA", "EEM", "TLT", "IEF", "GLD", "DBC", "VNQ")
    assert (fund_trend.BENCHMARK, AVERAGE_MONTHS, HELD_BACK_MONTHS) == ("SPY", 10, 36)
    assert (START_VALUE, FEE_USD, COST_BPS) == (10_000.0, 1.0, 5.0)


def test_only_complete_months_count() -> None:
    closes = _stepped([100.0] * 4)
    table = closes_table({"SPY": _frame(closes), "BBB": _frame(closes)}, PAIR)
    mid_month = datetime(2020, 4, 15, 16, 0, tzinfo=UTC)
    ends = fund_trend._month_ends(table, mid_month)
    assert [(day.year, day.month) for day in ends.index] == [(2020, 1), (2020, 2), (2020, 3)]
    # The first minutes of a month in UTC are still the old month in New York: it is not complete.
    assert len(fund_trend._month_ends(table, datetime(2020, 4, 1, 2, 0, tzinfo=UTC))) == 2


# --------------------------------------------------------------------------- the rule, by hand


def test_a_fund_is_held_while_its_month_end_close_is_above_its_ten_month_average() -> None:
    # SPY: ten flat months, then 110, 121, 108.9, 100, 100. BBB never leaves 100.
    spy = [100.0] * 10 + [110.0, 121.0, 108.9, 100.0, 100.0]
    table, run = _run(spy, [100.0] * 15)
    ends = run["ends"]
    assert len(ends) == 6 and (ends[0].year, ends[0].month) == (2020, 10)  # the tenth month-end
    # Month 10: 100 is not above an average of 100. Month 11: 110 > 101, so it is bought on the
    # first session of month 12, at 110, with half the account (two funds here).
    assert run["held"][ends[0]] == [] and run["held"][ends[1]] == ["SPY"]
    bought = _buy(START_VALUE / 2)
    units = bought / 110.0
    assert run["strategy"][0] == START_VALUE and run["strategy"][1] == pytest.approx(START_VALUE)
    assert run["strategy"][2] == pytest.approx(5000.0 + units * 121.0)
    # 121 and 108.9 are above their averages (103.1, 103.99): it stays, untouched.
    assert run["strategy"][3] == pytest.approx(5000.0 + units * 108.9)
    # 100 is below 103.99: sold whole on the first session of the next month, at 100.
    assert run["held"][ends[4]] == []
    proceeds = units * 100.0
    cash = 5000.0 + proceeds - (FEE_USD + proceeds * RATE)
    assert run["strategy"][4] == pytest.approx(5000.0 + units * 100.0)  # still held through month 14
    assert run["strategy"][5] == pytest.approx(cash)
    assert [(trade[1], trade[2]) for trade in run["trades"]] == [("SPY", "buy"), ("SPY", "sell")]
    assert run["trades"][0][3] == pytest.approx(bought, abs=0.01)
    assert run["costs"] == pytest.approx((5000.0 - bought) + FEE_USD + proceeds * RATE)
    # Both trades happened on the first session after a month-end, never on the month-end itself.
    for day, *_ in run["trades"]:
        assert table.index[table.index.get_loc(day) - 1] in set(ends)


def test_the_signal_is_traded_at_the_next_sessions_close_not_at_the_month_end() -> None:
    # SPY closes month 11 at 110 (signal) and opens month 12 with a jump to 120 that then holds.
    spy = [100.0] * 10 + [110.0, 120.0, 120.0]
    _, run = _run(spy, [100.0] * 13, first_day={11: 120.0})
    bought = _buy(START_VALUE / 2)
    # Bought at 120, after the jump: the jump is not earned.
    assert run["strategy"][2] == pytest.approx(5000.0 + bought)
    assert run["strategy"][2] < START_VALUE


def test_a_fund_coming_in_gets_a_tenth_of_the_account_or_the_cash_left() -> None:
    # SPY is bought with half, then triples; BBB comes in later, when half the account is
    # more than the cash that is left.
    spy = [100.0] * 10 + [110.0, 330.0, 330.0, 330.0]
    other = [100.0] * 12 + [120.0, 120.0]
    _, run = _run(spy, other)
    first = _buy(5000.0)
    assert run["trades"][0][1:3] == ("SPY", "buy")
    assert run["trades"][1][1:3] == ("BBB", "buy")
    assert run["trades"][1][3] == pytest.approx(_buy(5000.0), abs=0.01)  # all the cash, not half of ~20,000
    assert run["strategy"][-1] == pytest.approx(first / 110.0 * 330.0 + _buy(5000.0))


def test_both_comparisons_are_bought_on_the_first_trade_day_and_never_sold() -> None:
    spy = [100.0] * 10 + [110.0, 121.0, 90.0]
    other = [50.0] * 10 + [50.0, 55.0, 60.0]
    _, run = _run(spy, other)
    # First trade day: the first session after the tenth month-end, SPY at 100 and BBB at 50.
    assert run["benchmark"] == pytest.approx(
        [START_VALUE] + [_buy(START_VALUE) / 100.0 * price for price in (110.0, 121.0, 90.0)]
    )
    half = _buy(START_VALUE / 2)
    assert run["basket"] == pytest.approx(
        [START_VALUE] + [half / 100.0 * a + half / 50.0 * b for a, b in ((110.0, 50.0), (121.0, 55.0), (90.0, 60.0))]
    )


# --------------------------------------------------------------------------- figures and mark


def _made_up_run(strategy: list[float], benchmark: list[float]) -> dict:
    ends = list(pd.date_range("2021-01-31", periods=len(strategy), freq="ME"))
    return {
        "ends": ends, "strategy": strategy, "benchmark": benchmark, "basket": benchmark,
        "trades": [(ends[1] + pd.Timedelta(days=1), "SPY", "buy", 1.0)], "costs": 0.0,
        "held": {end: ["SPY"] for end in ends},
    }


def test_the_figures_of_a_period() -> None:
    values = [100.0, 110.0, 99.0, 108.9]
    figures = fund_trend._figures(values)
    returns = [0.1, -0.1, 0.1]
    mean = sum(returns) / 3
    spread = math.sqrt(sum((value - mean) ** 2 for value in returns) / 2)
    assert figures["months"] == 3 and figures["return_pct"] == 8.9
    assert figures["yearly_pct"] == round(100 * (1.089**4 - 1), 2)
    assert figures["per_risk"] == round(mean / spread, 4)
    assert figures["worst_fall_pct"] == -10.0  # 110 to 99
    # The worst fall counts the value the period starts from as a peak.
    assert fund_trend._figures([100.0, 90.0, 95.0])["worst_fall_pct"] == -10.0


def test_the_mark_needs_all_three_parts() -> None:
    steady = [100.0, 101.0, 102.5, 103.0, 104.5]
    wild = [100.0, 120.0, 90.0, 115.0, 110.0]
    passed = fund_trend._period(_made_up_run(steady, wild), 0, 4)
    assert passed["mark"] == {
        "return_positive": True, "per_risk_above_benchmark": True, "worst_fall_smaller": True, "passed": True,
    }
    assert (passed["from"], passed["to"], passed["trades"]) == ("2021-02", "2021-05", 1)
    assert passed["years"] == [[2021, 4.5, 10.0]]
    gap = passed["monthly_gap_to_benchmark_pct"]
    assert gap["low"] < gap["mean"] < gap["high"]

    failed = fund_trend._period(_made_up_run(wild, steady), 0, 4)["mark"]
    assert failed == {
        "return_positive": True, "per_risk_above_benchmark": False, "worst_fall_smaller": False, "passed": False,
    }
    losing = fund_trend._period(_made_up_run([100.0, 99.5, 99.0, 98.5, 98.0], wild), 0, 4)["mark"]
    assert losing["return_positive"] is False and losing["passed"] is False


# --------------------------------------------------------------------------- the whole study


def _ten_funds(seed: int = 3, years: int = 9, end: str = "2026-12-10") -> dict[str, pd.DataFrame]:
    rng = np.random.RandomState(seed)
    days = pd.bdate_range(end=end, periods=252 * years)
    daily = {}
    for place, fund in enumerate(FUNDS):
        drift = 0.0002 + 0.00005 * place
        closes = 100.0 * np.exp(np.cumsum(rng.normal(drift, 0.011, len(days))))
        daily[fund] = _frame(pd.Series(closes, index=days))
    return daily


NOW = datetime(2026, 12, 11, 7, 0, tzinfo=UTC)


def test_the_held_back_period_is_hidden_unless_asked_for() -> None:
    daily = _ten_funds()
    shown = study(daily, now=NOW)
    assert shown["research_only"] is True and shown["funds"] == list(FUNDS)
    assert shown["held_back"] == {"hidden": True, "from": "2023-12", "to": "2026-11"}
    assert shown["test"]["to"] == "2023-11"
    assert not {"passed", "costs_usd", "held_after_last_month"} & set(shown)
    assert shown["data"]["SPY"]["last"] == "2026-12-10" and shown["data"]["SPY"]["rows"] == 252 * 9

    full = study(daily, now=NOW, include_held_back=True)
    json.dumps(full, allow_nan=False)  # goes out as JSON: plain numbers and booleans only
    assert full["test"] == shown["test"]  # asking for the rest changes nothing of the test period
    held_back = full["held_back"]
    assert (held_back["from"], held_back["to"]) == ("2023-12", "2026-11")
    assert held_back["strategy"]["months"] == held_back["benchmark"]["months"] == HELD_BACK_MONTHS
    assert full["passed"] is (full["test"]["mark"]["passed"] and held_back["mark"]["passed"])
    assert set(full["held_after_last_month"]) <= set(FUNDS) and full["costs_usd"] > 0
    # The two periods join: the held-back one starts from the value the test one ends on.
    whole = study(daily, now=NOW, include_held_back=True)
    assert whole["test"]["strategy"]["end_value"] > 0
    assert full["test"]["strategy"]["months"] + HELD_BACK_MONTHS == len(
        simulate(closes_table(daily), fund_trend._month_ends(closes_table(daily), NOW), FUNDS)["ends"]
    ) - 1


def test_it_refuses_a_history_that_is_missing_stale_gapped_or_too_short() -> None:
    daily = _ten_funds()
    with pytest.raises(ValueError, match="no history for GLD"):
        study({fund: frame for fund, frame in daily.items() if fund != "GLD"}, now=NOW)
    with pytest.raises(ValueError, match="days ago"):
        study(daily, now=datetime(2027, 1, 5, tzinfo=UTC))
    gapped = dict(daily)
    gapped["EEM"] = pd.concat([daily["EEM"].iloc[:1000], daily["EEM"].iloc[1010:]])
    with pytest.raises(ValueError, match="gaps longer than 3 sessions: EEM"):
        study(gapped, now=NOW)
    with pytest.raises(ValueError, match="too short"):
        study(_ten_funds(years=4), now=NOW)
    # A session or two missing in one fund is filled with its last close, not refused.
    patched = dict(daily)
    patched["EEM"] = pd.concat([daily["EEM"].iloc[:1000], daily["EEM"].iloc[1002:]])
    assert study(patched, now=NOW)["test"]["strategy"]["months"] > 36


# --------------------------------------------------------------------------- the route


def test_the_route_needs_the_key_computes_in_memory_and_touches_no_database(tmp_path, monkeypatch) -> None:
    daily = _ten_funds(end=str(pd.Timestamp.now(tz="America/New_York").date()))
    calls = []

    def loader(symbol, **kwargs):
        calls.append((symbol, kwargs))
        return daily[symbol]

    monkeypatch.setattr(scorecard, "_fund_loader", lambda: loader)
    monkeypatch.setattr(scorecard, "_fund_prices", {"at": 0.0, "daily": None})
    off = TestClient(create_app(settings=make_settings(tmp_path / "off"), enable_background_jobs=False))
    assert off.get("/scorecard/fund-trend").status_code == 404  # no token configured: off

    app = create_app(settings=make_settings(tmp_path, scorecard_token="k"), enable_background_jobs=False)
    client = TestClient(app)
    assert client.get("/scorecard/fund-trend").status_code == 403
    assert client.get("/scorecard/fund-trend", params={"key": "wrong"}).status_code == 403
    assert client.post("/scorecard/fund-trend", params={"key": "k"}).status_code == 405
    assert calls == []

    def state_rows():
        with app.state.db.connect() as connection:
            return connection.execute("SELECT state_key, state_value FROM runtime_state ORDER BY state_key").fetchall()

    before = [tuple(row) for row in state_rows()]
    first = client.get("/scorecard/fund-trend", params={"key": "k"})
    assert first.status_code == 200 and first.json()["d"]["held_back"]["hidden"] is True
    assert [symbol for symbol, _ in calls] == list(FUNDS)
    assert all(kwargs == {"period": "max", "interval": "1d", "auto_adjust": True} for _, kwargs in calls)
    full = client.get("/scorecard/fund-trend", params={"key": "k", "held_back": 1}).json()["d"]
    assert "strategy" in full["held_back"] and full["test"] == first.json()["d"]["test"]
    assert len(calls) == len(FUNDS)  # the prices are kept in memory: not fetched again
    client.get("/scorecard/fund-trend", params={"key": "k", "refresh": 1})
    assert len(calls) == 2 * len(FUNDS)
    assert [tuple(row) for row in state_rows()] == before  # nothing stored

    def failing(symbol, **kwargs):
        raise RuntimeError("Too Many Requests")

    monkeypatch.setattr(scorecard, "_fund_loader", lambda: failing)
    refused = client.get("/scorecard/fund-trend", params={"key": "k", "refresh": 1})
    assert refused.status_code == 502 and refused.json() == {"error": "RuntimeError: Too Many Requests"}
    # The last good prices are still there for a request that does not ask to fetch again.
    assert client.get("/scorecard/fund-trend", params={"key": "k"}).status_code == 200
