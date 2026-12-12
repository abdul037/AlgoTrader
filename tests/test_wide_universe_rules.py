"""More of the wide-universe study's rules, pinned (roadmap stage 3, candidate 5).

The mutation check of 2026-12-12 broke the study in 278 ways and tests/test_wide_universe.py
let 66 through; each test here closes one of those gaps. Made-up prices only."""

from __future__ import annotations

import json
import math
from concurrent.futures import Future
from datetime import UTC, date, datetime

import numpy as np
import pandas as pd
import pytest

from app.backtesting.engine import BacktestEngine
from app.backtesting.strategy_selection import strategy_kwargs_for
from app.research import wide_universe as wide
from app.research.wide_universe import (
    HELD_BACK,
    KEYS,
    TEST,
    Unreadable,
    bars_from_chart,
    key_figures,
    period_frame,
)
from app.strategies import get_strategy, get_strategy_specs
from tests.conftest import make_settings
from tests.test_wide_universe import (
    TODAY,
    Scripted,
    _frame,
    _payload,
    _run,
    _runner,
    _sessions,
    _spread,
    _trades,
)


def _engine(frame: pd.DataFrame, plan: dict[int, tuple]) -> list[dict]:
    return BacktestEngine(config=wide.engine_config()).run(
        symbol="MADE", strategy=Scripted(plan), file_path="x",
        data=frame[["timestamp", "open", "high", "low", "close", "volume"]], trade_window_start=frame["timestamp"].iloc[250],
    ).trades


# --- the stock list -------------------------------------------------------------------------


def test_the_bots_own_stocks_are_the_22_fixed_in_the_log() -> None:
    assert wide.OWN_STOCKS == (
        "AAPL", "ADBE", "AMD", "AMZN", "AVGO", "BAC", "COST", "CRM", "CSCO", "DIS", "GOOGL",
        "INTC", "JPM", "META", "MSFT", "NFLX", "NVDA", "PYPL", "QCOM", "TSLA", "WMT", "XOM",
    )
    assert {"GOOG"} == wide.SAME_COMPANY


def test_a_symbol_listed_twice_is_taken_once(monkeypatch) -> None:
    monkeypatch.setattr(wide, "DEFAULT_TOP_100_US", ("KO", "PEP", "AAPL"))
    monkeypatch.setattr(wide, "ADDITIONAL_LIQUID_US_100", ("PEP", "GOOG", "MCD", "KO"))
    assert wide.outside_stocks() == ["KO", "PEP", "MCD"]


# --- prices ---------------------------------------------------------------------------------


def test_a_bar_is_dated_by_its_new_york_day_at_any_hour() -> None:
    payload = _payload([date(2010, 1, 4), date(2010, 1, 5)], [10, 10], [10, 10], [10, 10], [10, 10])
    stamps = payload["chart"]["result"][0]["timestamp"]
    stamps[0] = int(datetime(2010, 1, 4, 20, 0, tzinfo=wide.NEW_YORK).timestamp())  # 01:00 UTC on the 5th
    stamps[1] = int(datetime(2010, 1, 5, 0, 0, tzinfo=wide.NEW_YORK).timestamp())
    frame, _ = bars_from_chart(payload, today=TODAY)
    assert list(frame["date"]) == [date(2010, 1, 4), date(2010, 1, 5)]


def test_a_summer_bar_is_stamped_at_new_york_midnight_too() -> None:
    frame, _ = bars_from_chart(_payload([date(2010, 7, 1)], [10], [10], [10], [10]), today=TODAY)
    assert frame["timestamp"].iloc[0] == pd.Timestamp("2010-07-01T04:00:00Z")


def test_a_bar_missing_only_its_adjusted_close_is_dropped_and_counted() -> None:
    days = _sessions("2010-01-04", 200)
    adjusted: list = [10.0] * 200
    adjusted[5] = None
    adjusted[6] = float("nan")
    frame, counts = bars_from_chart(
        _payload(days, [10.0] * 200, [10.0] * 200, [10.0] * 200, [10.0] * 200, adjusted=adjusted), today=TODAY
    )
    assert counts["missing"] == 2 and counts["bars"] == 198 == len(frame)  # bars are the bars kept
    assert not frame["close"].isna().any() and not {days[5], days[6]} & set(frame["date"])


