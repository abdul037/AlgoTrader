"""The bot's daily strategies on stocks outside its universe (roadmap stage 3, candidate 5;
app/research/wide_universe.py and scripts/research_wide_universe.py).

Research only and offline. The rules are pinned as fixed in OPS_LOG on 2026-12-12 before any
price or result was seen, on made-up prices and scripted strategies.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import math
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.backtesting.cost_model import CostModel, with_etoro_trade_fees
from app.backtesting.engine import BacktestEngine
from app.models.signal import Signal, SignalAction
from app.research import wide_universe as wide
from app.research.wide_universe import (
    HELD_BACK,
    HELD_BACK_FROM,
    KEYS,
    TEST,
    WARMUP_BARS,
    Unreadable,
    bars_from_chart,
    key_figures,
    period_frame,
    run_stock,
    study,
)
from app.strategies import get_strategy_specs
from app.universe.us_stocks import ADDITIONAL_LIQUID_US_100, DEFAULT_TOP_100_US
from tests.conftest import make_settings

ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2026, 12, 12)


# --- made-up prices -------------------------------------------------------------------------


def _sessions(start: str, count: int) -> list[date]:
    return [stamp.date() for stamp in pd.bdate_range(start, periods=count)]


def _payload(days, opens, highs, lows, closes, adjusted=None, volumes=None) -> dict:
    """A Yahoo chart answer: each bar stamped 09:30 New York of its date."""

    stamps = [int(datetime(d.year, d.month, d.day, 9, 30, tzinfo=wide.NEW_YORK).timestamp()) for d in days]
    return {
        "chart": {
            "result": [
                {
                    "timestamp": stamps,
                    "indicators": {
                        "quote": [
                            {
                                "open": list(opens), "high": list(highs), "low": list(lows), "close": list(closes),
                                "volume": list(volumes) if volumes is not None else [1_000_000] * len(days),
                            }
                        ],
                        "adjclose": [{"adjclose": list(adjusted) if adjusted is not None else list(closes)}],
                    },
                }
            ]
        }
    }


def _frame(days: list[date], closes, *, opens=None, highs=None, lows=None) -> pd.DataFrame:
    """The engine's frame for made-up closes; by default each bar opens at the close before it
    and its high and low are its open and close."""

    closes = [float(value) for value in closes]
    opens = [closes[0], *closes[:-1]] if opens is None else [float(value) for value in opens]
    highs = [max(o, c) for o, c in zip(opens, closes, strict=True)] if highs is None else list(highs)
    lows = [min(o, c) for o, c in zip(opens, closes, strict=True)] if lows is None else list(lows)
    frame, _ = bars_from_chart(_payload(days, opens, highs, lows, closes), today=TODAY)
    return frame


class Scripted:
    """Buys or sells on the bar indexes its plan names: ``{index: ("buy", stop, target, metadata)}``
    or ``{index: ("sell",)}``."""

    name = "scripted"
    required_bars = 1

    def __init__(self, plan: dict[int, tuple]) -> None:
        self.plan = plan

    def generate_signal(self, data: pd.DataFrame, symbol: str) -> Signal | None:
        step = self.plan.get(len(data) - 1)
        if step is None:
            return None
        price = float(data["close"].iloc[-1])
        if step[0] == "sell":
            return Signal(symbol=symbol, strategy_name=self.name, action=SignalAction.SELL, rationale="scripted", price=price)
        _, stop, target, metadata = step
        return Signal(
            symbol=symbol, strategy_name=self.name, action=SignalAction.BUY, rationale="scripted",
            price=price, stop_loss=stop, take_profit=target, metadata=metadata or {},
        )


def _run(frame: pd.DataFrame, plan: dict[int, tuple], period: str = TEST) -> list[dict] | None:
    return run_stock(frame, "scripted", period, symbol="MADE", strategy_factory=lambda: Scripted(plan))


def _flat(count: int = 600, start: str = "2010-01-04", price: float = 100.0) -> tuple[list[date], list[float]]:
    return _sessions(start, count), [price] * count


# --- the rules fixed before the test --------------------------------------------------------


def test_the_rules_are_the_ones_fixed_before_the_test() -> None:
    assert [date(2005, 1, 3), date(2023, 12, 1)] == [wide.FIRST_BAR, wide.HELD_BACK_FROM]
    assert (wide.WARMUP_BARS, wide.MIN_TEST_BARS, wide.MAX_MISSING_SHARE) == (250, 500, 0.01)
    assert (wide.START_CASH, wide.RISK_PCT) == (10_000.0, 1.0)
    assert (wide.MIN_TRADES, wide.MIN_MEAN_R, wide.Z) == (200, 0.03, 3.0)


def test_the_stocks_are_the_repository_list_less_the_bots_own_and_goog() -> None:
    stocks = wide.outside_stocks()
    listed = [*DEFAULT_TOP_100_US, *ADDITIONAL_LIQUID_US_100]
    assert len(stocks) == 177 == len(set(stocks))
    assert len(wide.OWN_STOCKS) == 22 and set(wide.OWN_STOCKS) <= set(listed)
    assert not set(stocks) & set(wide.OWN_STOCKS) and "GOOG" not in stocks and "GOOGL" not in stocks
    assert stocks == [symbol for symbol in listed if symbol not in wide.OWN_STOCKS and symbol != "GOOG"]
    assert "BRK.B" in stocks and wide.yahoo_symbol("BRK.B") == "BRK-B" and wide.yahoo_symbol("ko") == "KO"


def test_the_keys_are_every_daily_strategy_that_trades_from_one_stock() -> None:
    daily = {spec.name for spec in get_strategy_specs(timeframe="1d")}
    assert set(wide.LEFT_OUT_KEYS) == {"pairs_stat_arb", "post_earnings_drift"} <= daily
    assert list(KEYS) == sorted(daily - set(wide.LEFT_OUT_KEYS)) and len(KEYS) == 17


def test_the_engine_is_the_daily_evidence_run(tmp_path, monkeypatch) -> None:
    """The config is the one the batch backtest builds for a daily unit, field for field."""

    from app.backtesting.batch import BatchBacktestService

    seen: list = []
    days, closes = _flat(60)
    history = _frame(days, closes)[["timestamp", "open", "high", "low", "close", "volume"]]

    class Data:
        def get_history(self, symbol, **kwargs):
            return history

    class Logs:
        def log(self, *args, **kwargs):
            return None

    service = BatchBacktestService(
        settings=make_settings(tmp_path, max_risk_per_trade_pct=wide.RISK_PCT),
        market_data_engine=Data(), backtest_repository=None, run_log_repository=Logs(),
    )
    monkeypatch.setattr(
        service, "_run_strategy",
        lambda **kwargs: seen.append(kwargs["engine"].config) or {"symbol": "KO", "strategy_name": "x", "timeframe": "1d"},
    )
    service.run(symbols=["KO"], timeframes=["1d"], strategy_names=["ma_crossover"])
    assert seen and seen[0] == wide.engine_config()
    config = wide.engine_config()
    assert config.cost_model == with_etoro_trade_fees(CostModel(), crypto=False)
    assert (config.initial_cash, config.risk_per_trade_pct, config.bars_per_year) == (10_000.0, 1.0, 252)
    assert not config.flatten_at_session_end and not config.short_entries and config.entry_delay_bars == 0


def test_a_key_is_built_as_the_batch_backtest_builds_it(tmp_path) -> None:
    settings = make_settings(tmp_path)
    strategy = wide.strategy_for("ma_crossover", settings)
    assert strategy.name == "ma_crossover" and (strategy.fast_window, strategy.slow_window) == (5, 20)
    for key in KEYS:
        assert wide.strategy_for(key, settings).name == key


# --- prices as the engine's frame -----------------------------------------------------------


def test_prices_are_scaled_by_the_adjusted_close_and_dated_in_new_york() -> None:
    days = [date(2005, 1, 3), date(2005, 1, 4), date(2005, 1, 5)]
    frame, counts = bars_from_chart(
        _payload(days, [10, 11, 12], [12, 13, 14], [9, 10, 11], [11, 12, 13], adjusted=[5.5, 9.0, 13.0]), today=TODAY
    )
    assert list(frame["date"]) == days and counts == {"bars": 3, "missing": 0, "widened": 0, "volume_missing": 0}
    assert list(frame["close"]) == [5.5, 9.0, 13.0]
    assert list(frame["open"]) == pytest.approx([5.0, 8.25, 12.0])
    assert list(frame["high"]) == pytest.approx([6.0, 9.75, 14.0]) and list(frame["low"]) == pytest.approx([4.5, 7.5, 11.0])
    # midnight New York of the session, as UTC (winter: 05:00)
    assert frame["timestamp"].iloc[0] == pd.Timestamp("2005-01-03T05:00:00Z")
    assert str(frame["timestamp"].dt.tz) == "UTC"


def test_only_sessions_from_the_first_bar_to_the_day_before_the_gathering_are_used() -> None:
    days = [date(2004, 12, 31), date(2005, 1, 3), date(2026, 12, 10), date(2026, 12, 11)]
    kept, _ = bars_from_chart(_payload(days, [10] * 4, [10] * 4, [10] * 4, [10] * 4), today=date(2026, 12, 11))
    assert list(kept["date"]) == [date(2005, 1, 3), date(2026, 12, 10)]


def test_a_bar_without_a_price_is_dropped_and_too_many_leave_the_stock_out() -> None:
    days = _sessions("2010-01-04", 200)
    closes: list = [10.0] * 200
    closes[7] = None
    closes[9] = float("nan")
    frame, counts = bars_from_chart(_payload(days, [10.0] * 200, [10.0] * 200, [10.0] * 200, closes), today=TODAY)
    assert counts["missing"] == 2 and len(frame) == 198 and days[7] not in set(frame["date"])
    closes[11] = None  # 3 of 200 is more than 1%
    with pytest.raises(Unreadable, match="3 of 200"):
        bars_from_chart(_payload(days, [10.0] * 200, [10.0] * 200, [10.0] * 200, closes), today=TODAY)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda p: p["chart"]["result"][0]["indicators"]["quote"][0]["low"].__setitem__(1, 0.0), "at or below zero"),
        (lambda p: p["chart"]["result"][0]["indicators"]["adjclose"][0]["adjclose"].__setitem__(1, -1.0), "at or below zero"),
        (lambda p: p["chart"]["result"][0]["timestamp"].__setitem__(1, p["chart"]["result"][0]["timestamp"][0]), "two bars"),
        (lambda p: p["chart"]["result"][0]["indicators"]["quote"][0]["open"].pop(), "different lengths"),
        (lambda p: p["chart"].__setitem__("result", None), "not a chart answer"),
        (lambda p: p["chart"]["result"][0]["indicators"].pop("adjclose"), "not a chart answer"),
    ],
)
def test_a_history_that_cannot_be_read_is_left_out(change, message) -> None:
    days = _sessions("2010-01-04", 5)
    payload = _payload(days, [10.0] * 5, [10.0] * 5, [10.0] * 5, [10.0] * 5)
    change(payload)
    with pytest.raises(Unreadable, match=message):
        bars_from_chart(payload, today=TODAY)


def test_a_bar_dated_on_a_weekend_leaves_the_stock_out_and_no_bars_is_no_history() -> None:
    with pytest.raises(Unreadable, match="weekend"):
        bars_from_chart(_payload([date(2010, 1, 8), date(2010, 1, 9)], [10, 10], [10, 10], [10, 10], [10, 10]), today=TODAY)
    with pytest.raises(Unreadable, match="no bars"):
        bars_from_chart(_payload([date(2004, 1, 5)], [10], [10], [10], [10]), today=TODAY)


def test_a_high_or_low_that_does_not_contain_the_bar_is_widened_and_counted() -> None:
    days = _sessions("2010-01-04", 3)
    frame, counts = bars_from_chart(
        _payload(days, [10.0, 10.0, 10.0], [10.5, 9.9, 10.5], [9.5, 9.5, 10.2], [10.2, 10.1, 10.4], volumes=[5, None, 7]),
        today=TODAY,
    )
    assert counts["widened"] == 2 and counts["volume_missing"] == 1
    assert list(frame["high"]) == pytest.approx([10.5, 10.1, 10.5]) and list(frame["low"]) == pytest.approx([9.5, 9.5, 10.0])
    assert list(frame["volume"]) == [5.0, 0.0, 7.0]


# --- the two periods ------------------------------------------------------------------------


def test_the_test_period_is_given_the_bars_before_the_held_back_date_and_nothing_else() -> None:
    days = _sessions("2021-06-01", 800)  # runs to mid-2024
    assert days[-1] > HELD_BACK_FROM
    closes = list(100.0 + np.cumsum(np.sin(np.arange(800) / 7.0)))
    plan = {index: ("buy", closes[index] * 0.97, closes[index] * 1.04, None) for index in range(250, 800, 9)}
    whole = _frame(days, closes)
    poisoned = whole.copy()
    later = poisoned["date"] >= HELD_BACK_FROM
    poisoned.loc[later, ["open", "high", "low", "close"]] = 1e9
    data, first = period_frame(whole, TEST)
    assert first == WARMUP_BARS and data["date"].max() < HELD_BACK_FROM and len(data) == int((~later).sum())
    trades = _run(whole, plan)
    assert trades and trades == _run(poisoned, plan) == _run(whole.loc[~later], plan)
    assert max(trade["entry"] for trade in trades) < HELD_BACK_FROM.isoformat()


def test_a_stock_with_under_500_bars_before_the_held_back_date_has_no_test_period_run() -> None:
    days = _sessions("2022-01-03", 700)
    before = sum(day < HELD_BACK_FROM for day in days)
    assert before < 500
    frame = _frame(days, [50.0] * 700)
    assert period_frame(frame, TEST) is None and _run(frame, {300: ("buy", 49.0, 52.0, None)}) is None
    longer = _frame(_sessions("2021-12-01", 800), [50.0] * 800)
    assert sum(day < HELD_BACK_FROM for day in longer["date"]) >= 500 and period_frame(longer, TEST) is not None


def test_the_first_250_bars_are_warm_up_and_are_not_traded() -> None:
    days, closes = _flat(600)
    frame = _frame(days, closes)
    plan = {
        100: ("buy", 95.0, 110.0, {"max_hold_bars": 2}),
        249: ("buy", 95.0, 110.0, {"max_hold_bars": 2}),
        250: ("buy", 95.0, 110.0, {"max_hold_bars": 2}),
    }
    trades = _run(frame, plan)
    assert [trade["entry"] for trade in trades] == [days[251].isoformat()]  # the signal on bar 250 fills on 251


def test_the_held_back_period_trades_from_its_date_with_the_earlier_bars_as_warm_up() -> None:
    days = _sessions("2021-06-01", 900)
    frame = _frame(days, [80.0] * 900)
    first = next(index for index, day in enumerate(days) if day >= HELD_BACK_FROM)
    data, start = period_frame(frame, HELD_BACK)
    assert start == first and len(data) == 900
    plan = {first - 1: ("buy", 78.0, 84.0, {"max_hold_bars": 1}), first: ("buy", 78.0, 84.0, {"max_hold_bars": 1})}
    trades = _run(frame, plan, HELD_BACK)
    assert [trade["entry"] for trade in trades] == [days[first + 1].isoformat()]


def test_a_stock_listed_late_starts_its_held_back_period_at_its_251st_bar() -> None:
    days = _sessions("2023-06-01", 700)
    frame = _frame(days, [80.0] * 700)
    assert days[WARMUP_BARS] > HELD_BACK_FROM and period_frame(frame, HELD_BACK)[1] == WARMUP_BARS
    assert period_frame(_frame(_sessions("2020-01-02", 600), [80.0] * 600), HELD_BACK) is None  # ends before it
    short = _frame(_sessions("2026-06-01", 100), [80.0] * 100)
    assert period_frame(short, HELD_BACK) is None  # no 251st bar
    with pytest.raises(ValueError, match="unknown period"):
        period_frame(frame, "later")


# --- a trade's result, its sessions and its excess ------------------------------------------


def test_a_result_in_r_is_its_dollars_over_one_percent_of_the_account_before_it() -> None:
    days = _sessions("2010-01-04", 600)
    closes = [100.0] * 600
    for index in range(301, 600):
        closes[index] = 104.0  # the first trade's target is reached, the second trade loses
    for index in range(341, 600):
        closes[index] = 99.0
    frame = _frame(days, closes)
    plan = {299: ("buy", 97.0, 103.0, None), 339: ("buy", 100.0, 110.0, None)}
    trades = _run(frame, plan)
    engine = BacktestEngine(config=wide.engine_config()).run(
        symbol="MADE", strategy=Scripted(plan), file_path="x",
        data=frame[["timestamp", "open", "high", "low", "close", "volume"]], trade_window_start=frame["timestamp"].iloc[250],
    )
    first, second = engine.trades
    assert len(trades) == 2 and first["pnl_usd"] > 0 > second["pnl_usd"]
    assert trades[0]["r"] == pytest.approx(first["pnl_usd"] / 100.0)
    assert trades[1]["r"] == pytest.approx(second["pnl_usd"] / ((10_000.0 + first["pnl_usd"]) / 100.0))
    assert trades[1]["r"] != pytest.approx(second["pnl_usd"] / 100.0)
    assert trades[0]["financing_r"] == pytest.approx(first["financing_usd"] / 100.0) and trades[0]["financing_r"] > 0


def test_sessions_held_are_open_to_open_plus_the_part_of_the_exit_bar() -> None:
    days, closes = _flat(600)
    closes = list(closes)
    lows = None
    frame = _frame(days, closes)
    # time limit: in at bar 301's open, out at bar 304's open
    assert [(t["reason"], t["sessions"]) for t in _run(frame, {300: ("buy", 95.0, 110.0, {"max_hold_bars": 3})})] == [("time_stop", 3.0)]
    # the strategy's own exit: the sell on bar 305 fills at bar 306's open
    assert [(t["reason"], t["sessions"]) for t in _run(frame, {300: ("buy", 95.0, 110.0, None), 305: ("sell",)})] == [("strategy_exit", 5.0)]
    # still open at the last test bar: closed at that close
    last = _run(frame, {300: ("buy", 95.0, 110.0, None)})
    assert [(t["reason"], t["sessions"]) for t in last] == [("end_of_data", float(599 - 301 + 1))]
    # a stop inside bar 303 and a target inside bar 302: half a session more
    lows = [100.0] * 600
    lows[303] = 90.0
    stopped = _run(_frame(days, closes, lows=lows), {300: ("buy", 95.0, 110.0, None)})
    assert [(t["reason"], t["sessions"]) for t in stopped] == [("stop_loss", 2.5)]
    highs = [100.0] * 600
    highs[302] = 120.0
    target = _run(_frame(days, closes, highs=highs), {300: ("buy", 95.0, 110.0, None)})
    assert [(t["reason"], t["sessions"]) for t in target] == [("take_profit", 1.5)]
    # stopped inside its own entry bar
    lows = [100.0] * 600
    lows[301] = 90.0
    same = _run(_frame(days, closes, lows=lows), {300: ("buy", 95.0, 110.0, None)})
    assert [(t["reason"], t["sessions"]) for t in same] == [("stop_loss", 0.5)]


def test_the_excess_takes_out_the_stocks_own_drift_so_no_skill_leaves_minus_the_costs() -> None:
    """On a stock that rises by the same share every session, a trade held open to open earns
    exactly the drift before costs: its excess is its costs, and nothing else."""

    growth = 0.001
    days = _sessions("2010-01-04", 600)
    closes = [50.0 * (1.0 + growth) ** index for index in range(600)]
    frame = _frame(days, closes)
    plan = {300: ("buy", closes[300] * 0.9, closes[300] * 1.5, {"max_hold_bars": 5})}
    (trade,) = _run(frame, plan)
    engine = BacktestEngine(config=wide.engine_config()).run(
        symbol="MADE", strategy=Scripted(plan), file_path="x",
        data=frame[["timestamp", "open", "high", "low", "close", "volume"]], trade_window_start=frame["timestamp"].iloc[250],
    )
    (record,) = engine.trades
    costs = sum(record[name] for name in ("spread_usd", "financing_usd", "commission_usd", "slippage_usd", "regulatory_usd", "fx_usd"))
    assert trade["sessions"] == 5.0 and record["pnl_usd"] > 0 and costs > 2.0
    assert trade["excess_r"] * 100.0 == pytest.approx(-costs, rel=0.01)
    drift_usd = record["notional_usd"] * ((1.0 + growth) ** 5 - 1.0)
    assert trade["excess_r"] == pytest.approx((record["pnl_usd"] - drift_usd) / 100.0)
    assert trade["r"] == pytest.approx(record["pnl_usd"] / 100.0) and trade["r"] > trade["excess_r"]


def test_the_drift_is_the_mean_daily_return_over_the_traded_bars_only() -> None:
    """Warm-up bars that rose do not count: over traded bars that are flat the drift is zero."""

    days = _sessions("2010-01-04", 600)
    closes = [50.0 * 1.002 ** min(index, 249) for index in range(600)]  # rises in warm-up, flat after
    plan = {300: ("buy", closes[300] * 0.9, closes[300] * 1.5, {"max_hold_bars": 5})}
    (trade,) = _run(_frame(days, closes), plan)
    assert trade["excess_r"] == pytest.approx(trade["r"]) and trade["r"] < 0  # flat: costs only
    rising = [50.0 * 1.002 ** max(index - 249, 0) for index in range(600)]  # flat in warm-up, rises after
    (trade,) = _run(_frame(days, rising), {300: ("buy", rising[300] * 0.9, rising[300] * 1.5, {"max_hold_bars": 5})})
    assert trade["r"] > 0 > trade["excess_r"]


def test_a_trade_is_filed_under_the_quarter_of_its_entry_bar() -> None:
    days = _sessions("2010-01-04", 600)
    frame = _frame(days, [100.0] * 600)
    wanted = {}
    for label, target in (("2011Q1", date(2011, 3, 31)), ("2011Q2", date(2011, 4, 1)), ("2011Q4", date(2011, 12, 30))):
        fill = days.index(target)
        (trade,) = _run(frame, {fill - 1: ("buy", 95.0, 110.0, {"max_hold_bars": 1})})
        wanted[label] = (trade["quarter"], trade["entry"])
    assert wanted == {
        "2011Q1": ("2011Q1", "2011-03-31"), "2011Q2": ("2011Q2", "2011-04-01"), "2011Q4": ("2011Q4", "2011-12-30"),
    }
    assert trade["symbol"] == "MADE" and trade["key"] == "scripted"


def test_a_key_needs_settings_to_be_built_and_runs_on_real_strategy_code(tmp_path) -> None:
    days = _sessions("2010-01-04", 700)
    rng = np.random.default_rng(3)
    closes = list(60.0 * np.exp(np.cumsum(rng.normal(0.0005, 0.02, 700))))
    opens = [closes[0], *closes[:-1]]
    frame = _frame(days, closes, highs=[max(o, c) * 1.01 for o, c in zip(opens, closes, strict=True)],
                   lows=[min(o, c) * 0.99 for o, c in zip(opens, closes, strict=True)])
    with pytest.raises(ValueError, match="settings"):
        run_stock(frame, "ma_crossover", TEST, symbol="MADE")
    trades = run_stock(frame, "ma_crossover", TEST, symbol="MADE", settings=make_settings(tmp_path))
    assert trades and {trade["key"] for trade in trades} == {"ma_crossover"}
    assert min(trade["entry"] for trade in trades) > days[WARMUP_BARS].isoformat()
    assert all(math.isfinite(trade["r"]) and math.isfinite(trade["excess_r"]) for trade in trades)


# --- a key's figures and its mark -----------------------------------------------------------


def _trades(values, quarters, excess=None, symbol="A") -> list[dict]:
    excess = values if excess is None else excess
    return [
        {"symbol": symbol, "key": "k", "entry": "2010-01-05", "quarter": quarter, "reason": "stop_loss",
         "sessions": 2.0, "r": float(value), "excess_r": float(extra), "financing_r": 0.01}
        for value, quarter, extra in zip(values, quarters, excess, strict=True)
    ]


def test_the_error_range_is_cluster_robust_over_the_quarter_of_the_entry() -> None:
    values = [1.0, 0.5, -1.0, 2.0, -0.5, 0.25, 1.5]
    quarters = ["2010Q1", "2010Q1", "2010Q2", "2010Q2", "2010Q2", "2010Q3", "2010Q3"]
    figures = key_figures(_trades(values, quarters), period=TEST)
    mean = sum(values) / 7
    sums = [(1.0 - mean) + (0.5 - mean), (-1.0 - mean) + (2.0 - mean) + (-0.5 - mean), (0.25 - mean) + (1.5 - mean)]
    error = math.sqrt((3 / 2) * sum(total**2 for total in sums)) / 7
    assert figures["mean_r"] == round(mean, 4) and figures["se_r"] == round(error, 4)
    assert figures["r_range_family"] == [round(mean - 3.0 * error, 4), round(mean + 3.0 * error, 4)]
    assert figures["r_range95"] == [round(mean - 1.96 * error, 4), round(mean + 1.96 * error, 4)]
    assert (figures["trades"], figures["quarters"], figures["stocks"]) == (7, 3, 1)
    assert figures["share_gaining"] == round(5 / 7, 3) and figures["mean_sessions"] == 2.0
    # trades that move together inside a quarter widen the range: the same values, one a quarter
    alone = key_figures(_trades(values, [f"20{index}Q1" for index in range(10, 17)]), period=TEST)
    together = key_figures(_trades([1.0] * 4 + [-1.0] * 4, ["2010Q1"] * 4 + ["2010Q2"] * 4), period=TEST)
    spread = key_figures(_trades([1.0, -1.0] * 4, ["2010Q1"] * 4 + ["2010Q2"] * 4), period=TEST)
    assert alone["se_r"] != figures["se_r"] and together["se_r"] > spread["se_r"] == 0.0


def test_one_quarter_alone_gives_no_error_range_and_no_pass() -> None:
    figures = key_figures(_trades([1.0] * 300, ["2010Q1"] * 300), period=TEST)
    assert figures["se_r"] is None and figures["r_range_family"] is None
    assert figures["mark"] == {"enough_trades": True, "mean_at_least_floor": True, "excess_clear_of_zero": False, "passed": False}
    assert figures["clearly_losing"] is False
    assert key_figures([], period=TEST) == {"trades": 0, "mark": {"passed": False}}


def _spread(mean: float, count: int = 400, width: float = 0.5) -> tuple[list[float], list[str]]:
    """``count`` results around ``mean`` over 40 quarters, each quarter's results summing to
    its share of the mean, so the standard error is 0 and the mean decides alone."""

    values = [mean + width * (1 if index % 2 else -1) for index in range(count)]
    quarters = [f"{2006 + (index // 10) // 4}Q{(index // 10) % 4 + 1}" for index in range(count)]
    return values, quarters


def test_the_test_period_mark_has_three_parts_and_reads_the_unrounded_figures() -> None:
    values, quarters = _spread(0.2)
    passing = key_figures(_trades(values, quarters), period=TEST)
    assert passing["mark"] == {"enough_trades": True, "mean_at_least_floor": True, "excess_clear_of_zero": True, "passed": True}
    # 199 trades are not enough, 200 are
    assert key_figures(_trades(values[:199] , quarters[:199]), period=TEST)["mark"]["enough_trades"] is False
    assert key_figures(_trades(values[:200], quarters[:200]), period=TEST)["mark"]["enough_trades"] is True
    # a mean a hair under +0.03R is shown as 0.03 and still does not meet the floor
    under = key_figures(_trades(*_spread(0.02996)), period=TEST)
    assert under["mean_r"] == 0.03 and under["mark"]["mean_at_least_floor"] is False and under["mark"]["passed"] is False
    assert key_figures(_trades(*_spread(0.03004)), period=TEST)["mark"]["mean_at_least_floor"] is True
    # the excess, not the result, must clear zero by the family's three standard errors
    values, quarters = _spread(0.2)
    no_excess = key_figures(_trades(values, quarters, excess=[value - 0.2 for value in values]), period=TEST)
    assert no_excess["mark"] == {"enough_trades": True, "mean_at_least_floor": True, "excess_clear_of_zero": False, "passed": False}


def test_the_family_asks_for_three_standard_errors_not_two() -> None:
    """Quarter sums alternate, so the standard error is known: an excess of 2.5 standard errors
    clears a 1.96 range and not the family's."""

    count, groups = 400, 40
    quarters = [f"{2006 + (index // 10) // 4}Q{(index // 10) % 4 + 1}" for index in range(count)]
    swing = [(0.3 if (index // 10) % 2 else -0.3) for index in range(count)]
    error = math.sqrt((groups / (groups - 1)) * groups * (10 * 0.3) ** 2) / count
    for multiple, expected in ((2.5, False), (3.5, True)):
        values = [multiple * error + move for move in swing]
        figures = key_figures(_trades([value + 1.0 for value in values], quarters, excess=values), period=TEST)
        assert figures["se_excess_r"] == round(error, 4)
        assert figures["mark"]["excess_clear_of_zero"] is expected
        assert figures["excess_r_range95"][0] > 0  # either would pass a key read alone


def test_clearly_losing_is_the_whole_family_range_of_the_result_below_zero() -> None:
    count, groups = 400, 40
    quarters = [f"{2006 + (index // 10) // 4}Q{(index // 10) % 4 + 1}" for index in range(count)]
    swing = [(0.3 if (index // 10) % 2 else -0.3) for index in range(count)]
    error = math.sqrt((groups / (groups - 1)) * groups * (10 * 0.3) ** 2) / count
    assert key_figures(_trades([-3.5 * error + move for move in swing], quarters), period=TEST)["clearly_losing"] is True
    assert key_figures(_trades([-2.5 * error + move for move in swing], quarters), period=TEST)["clearly_losing"] is False
    assert key_figures(_trades([3.5 * error + move for move in swing], quarters), period=TEST)["clearly_losing"] is False


def test_the_held_back_mark_is_the_result_and_the_excess_above_zero() -> None:
    quarters = ["2024Q1", "2024Q2"]
    assert key_figures(_trades([0.2, 0.1], quarters, excess=[0.05, 0.01]), period=HELD_BACK)["mark"] == {
        "mean_positive": True, "excess_positive": True, "passed": True,
    }
    assert key_figures(_trades([0.2, 0.1], quarters, excess=[0.05, -0.06]), period=HELD_BACK)["mark"]["passed"] is False
    assert key_figures(_trades([-0.2, 0.1], quarters, excess=[0.05, 0.06]), period=HELD_BACK)["mark"]["passed"] is False
    assert "clearly_losing" not in key_figures(_trades([-0.2, 0.1], quarters), period=HELD_BACK)


def test_a_key_passes_only_when_it_met_the_test_mark_and_meets_the_held_back_one() -> None:
    good, quarters = _spread(0.2)
    poor, _ = _spread(-0.2)
    held = (["2024Q1", "2024Q2"], [0.3, 0.1])
    test = {KEYS[0]: _trades(good, quarters), KEYS[1]: _trades(good, quarters), KEYS[2]: _trades(poor, quarters)}
    before = study(test)
    assert before["met_test_mark"] == [KEYS[0], KEYS[1]] and before["clearly_losing"] == [KEYS[2]]
    assert "passed" not in before and "passed_keys" not in before and HELD_BACK not in before["keys"][KEYS[0]]
    assert set(before["keys"]) == set(KEYS) and before["keys"][KEYS[5]][TEST] == {"trades": 0, "mark": {"passed": False}}
    after = study(
        test,
        {
            KEYS[0]: _trades(held[1], held[0]),
            KEYS[1]: _trades([-0.3, 0.1], held[0]),  # met the test mark, loses when held back
            KEYS[2]: _trades(held[1], held[0]),  # gains when held back, never met the test mark
        },
    )
    assert after["passed_keys"] == [KEYS[0]] and after["passed"] is True
    assert after["keys"][KEYS[2]][HELD_BACK]["mark"]["passed"] is True and after["keys"][KEYS[2]]["passed"] is False
    none = study(test, {KEYS[0]: _trades([-0.3, 0.1], held[0])})
    assert none["passed"] is False and none["passed_keys"] == []
    assert after["rule"] == {
        "keys": 17, "z": 3.0, "min_trades": 200, "min_mean_r": 0.03, "held_back_from": "2023-12-01", "warmup_bars": 250,
    }


# --- kept away from the bot -----------------------------------------------------------------


def test_nothing_the_bot_runs_imports_the_study() -> None:
    users = [
        path.relative_to(ROOT).as_posix()
        for folder in ("app", "scripts")
        for path in (ROOT / folder).rglob("*.py")
        if "wide_universe" in path.read_text() and path.name != "wide_universe.py"
    ]
    assert users == ["scripts/research_wide_universe.py"]


def test_the_study_reads_only_the_engine_the_strategies_and_the_stock_list() -> None:
    tree = ast.parse((ROOT / "app/research/wide_universe.py").read_text())
    modules = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    modules |= {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    assert {module for module in modules if module.startswith("app")} == {
        "app.backtesting.cost_model", "app.backtesting.engine", "app.backtesting.metrics",
        "app.backtesting.strategy_selection", "app.strategies", "app.universe.us_stocks",
    }


# --- the runner -----------------------------------------------------------------------------


def _runner():
    spec = importlib.util.spec_from_file_location("research_wide_universe", ROOT / "scripts/research_wide_universe.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_runner_reads_the_held_back_period_only_when_told_the_test_period_is_logged(tmp_path, monkeypatch, capsys) -> None:
    runner = _runner()
    called: list = []
    monkeypatch.setattr(runner, "run", lambda *args: called.append(("run", args)) or 0)
    monkeypatch.setattr(runner, "report", lambda *args: called.append(("report", args)) or 0)
    for extra in (["run", "--period", "held_back"], ["report", "--held-back"]):
        monkeypatch.setattr("sys.argv", ["x", *extra, "--dir", str(tmp_path)])
        assert runner.main() == 2
    assert called == [] and "only after the test-period figures" in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", ["x", "run", "--period", "held_back", "--dir", str(tmp_path), "--test-period-logged"])
    assert runner.main() == 0 and called[0][0] == "run"
    monkeypatch.setattr("sys.argv", ["x", "report", "--dir", str(tmp_path)])
    assert runner.main() == 0 and called[1] == ("report", (tmp_path, "outside", False))


def test_the_fetch_keeps_each_answer_once_stops_after_three_failures_and_gives_up_after_three_tries(tmp_path, monkeypatch) -> None:
    runner = _runner()
    monkeypatch.setattr(runner, "GROUPS", {"outside": lambda: ["AA", "BB", "CC", "DD", "EE"], "own": lambda: ["FF"]})
    monkeypatch.setattr(runner.time, "sleep", lambda seconds: None)
    asked: list[str] = []
    good = json.dumps(_payload([date(2010, 1, 4)], [1], [1], [1], [1])).encode()

    class Answer:
        def __init__(self, body):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return self.body

    def urlopen(request, timeout):
        symbol = request.full_url.split("/chart/")[1].split("?")[0]
        asked.append(symbol)
        if symbol == "AA":
            return Answer(good)
        if symbol == "FF":
            return Answer(b'{"chart": {"result": null}}')
        raise TimeoutError("refused")

    monkeypatch.setattr(runner.urllib.request, "urlopen", urlopen)
    runner.fetch(tmp_path)
    assert asked == ["AA", "BB", "CC", "DD"]  # three failures in a row stop the gathering
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert list(manifest["files"]) == ["AA"] and (tmp_path / "raw/AA.json").read_bytes() == good
    import hashlib

    assert manifest["files"]["AA"] == {"sha256": hashlib.sha256(good).hexdigest(), "bytes": len(good)}
    for _ in range(3):
        runner.fetch(tmp_path)
    # the stocks not tried yet are reached once the failed ones have had their three tries
    assert json.loads((tmp_path / "tries.json").read_text()) == {"AA": 1, "BB": 3, "CC": 3, "DD": 3, "EE": 1, "FF": 1}
    for _ in range(4):
        runner.fetch(tmp_path)
    # AA is never asked again; no stock is tried more than three times; an answer without a result is a failure
    assert asked.count("AA") == 1 and all(asked.count(symbol) <= 3 for symbol in set(asked))
    assert json.loads((tmp_path / "tries.json").read_text()) == {"AA": 1, "BB": 3, "CC": 3, "DD": 3, "EE": 3, "FF": 3}
    assert "FF" in asked and list(json.loads((tmp_path / "manifest.json").read_text())["files"]) == ["AA"]
    assert "period1=1104710400" in runner.CHART_URL.format(symbol="X", start=1104710400, end=1)


def test_the_runner_writes_one_file_a_stock_and_pools_them(tmp_path, monkeypatch, capsys) -> None:
    runner = _runner()
    days = _sessions("2019-01-02", 1300)
    rng = np.random.default_rng(11)
    closes = list(40.0 * np.exp(np.cumsum(rng.normal(0.0004, 0.02, 1300))))
    opens = [closes[0], *closes[:-1]]
    payload = _payload(days, opens, [max(o, c) * 1.01 for o, c in zip(opens, closes, strict=True)],
                       [min(o, c) * 0.99 for o, c in zip(opens, closes, strict=True)], closes)
    (tmp_path / "raw").mkdir()
    (tmp_path / "raw/AA.json").write_text(json.dumps(payload))
    (tmp_path / "raw/BB.json").write_text(json.dumps(_payload([date(2010, 1, 9)], [1], [1], [1], [1])))  # a weekend bar
    (tmp_path / "raw/CC.json").write_text(json.dumps(_payload(_sessions("2023-01-03", 300), [5] * 300, [5] * 300, [5] * 300, [5] * 300)))
    (tmp_path / "manifest.json").write_text(json.dumps({"gathered_on": "2026-12-12", "files": {"AA": {}, "BB": {}, "CC": {}}}))
    monkeypatch.setattr(runner, "GROUPS", {"outside": lambda: ["AA", "BB", "CC", "DD"], "own": lambda: []})
    monkeypatch.setattr(runner.study_module, "KEYS", ("ma_crossover", "momentum_breakout"))
    for symbol in ("AA", "BB", "CC"):
        runner._one_stock(str(tmp_path), symbol, TEST, "2026-12-12")
    one = json.loads((tmp_path / "test/AA.json").read_text())
    assert set(one["trades"]) == {"ma_crossover", "momentum_breakout"} and one["no_run"] == [] and one["counts"]["bars"] == 1300
    assert max(trade["entry"] for trade in one["trades"]["ma_crossover"]) < "2023-12-01"
    assert "weekend" in json.loads((tmp_path / "test/BB.json").read_text())["left_out"]
    assert json.loads((tmp_path / "test/CC.json").read_text())["no_run"] == ["ma_crossover", "momentum_breakout"]
    runner.report(tmp_path, "outside", False)
    saved = json.loads((tmp_path / "report_outside.json").read_text())
    note = saved["notes"]["test"]
    assert saved["notes"]["not_fetched"] == ["DD"] and note["stocks_run"] == 1 and note["no_run"] == ["CC"]
    assert list(note["left_out"]) == ["BB"] and note["not_run_yet"] == [] and note["bars"] == 1300
    assert saved["study"]["keys"]["ma_crossover"]["test"]["trades"] == len(one["trades"]["ma_crossover"])
    assert "passed" not in saved["study"] and "HELD_BACK" not in capsys.readouterr().out
    # a second run does nothing for stocks that have a file
    monkeypatch.setattr(runner, "_one_stock", lambda *args: pytest.fail("ran a stock twice"))
    assert runner.run(tmp_path, TEST, "outside", 1, 60.0) == 0
