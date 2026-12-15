"""Volatility-managed SPY (roadmap stage 3, candidate 6; app/research/vol_managed.py).

Research only. The rule is pinned as written into OPS_LOG on 2026-12-15 before any run, and
checked on made-up prices: by hand for the trade's cost and the financing, and against a plain
re-computation written separately here for whole runs.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from app.backtesting.cost_model import CostModel
from app.research import fund_trend, vol_managed
from app.research.fund_trend import COST_BPS, FEE_USD, START_VALUE
from app.research.vol_managed import share_for, simulate, study
from tests.test_fund_trend import _frame

RATE = COST_BPS / 10_000.0
NOW = datetime(2026, 12, 15, 7, 0, tzinfo=UTC)


def _table(closes: pd.Series) -> pd.DataFrame:
    return fund_trend.closes_table({"SPY": _frame(closes)}, ("SPY",))


def _walk(start: str, end: str, seed: int = 7, scale: float = 0.012) -> pd.Series:
    days = pd.bdate_range(start, end)
    rng = np.random.default_rng(seed)
    # Calm and stormy stretches, so the share held moves across the cap.
    scales = np.where((np.arange(len(days)) // 60) % 3 == 0, scale * 2.5, scale * 0.5)
    steps = rng.normal(0.0003, 1.0, len(days)) * scales
    return pd.Series(100.0 * np.exp(np.cumsum(steps)), index=days)


def _reference(closes: pd.Series, now: datetime, cap: float) -> dict[str, float]:
    """The rule written out plainly: the month-end values of the account, from the first
    month-end with 21 returns. The trade's cost is found by repeating the sum until it settles
    (not the module's closed form)."""

    days = list(closes.index)
    first_of_month = pd.Timestamp(now.year, now.month, 1)
    complete = [day for day in days if day < first_of_month]
    month_end = {}
    for day in complete:
        month_end[(day.year, day.month)] = day
    ends = sorted(month_end.values())
    ends = [end for end in ends if days.index(end) >= 21]
    shares = {}
    for end in ends:
        place = days.index(end)
        window = [closes.iloc[i] / closes.iloc[i - 1] - 1.0 for i in range(place - 20, place + 1)]
        mean = sum(window) / 21
        volatility = math.sqrt(sum((r - mean) ** 2 for r in window) / 20) * math.sqrt(252)
        shares[end] = cap if volatility == 0 else min(cap, 0.15 / volatility)
    trade_on = {days[days.index(end) + 1]: shares[end] for end in ends[:-1]}
    cash, units, out = START_VALUE, 0.0, {ends[0]: START_VALUE}
    last = ends[0]
    for day in days[days.index(ends[0]) + 1 : days.index(ends[-1]) + 1]:
        price = closes[day]
        if cash < 0:
            cash -= -cash * 0.00015 * (day - last).days
        if day in trade_on and abs(trade_on[day] * (cash + units * price) - units * price) >= 0.01:
            share = trade_on[day]
            value = cash + units * price
            cost = 0.0
            for _ in range(60):
                cost = 1.0 + 0.0005 * abs(share * (value - cost) - units * price)
            units = share * (value - cost) / price
            cash = value - cost - units * price
        if day in ends:
            out[day] = cash + units * price
        last = day
    return out


def test_the_rule_is_the_one_written_down_before_the_run() -> None:
    assert vol_managed.SYMBOL == "SPY"
    assert (vol_managed.TARGET_VOLATILITY, vol_managed.WINDOW, vol_managed.SESSIONS_A_YEAR) == (0.15, 21, 252)
    assert vol_managed.CAPS == {"A": 1.0, "B": 2.0}
    assert vol_managed.FINANCING_DAILY == CostModel().overnight_fee_daily_pct == 0.00015
    assert vol_managed.HELD_BACK_FROM == (2023, 12)
    assert (START_VALUE, FEE_USD, COST_BPS) == (10_000.0, 1.0, 5.0)


def test_the_volatility_is_21_returns_sample_deviation_a_year() -> None:
    returns = pd.Series([0.01, -0.01] * 10 + [0.01])
    spread = float(np.std(returns.to_numpy(), ddof=1))
    volatility, share = share_for(returns, 1.0)
    assert volatility == pytest.approx(spread * math.sqrt(252), rel=1e-12)
    assert share == pytest.approx(min(1.0, 0.15 / volatility), rel=1e-12)
    # 1% a day either way is about 16% a year: just over the target, so a little under 1.
    assert 0.9 < share < 1.0
    calm = returns / 4.0
    assert share_for(calm, 1.0)[1] == 1.0 and share_for(calm, 2.0)[1] == 2.0  # both capped
    assert share_for(calm, 10.0)[1] == pytest.approx(4 * share, rel=1e-12)  # a quarter the swing, 4x


def test_no_movement_holds_the_cap_and_a_short_window_is_refused() -> None:
    assert share_for(pd.Series([0.0] * 21), 2.0) == (0.0, 2.0)
    with pytest.raises(ValueError):
        share_for(pd.Series([0.01] * 20), 1.0)
    with pytest.raises(ValueError):
        share_for(pd.Series([0.01] * 20 + [float("nan")]), 1.0)


def test_the_first_trade_costs_exactly_what_it_should() -> None:
    days = pd.bdate_range("2020-01-01", "2020-04-30")
    closes = pd.Series(100.0, index=days)  # no movement: the cap is held
    run = simulate(_table(closes), datetime(2020, 5, 10, tzinfo=UTC), 1.0)
    first_end = run["ends"][0]
    assert first_end == pd.Timestamp("2020-01-31")  # 2020-01-31 is the 23rd session: 22 returns
    day, side, size, cost = run["trades"][0]
    assert day == pd.Timestamp("2020-02-03") and side == "buy"
    assert cost == pytest.approx((FEE_USD + RATE * START_VALUE) / (1.0 + RATE), rel=1e-12)
    assert size == pytest.approx(START_VALUE - cost, rel=1e-12)
    assert cost == pytest.approx(FEE_USD + RATE * size, rel=1e-12)  # the fee on what was bought
    # Later months: the share is still 1 and all the money is in SPY, so nothing to trade, no fee.
    assert len(run["trades"]) == 1 and run["costs"] == cost
    assert run["strategy"][-1] == pytest.approx(START_VALUE - run["costs"], rel=1e-12)
    assert not run["financing"]


def test_the_borrowed_part_pays_each_calendar_day() -> None:
    days = pd.bdate_range("2020-01-01", "2020-03-31")
    closes = pd.Series(100.0, index=days)
    run = simulate(_table(closes), datetime(2020, 4, 10, tzinfo=UTC), 2.0)
    _, side, size, cost = run["trades"][0]  # Monday 2020-02-03
    assert side == "buy"
    assert cost == pytest.approx((FEE_USD + RATE * 2.0 * START_VALUE) / (1.0 + 2.0 * RATE), rel=1e-12)
    borrowed = START_VALUE - cost  # held 2x the account after the cost: half of it borrowed
    assert size == pytest.approx(2.0 * borrowed, rel=1e-12)
    tuesday = run["financing"][pd.Timestamp("2020-02-04")]
    assert tuesday == pytest.approx(borrowed * 0.00015, rel=1e-12)
    monday = run["financing"][pd.Timestamp("2020-02-10")]  # Friday's close to Monday's: 3 days
    friday = run["financing"][pd.Timestamp("2020-02-07")]
    assert monday == pytest.approx(3.0 * friday * (1 + 0.00015), rel=1e-9)
    assert pd.Timestamp("2020-02-03") not in run["financing"]  # nothing borrowed the night before


def test_version_b_rebalances_when_the_borrowing_has_moved_its_share() -> None:
    days = pd.bdate_range("2020-01-01", "2020-04-30")
    closes = pd.Series(100.0, index=days)
    run = simulate(_table(closes), datetime(2020, 5, 10, tzinfo=UTC), 2.0)
    # The financing lowers the account's value, so 2x of it is a little less SPY each month.
    assert len(run["trades"]) == len(run["ends"]) - 1
    assert all(side == "sell" for _, side, _, _ in run["trades"][1:])


def test_a_missing_session_is_refused() -> None:
    closes = _walk("2019-01-01", "2020-12-31", seed=8)
    now = datetime(2021, 1, 10, tzinfo=UTC)
    simulate(_table(closes), now, 1.0)  # every weekday has a bar: fine (holidays included)
    gap = closes.drop(pd.Timestamp("2020-06-30"))
    with pytest.raises(ValueError, match="no bar on 1 exchange sessions: 2020-06-30"):
        simulate(_table(gap), now, 1.0)
    holiday = closes.drop(pd.Timestamp("2020-07-03"))  # Independence Day observed, a Friday
    simulate(_table(holiday), now, 1.0)
    storm = _walk("2012-01-01", "2013-12-31", seed=8).drop([pd.Timestamp("2012-10-29"), pd.Timestamp("2012-10-30")])
    simulate(_table(storm), datetime(2014, 1, 10, tzinfo=UTC), 1.0)
    assert {pd.Timestamp("2001-09-11").date(), pd.Timestamp("2025-01-09").date()} <= vol_managed.CLOSED_AT_SHORT_NOTICE


def test_version_a_never_borrows() -> None:
    closes = _walk("2018-01-01", "2020-12-31")
    run = simulate(_table(closes), datetime(2021, 1, 10, tzinfo=UTC), 1.0)
    assert not run["financing"]
    assert all(entry["share"] <= 1.0 for entry in run["decided"].values())
    assert any(entry["share"] < 0.6 for entry in run["decided"].values())  # stormy months cut


@pytest.mark.parametrize("cap", [1.0, 2.0])
def test_whole_runs_match_a_plain_re_computation(cap: float) -> None:
    closes = _walk("2017-01-01", "2021-06-30", seed=11)
    now = datetime(2021, 7, 5, tzinfo=UTC)
    run = simulate(_table(closes), now, cap)
    expected = _reference(closes, now, cap)
    assert run["ends"] == list(expected)
    for end, value in zip(run["ends"], run["strategy"], strict=True):
        assert value == pytest.approx(expected[end], rel=1e-10)
    if cap == 2.0:
        assert any(entry["share"] > 1.0 for entry in run["decided"].values())
        assert run["financing"]


def test_spy_held_is_bought_on_the_first_trade_day_at_the_same_costs() -> None:
    closes = _walk("2018-01-01", "2020-12-31", seed=3)
    run = simulate(_table(closes), datetime(2021, 1, 10, tzinfo=UTC), 1.0)
    first_trade = run["trades"][0][0]
    units = (START_VALUE - FEE_USD) / (1.0 + RATE) / closes[first_trade]
    assert run["benchmark"][0] == START_VALUE
    for end, value in zip(run["ends"][1:], run["benchmark"][1:], strict=True):
        assert value == pytest.approx(units * closes[end], rel=1e-12)


def test_the_share_uses_nothing_after_its_month_end() -> None:
    closes = _walk("2018-01-01", "2020-12-31", seed=5)
    now = datetime(2021, 1, 10, tzinfo=UTC)
    base = simulate(_table(closes), now, 2.0)
    end = pd.Timestamp("2019-06-28")  # a month-end; the next session is in July
    later = closes.copy()
    later[later.index > end] *= np.linspace(0.7, 1.4, int((later.index > end).sum()))
    moved = simulate(_table(later), now, 2.0)
    for when in base["decided"]:
        if when <= end:
            assert moved["decided"][when] == base["decided"][when]
    for when, before, after in zip(base["ends"], base["strategy"], moved["strategy"], strict=True):
        if when <= end:
            assert after == before
    changed = closes.copy()
    changed[end] *= 1.05
    assert simulate(_table(changed), now, 2.0)["decided"][end] != base["decided"][end]


def test_a_month_end_signal_is_traded_at_the_next_close() -> None:
    closes = _walk("2018-01-01", "2019-12-31", seed=9)
    run = simulate(_table(closes), datetime(2020, 1, 10, tzinfo=UTC), 1.0)
    days = list(closes.index)
    signals = run["ends"][:-1]
    next_close = [days[days.index(end) + 1] for end in signals]
    traded = [trade[0] for trade in run["trades"]]
    shares = [run["decided"][end]["share"] for end in signals]
    # Every month-end's share is set at the next close, except when version A is already all in
    # SPY and stays so: nothing to buy or sell.
    skipped = [day for day, share, before in zip(next_close, shares, [None, *shares[:-1]], strict=True)
               if share == 1.0 and before == 1.0]
    assert traded == [day for day in next_close if day not in skipped]
    assert skipped


def test_the_study_hides_the_held_back_period_until_asked() -> None:
    closes = _walk("2014-01-01", "2026-12-14", seed=21)
    hidden = study(_frame(closes), now=NOW)
    assert set(hidden["versions"]) == {"A", "B"}
    for version in hidden["versions"].values():
        assert version["held_back"] == {"hidden": True, "from": "2023-12", "to": "2026-11"}
        assert version["test"]["to"] == "2023-11"
        assert set(version["test"]["mark"]) == {
            "return_positive", "per_risk_above_benchmark", "worst_fall_smaller", "passed"
        }
        assert "basket" not in version["test"] and "funds_held_mean" not in version["test"]
    assert "passed" not in hidden
    shown = study(_frame(closes), now=NOW, include_held_back=True)
    for name, version in shown["versions"].items():
        assert version["test"] == hidden["versions"][name]["test"]
        assert version["held_back"]["from"] == "2023-12" and version["held_back"]["to"] == "2026-11"
        assert version["passed"] == (version["test"]["mark"]["passed"] and version["held_back"]["mark"]["passed"])
    assert shown["passed"] == any(version["passed"] for version in shown["versions"].values())
    assert shown["versions"]["A"]["test"]["financing_usd"] == 0.0


def test_the_mark_is_candidate_twos_on_the_periods_figures() -> None:
    closes = _walk("2014-01-01", "2026-12-14", seed=4)
    shown = study(_frame(closes), now=NOW, include_held_back=True)
    for version in shown["versions"].values():
        for period in (version["test"], version["held_back"]):
            ours, spy = period["strategy"], period["benchmark"]
            mark = period["mark"]
            assert mark["return_positive"] == (ours["return_pct"] > 0)
            assert mark["per_risk_above_benchmark"] == (ours["per_risk"] > spy["per_risk"])
            assert mark["worst_fall_smaller"] == (ours["worst_fall_pct"] > spy["worst_fall_pct"])
            assert period["share_held"]["months_below_1"] + period["share_held"]["months_above_1"] <= ours["months"]


def test_a_stale_history_is_refused() -> None:
    closes = _walk("2014-01-01", "2026-10-30", seed=2)
    with pytest.raises(ValueError):
        study(_frame(closes), now=NOW)


def _runner(monkeypatch: pytest.MonkeyPatch, tmp_path, clock: datetime):
    import importlib.util
    import sys
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / "research_vol_managed.py"
    spec = importlib.util.spec_from_file_location("research_vol_managed_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: ANN001, ANN206
            return clock

    monkeypatch.setattr(module, "datetime", Clock)
    log = tmp_path / "OPS_LOG.md"
    log.write_text("nothing yet\n")
    monkeypatch.setattr(module, "LOG", log)

    def run(*words: str) -> int:
        monkeypatch.setattr(sys, "argv", ["research_vol_managed.py", *words, "--dir", str(tmp_path)])
        return module.main()

    return module, run, log


def test_the_runner_holds_the_held_back_period_until_the_test_report_is_logged(monkeypatch, tmp_path, capsys) -> None:
    closes = _walk("2014-01-01", "2026-12-14", seed=31)
    _frame(closes).to_csv(tmp_path / "spy_daily.csv", index=False)
    module, run, log = _runner(monkeypatch, tmp_path, NOW)
    assert run("held-back") == 2  # no test report yet
    assert run("test") == 0
    saved = json.loads((tmp_path / "report_test.json").read_text())
    assert saved["prices_sha256"] == module._sha(tmp_path / "spy_daily.csv")
    assert all(version["held_back"].get("hidden") for version in saved["versions"].values())
    assert run("test") == 4  # never over an earlier report
    assert run("held-back") == 2  # its SHA-256 is not logged yet
    log.write_text(f"logged: {module._sha(tmp_path / 'report_test.json')}\n")
    later = NOW.replace(year=2027, month=2)  # run later: the months are still the logged ones
    module.datetime = type("Later", (datetime,), {"now": classmethod(lambda cls, tz=None: later)})
    assert run("held-back") == 0
    shown = json.loads((tmp_path / "report_held_back.json").read_text())
    for name, version in shown["versions"].items():
        assert version["held_back"]["to"] == "2026-11"
        assert version["test"] == saved["versions"][name]["test"]
    changed = closes.copy()
    changed[changed.index >= "2024-01-01"] *= 1.2
    _frame(changed).to_csv(tmp_path / "spy_daily.csv", index=False)
    assert run("held-back") == 5  # other prices than the logged report's
    capsys.readouterr()