@pytest.mark.parametrize("column", ["open", "high", "low", "close"])
@pytest.mark.parametrize("value", [0.0, -1.0])
def test_any_price_at_or_below_zero_leaves_the_stock_out(column, value) -> None:
    days = _sessions("2010-01-04", 5)
    payload = _payload(days, [10.0] * 5, [10.0] * 5, [10.0] * 5, [10.0] * 5)
    payload["chart"]["result"][0]["indicators"]["quote"][0][column][2] = value
    with pytest.raises(Unreadable, match="at or below zero"):
        bars_from_chart(payload, today=TODAY)


def test_a_bar_dated_on_a_sunday_leaves_the_stock_out() -> None:
    with pytest.raises(Unreadable, match="weekend"):
        bars_from_chart(_payload([date(2010, 1, 8), date(2010, 1, 10)], [10, 10], [10, 10], [10, 10], [10, 10]), today=TODAY)


def test_on_a_falling_bar_the_high_is_widened_to_the_open_and_the_low_to_the_close() -> None:
    days = _sessions("2010-01-04", 2)
    # both bars open 10.4 and close 10.0; the first's high (10.2) is under its open, the second's low (10.2) is over its close
    frame, counts = bars_from_chart(_payload(days, [10.4, 10.4], [10.2, 10.5], [9.9, 10.2], [10.0, 10.0]), today=TODAY)
    assert counts["widened"] == 2
    assert list(frame["high"]) == pytest.approx([10.4, 10.5]) and list(frame["low"]) == pytest.approx([9.9, 10.0])


def test_the_widened_count_is_not_moved_by_rounding_and_counts_a_small_real_gap() -> None:
    days = _sessions("2010-01-04", 2)
    assert 10.01 * (3.43 / 10.01) < 3.43  # scaling leaves the first bar's high one rounding step under its close
    frame, counts = bars_from_chart(
        _payload(days, [10.0, 10.0], [10.01, 9.95], [10.0, 9.9], [10.01, 10.0], adjusted=[3.43, 10.0]), today=TODAY
    )
    assert counts["widened"] == 1  # the second bar only: its high is 0.5% under its close
    assert list(frame["high"]) == [3.43, 10.0]


def test_a_nan_volume_is_zero_and_counted_and_the_volume_is_never_scaled() -> None:
    days = _sessions("2010-01-04", 3)
    frame, counts = bars_from_chart(
        _payload(days, [10.0] * 3, [10.0] * 3, [10.0] * 3, [10.0] * 3, adjusted=[5.0, 5.0, 10.0], volumes=[400, float("nan"), 600]),
        today=TODAY,
    )
    assert counts["volume_missing"] == 1 and list(frame["volume"]) == [400.0, 0.0, 600.0]


def test_bars_that_arrive_out_of_order_are_put_in_date_order() -> None:
    days = _sessions("2010-01-04", 4)
    mixed = [days[2], days[0], days[3], days[1]]
    frame, _ = bars_from_chart(_payload(mixed, [3, 1, 4, 2], [3, 1, 4, 2], [3, 1, 4, 2], [3, 1, 4, 2]), today=TODAY)
    assert list(frame["date"]) == days and list(frame["close"]) == [1.0, 2.0, 3.0, 4.0]
    assert frame["timestamp"].is_monotonic_increasing and list(frame.index) == [0, 1, 2, 3]


@pytest.mark.parametrize(
    "change",
    [
        lambda result: result["indicators"]["adjclose"][0]["adjclose"].pop(),
        lambda result: result["indicators"]["adjclose"][0]["adjclose"].append(10.0),
        lambda result: result["indicators"]["quote"][0]["open"].append(10.0),
    ],
)
def test_a_column_shorter_or_longer_than_the_stamps_leaves_the_stock_out(change) -> None:
    payload = _payload(_sessions("2010-01-04", 5), [10.0] * 5, [10.0] * 5, [10.0] * 5, [10.0] * 5)
    change(payload["chart"]["result"][0])
    with pytest.raises(Unreadable, match="different lengths"):
        bars_from_chart(payload, today=TODAY)


def test_an_empty_result_list_is_not_a_chart_answer() -> None:
    with pytest.raises(Unreadable, match="not a chart answer"):
        bars_from_chart({"chart": {"result": []}}, today=TODAY)


# --- the strategies -------------------------------------------------------------------------


def test_every_key_is_built_from_its_daily_spec_with_the_settings(tmp_path) -> None:
    settings = make_settings(tmp_path)
    specs = {spec.name: spec for spec in get_strategy_specs(timeframe="1d")}
    for key in KEYS:
        built = wide.strategy_for(key, settings)
        assert vars(built) == vars(get_strategy(key, **strategy_kwargs_for(settings, specs[key]))), key
        assert getattr(built, "timeframe", "1d") == "1d", key
    assert wide.strategy_for("pullback_trend", settings).trend_window == 100
    # the one key the settings reach: the batch backtest raises its relative-volume floor to the settings'
    assert wide.strategy_for("rsi_vwap_ema_confluence", settings).minimum_relative_volume == 1.25


# --- the periods ----------------------------------------------------------------------------


def test_exactly_500_bars_before_the_held_back_date_is_enough_and_499_is_not() -> None:
    before = [stamp.date() for stamp in pd.bdate_range(end="2023-11-30", periods=500)]
    after = _sessions("2023-12-01", 20)
    data, first = period_frame(_frame(before + after, [50.0] * 520), TEST)
    assert (len(data), first) == (500, 250)
    assert period_frame(_frame(before[1:] + after, [50.0] * 519), TEST) is None


def test_a_stock_of_exactly_250_bars_has_no_held_back_run_and_one_of_251_trades_from_its_last() -> None:
    short = _frame(_sessions("2025-06-02", 250), [80.0] * 250)
    assert period_frame(short, HELD_BACK) is None and _run(short, {249: ("buy", 78.0, 84.0, None)}, HELD_BACK) is None
    data, first = period_frame(_frame(_sessions("2025-06-02", 251), [80.0] * 251), HELD_BACK)
    assert (len(data), first) == (251, 250)


# --- what the engine is given ---------------------------------------------------------------


def test_the_engine_is_given_the_periods_own_bars_column_for_column() -> None:
    days = _sessions("2021-06-01", 800)
    closes = list(100.0 + np.cumsum(np.sin(np.arange(800) / 7.0)))
    opens = [closes[0], *closes[:-1]]
    frame = _frame(days, closes, highs=[max(o, c) * 1.01 for o, c in zip(opens, closes, strict=True)],
                   lows=[min(o, c) * 0.99 for o, c in zip(opens, closes, strict=True)])
    seen: list[pd.DataFrame] = []

    class Seeing:
        name = "seeing"
        required_bars = 1

        def generate_signal(self, data: pd.DataFrame, symbol: str) -> None:
            seen.append(data)

    assert wide.run_stock(frame, "seeing", TEST, symbol="MADE", strategy_factory=Seeing) == []
    data, first = period_frame(frame, TEST)
    assert len(seen) == len(data) - first and len(seen[0]) == first + 1  # one look a traded bar, warm-up in view
    last = seen[-1].reset_index(drop=True)
    for column in ("open", "high", "low", "close", "volume"):
        assert list(last[column]) == list(data[column]), column
    assert list(last["timestamp"]) == list(data["timestamp"])
    assert (last["high"] > last["close"]).all() and (last["low"] < last["close"]).all() and (last["close"] != last["open"]).any()


# --- the drift, the excess, the quarter -----------------------------------------------------


def test_the_drift_is_the_plain_average_of_the_daily_returns_from_the_first_traded_bar_on() -> None:
    """Uneven returns: +5% into bar 250 (the first traded bar), +2% into bar 400, flat otherwise.
    The average over the 350 traded bars is 0.07 / 350; the median is 0, the average from bar
    251 is 0.02 / 349, the compound rate is lower."""

    days = _sessions("2010-01-04", 600)
    closes = [100.0] * 250 + [105.0] * 150 + [107.1] * 200
    frame = _frame(days, closes)
    plan = {300: ("buy", 94.5, 150.0, {"max_hold_bars": 5})}
    (trade,) = _run(frame, plan)
    (record,) = _engine(frame, plan)
    drift = (0.05 + 0.02) / 350
    assert trade["sessions"] == 5.0 and record["notional_usd"] > 900
    assert trade["excess_r"] == pytest.approx((record["pnl_usd"] - record["notional_usd"] * ((1.0 + drift) ** 5 - 1.0)) / 100.0, rel=1e-4)


def test_the_drift_is_compounded_over_the_part_of_the_exit_bar_too() -> None:
    growth = 0.001
    days = _sessions("2010-01-04", 600)
    closes = [50.0 * (1.0 + growth) ** index for index in range(600)]
    frame = _frame(days, closes)
    plan = {300: ("buy", closes[300] * 0.5, closes[300] * 3.0, None)}  # held to the last bar's close
    (trade,) = _run(frame, plan)
    (record,) = _engine(frame, plan)
    assert (trade["reason"], trade["sessions"]) == ("end_of_data", 299.0)
    assert trade["r"] == pytest.approx(record["pnl_usd"] / 100.0)  # out at the last close, not the last open
    assert trade["excess_r"] == pytest.approx((record["pnl_usd"] - record["notional_usd"] * ((1.0 + growth) ** 299 - 1.0)) / 100.0)
    assert trade["excess_r"] != pytest.approx((record["pnl_usd"] - record["notional_usd"] * ((1.0 + growth) ** 298 - 1.0)) / 100.0)


def test_a_later_trades_excess_and_overnight_charge_are_over_the_account_before_it() -> None:
    days = _sessions("2010-01-04", 600)
    closes = [100.0] * 600
    for index in range(301, 600):
        closes[index] = 104.0
    for index in range(341, 600):
        closes[index] = 99.0
    frame = _frame(days, closes)
    plan = {299: ("buy", 97.0, 103.0, None), 339: ("buy", 100.0, 110.0, None)}
    trades = _run(frame, plan)
    first, second = _engine(frame, plan)
    unit = (10_000.0 + first["pnl_usd"]) / 100.0
    drift = float(pd.Series(closes).pct_change().iloc[250:].mean())
    drift_usd = second["notional_usd"] * ((1.0 + drift) ** trades[1]["sessions"] - 1.0)
    assert first["pnl_usd"] > 50 and second["financing_usd"] > 0 and drift != 0
    assert trades[1]["excess_r"] == pytest.approx((second["pnl_usd"] - drift_usd) / unit)
    assert trades[1]["financing_r"] == pytest.approx(second["financing_usd"] / unit)
    assert trades[1]["excess_r"] != pytest.approx((second["pnl_usd"] - drift_usd) / 100.0)
    assert trades[1]["financing_r"] != pytest.approx(second["financing_usd"] / 100.0)


def test_every_quarter_starts_on_its_first_month() -> None:
    days = _sessions("2010-01-04", 600)
    frame = _frame(days, [100.0] * 600)
    got = {}
    for target in (date(2011, 1, 3), date(2011, 6, 30), date(2011, 7, 1), date(2011, 9, 30), date(2011, 10, 3), date(2011, 11, 1)):
        (trade,) = _run(frame, {days.index(target) - 1: ("buy", 95.0, 110.0, {"max_hold_bars": 1})})
        got[trade["entry"]] = trade["quarter"]
    assert got == {
        "2011-01-03": "2011Q1", "2011-06-30": "2011Q2", "2011-07-01": "2011Q3",
        "2011-09-30": "2011Q3", "2011-10-03": "2011Q4", "2011-11-01": "2011Q4",
    }


# --- the figures and the marks --------------------------------------------------------------


def test_trades_of_different_stocks_in_one_quarter_are_one_cluster() -> None:
    quarters = ["2010Q1", "2010Q1", "2010Q2", "2010Q2"]
    values = [1.0, 1.0, -1.0, -1.0]
    figures = key_figures(_trades(values, quarters, symbol="A") + _trades(values, quarters, symbol="B"), period=TEST)
    # two clusters with sums +4 and -4 over 8 trades: sqrt(2/1 * 32) / 8 = 1.0 (by stock and quarter it would be 0.5774)
    assert (figures["stocks"], figures["quarters"], figures["mean_r"], figures["se_r"]) == (2, 2, 0.0, 1.0)


def test_the_marks_boundaries_are_at_least_for_the_floor_and_above_for_zero() -> None:
    assert key_figures(_trades([0.03], ["2010Q1"]), period=TEST)["mark"]["mean_at_least_floor"] is True
    level = key_figures(_trades([0.5, -0.5, 0.5, -0.5], ["2010Q1", "2010Q1", "2010Q2", "2010Q2"]), period=TEST)
    assert (level["mean_r"], level["se_r"], level["excess_r"], level["se_excess_r"]) == (0.0, 0.0, 0.0, 0.0)
    assert level["mark"]["excess_clear_of_zero"] is False and level["clearly_losing"] is False
    held = key_figures(_trades([0.5, -0.5], ["2024Q1", "2024Q2"]), period=HELD_BACK)
    assert held["mark"] == {"mean_positive": False, "excess_positive": False, "passed": False}


def test_the_excess_part_of_the_mark_reads_the_unrounded_figures() -> None:
    values, quarters = _spread(0.2)
    small, _ = _spread(0.00004)
    figures = key_figures(_trades(values, quarters, excess=small), period=TEST)
    assert figures["excess_r"] == 0.0 and figures["se_excess_r"] == 0.0  # as shown
    assert figures["mark"]["excess_clear_of_zero"] is True and figures["mark"]["passed"] is True


def test_clearly_losing_reads_the_result_not_the_excess() -> None:
    count, groups = 400, 40
    quarters = [f"{2006 + (index // 10) // 4}Q{(index // 10) % 4 + 1}" for index in range(count)]
    swing = [(0.3 if (index // 10) % 2 else -0.3) for index in range(count)]
    error = math.sqrt((groups / (groups - 1)) * groups * (10 * 0.3) ** 2) / count
    losing = [-3.5 * error + move for move in swing]
    gaining = [3.5 * error + move for move in swing]
    assert key_figures(_trades(losing, quarters, excess=gaining), period=TEST)["clearly_losing"] is True
    assert key_figures(_trades(gaining, quarters, excess=losing), period=TEST)["clearly_losing"] is False


def test_a_held_back_mean_between_zero_and_the_floor_meets_the_held_back_mark() -> None:
    figures = key_figures(_trades([0.02, 0.01], ["2024Q1", "2024Q2"], excess=[0.002, 0.001]), period=HELD_BACK)
    assert figures["mark"] == {"mean_positive": True, "excess_positive": True, "passed": True}


def test_the_overnight_charge_figure_is_the_mean_of_the_trades_charges() -> None:
    trades = _trades([1.0, -1.0, 0.5], ["2010Q1", "2010Q2", "2010Q3"])
    for trade, charge in zip(trades, (0.01, 0.02, 0.06), strict=True):
        trade["financing_r"] = charge
    assert key_figures(trades, period=TEST)["mean_financing_r"] == 0.03


# --- the runner -----------------------------------------------------------------------------


def test_main_hands_run_the_period_and_the_group_it_was_given(tmp_path, monkeypatch) -> None:
    runner = _runner()
    called: list = []
    monkeypatch.setattr(runner, "run", lambda *args: called.append(args) or 0)
    monkeypatch.setattr("sys.argv", ["x", "run", "--dir", str(tmp_path)])
    assert runner.main() == 0
    monkeypatch.setattr("sys.argv", ["x", "run", "--dir", str(tmp_path), "--period", "held_back", "--group", "own", "--test-period-logged"])
    assert runner.main() == 0
    assert called == [(tmp_path, "test", "outside", 4, 3600.0), (tmp_path, "held_back", "own", 4, 3600.0)]


def test_the_two_groups_are_the_outside_stocks_and_the_bots_own() -> None:
    runner = _runner()
    assert sorted(runner.GROUPS) == ["outside", "own"]
    assert runner.GROUPS["outside"]() == wide.outside_stocks() and len(runner.GROUPS["outside"]()) == 177
    assert runner.GROUPS["own"]() == list(wide.OWN_STOCKS) and len(runner.GROUPS["own"]()) == 22


class _Answer:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self) -> bytes:
        return self.body


def test_a_success_ends_a_run_of_failures_and_each_request_is_the_fixed_address_after_a_pause(tmp_path, monkeypatch) -> None:
    runner = _runner()
    monkeypatch.setattr(runner, "GROUPS", {"outside": lambda: ["AA", "BB", "BRK.B", "DD", "EE"], "own": lambda: ["FF"]})
    slept: list[float] = []
    monkeypatch.setattr(runner.time, "sleep", slept.append)
    (tmp_path / "manifest.json").write_text(json.dumps({"gathered_on": "2026-12-12", "files": {}}))
    good = json.dumps(_payload([date(2010, 1, 4)], [1], [1], [1], [1])).encode()
    urls: list[str] = []

    def urlopen(request, timeout):
        urls.append(request.full_url)
        if "/BRK-B?" in request.full_url or "/FF?" in request.full_url:
            return _Answer(good)
        raise TimeoutError("refused")

    monkeypatch.setattr(runner.urllib.request, "urlopen", urlopen)
    runner.fetch(tmp_path)
    start = int(datetime(2005, 1, 3, tzinfo=UTC).timestamp())
    end = int(datetime(2026, 12, 12, tzinfo=UTC).timestamp())
    assert start == 1104710400
    # two failures, a success, two failures: never three in a row, so all six are asked
    assert urls == [
        f"https://query1.finance.yahoo.com/v8/finance/chart/{name}?period1={start}&period2={end}&interval=1d&events=div%2Csplits"
        for name in ("AA", "BB", "BRK-B", "DD", "EE", "FF")
    ]
    assert slept == [1.5] * 6
    assert sorted(json.loads((tmp_path / "manifest.json").read_text())["files"]) == ["BRK.B", "FF"]
    assert (tmp_path / "raw/BRK.B.json").read_bytes() == good


def _random_payload(start: str, count: int, seed: int = 11) -> tuple[list[date], dict]:
    days = _sessions(start, count)
    closes = list(40.0 * np.exp(np.cumsum(np.random.default_rng(seed).normal(0.0004, 0.02, count))))
    opens = [closes[0], *closes[:-1]]
    highs = [max(o, c) * 1.01 for o, c in zip(opens, closes, strict=True)]
    lows = [min(o, c) * 0.99 for o, c in zip(opens, closes, strict=True)]
    return days, _payload(days, opens, highs, lows, closes)


def test_one_stock_runs_the_period_it_is_given_and_cuts_the_bars_at_the_gathering_date(tmp_path, monkeypatch) -> None:
    runner = _runner()
    days, payload = _random_payload("2021-01-04", 1400)  # to the spring of 2026
    (tmp_path / "raw").mkdir()
    (tmp_path / "raw/AA.json").write_text(json.dumps(payload))
    flat = _sessions("2019-01-02", 1300)
    (tmp_path / "raw/FL.json").write_text(json.dumps(_payload(flat, [5] * 1300, [5] * 1300, [5] * 1300, [5] * 1300)))
    monkeypatch.setattr(runner.study_module, "KEYS", ("ma_crossover",))
    # the held-back period: its own folder, its own trades, nothing in the test folder
    runner._one_stock(str(tmp_path), "AA", HELD_BACK, "2026-12-12")
    assert not (tmp_path / "test").exists()
    held = json.loads((tmp_path / "held_back/AA.json").read_text())
    assert held["period"] == "held_back" and held["no_run"] == [] and held["trades"]["ma_crossover"]
    assert min(trade["entry"] for trade in held["trades"]["ma_crossover"]) > "2023-12-01"
    # bars from the gathering date on are not used, whatever the day of the run
    runner._one_stock(str(tmp_path), "AA", TEST, "2025-01-02")
    cut = json.loads((tmp_path / "test/AA.json").read_text())
    assert cut["counts"]["bars"] == sum(day < date(2025, 1, 2) for day in days) < 1400
    # a stock that ran and never traded is a run with no trades, not a stock with no run
    runner._one_stock(str(tmp_path), "FL", TEST, "2026-12-12")
    quiet = json.loads((tmp_path / "test/FL.json").read_text())
    assert quiet["trades"] == {"ma_crossover": []} and quiet["no_run"] == []


def test_run_hands_each_fetched_stock_without_a_file_to_one_stock_with_the_period(tmp_path, monkeypatch, capsys) -> None:
    runner = _runner()
    (tmp_path / "manifest.json").write_text(json.dumps({"gathered_on": "2026-12-12", "files": {"AA": {}, "BB": {}, "CC": {}}}))
    (tmp_path / "test").mkdir()
    (tmp_path / "test/BB.json").write_text("{}")
    monkeypatch.setattr(runner, "GROUPS", {"outside": lambda: ["AA", "BB", "CC", "DD"], "own": lambda: []})
    calls: list = []

    class Inline:
        """Runs each task at once, in this process."""

        def __init__(self, max_workers: int) -> None:
            self.max_workers = max_workers

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def submit(self, function, *args):
            future: Future = Future()
            future.set_result(function(*args))
            return future

    monkeypatch.setattr(runner, "ProcessPoolExecutor", Inline)
    monkeypatch.setattr(runner, "_one_stock", lambda *args: calls.append(args) or args[1])
    assert runner.run(tmp_path, TEST, "outside", 2, 60.0) == 0
    assert calls == [(str(tmp_path), "AA", "test", "2026-12-12"), (str(tmp_path), "CC", "test", "2026-12-12")]
    assert "ran 2 stocks" in capsys.readouterr().out
    assert runner.run(tmp_path / "empty", TEST, "outside", 1, 60.0) == 1  # nothing fetched


def test_the_report_pools_every_run_stock_and_reads_each_period_from_its_own_folder(tmp_path, monkeypatch, capsys) -> None:
    runner = _runner()
    monkeypatch.setattr(runner, "GROUPS", {"outside": lambda: ["AA", "BB", "CC", "DD"], "own": lambda: []})
    (tmp_path / "manifest.json").write_text(json.dumps({"gathered_on": "2026-12-12", "files": {"AA": {}, "BB": {}, "CC": {}}}))
    good, quarters = _spread(0.2)
    key = KEYS[0]

    def result(symbol: str, period: str, trades: list[dict], counts: dict) -> dict:
        return {"symbol": symbol, "period": period, "trades": {key: trades}, "no_run": [], "counts": counts, "seconds": 0.0}

    files = {
        "test/AA.json": result("AA", "test", _trades(good[:200], quarters[:200], symbol="AA"), {"bars": 1000, "missing": 1, "widened": 3, "volume_missing": 0}),
        "test/BB.json": result("BB", "test", _trades(good[200:], quarters[200:], symbol="BB"), {"bars": 900, "missing": 2, "widened": 4, "volume_missing": 5}),
        "held_back/AA.json": result("AA", "held_back", _trades([0.3, 0.1], ["2024Q1", "2024Q2"], symbol="AA"), {"bars": 1700, "missing": 1, "widened": 3, "volume_missing": 0}),
        "held_back/BB.json": result("BB", "held_back", _trades([0.2], ["2024Q3"], symbol="BB"), {"bars": 1600, "missing": 2, "widened": 4, "volume_missing": 5}),
    }
    for name, value in files.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(json.dumps(value))
    runner.report(tmp_path, "outside", False)
    saved = json.loads((tmp_path / "report_outside.json").read_text())
    note = saved["notes"]["test"]
    assert (note["stocks_run"], note["bars"], note["missing"], note["widened"], note["volume_missing"]) == (2, 1900, 3, 7, 5)
    assert note["not_run_yet"] == ["CC"] and saved["notes"]["not_fetched"] == ["DD"] and "held_back" not in saved["notes"]
    figures = saved["study"]["keys"][key]["test"]
    assert (figures["trades"], figures["stocks"]) == (400, 2) and saved["study"]["met_test_mark"] == [key]
    assert "passed" not in saved["study"] and "HELD_BACK" not in capsys.readouterr().out
    runner.report(tmp_path, "outside", True)
    saved = json.loads((tmp_path / "report_outside_held_back.json").read_text())
    assert saved["study"]["keys"][key]["held_back"]["trades"] == 3 and saved["study"]["keys"][key]["test"]["trades"] == 400
    assert (saved["notes"]["held_back"]["stocks_run"], saved["notes"]["held_back"]["bars"]) == (2, 3300)
    assert saved["study"]["passed_keys"] == [key] and saved["study"]["passed"] is True
    assert "HELD_BACK" in capsys.readouterr().out
