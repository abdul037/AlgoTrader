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
    """Buys or sells on the bars its plan names by their place in ``days``:
    ``{index: ("buy", stop, target, metadata)}`` or ``{index: ("sell",)}``. It finds the bar by
    its stamp, so it works whether it is shown every bar so far or the last 400."""

    name = "scripted"
    required_bars = 1

    def __init__(self, plan: dict[int, tuple], days: list[date]) -> None:
        self.plan = plan
        self.index_of = {pd.Timestamp(day, tz=wide.NEW_YORK).tz_convert("UTC"): index for index, day in enumerate(days)}

    def generate_signal(self, data: pd.DataFrame, symbol: str) -> Signal | None:
        step = self.plan.get(self.index_of[data["timestamp"].iloc[-1]])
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
    return run_stock(
        frame, "scripted", period, symbol="MADE", strategy_factory=lambda: Scripted(plan, list(frame["date"]))
    )


def _flat(count: int = 600, start: str = "2010-01-04", price: float = 100.0) -> tuple[list[date], list[float]]:
    return _sessions(start, count), [price] * count


# --- the rules fixed before the test --------------------------------------------------------


def test_the_rules_are_the_ones_fixed_before_the_test() -> None:
    assert [date(2005, 1, 3), date(2023, 12, 1)] == [wide.FIRST_BAR, wide.HELD_BACK_FROM]
    assert (wide.WARMUP_BARS, wide.MIN_TEST_BARS, wide.MAX_MISSING_SHARE) == (250, 500, 0.01)
    assert (wide.START_CASH, wide.RISK_PCT) == (10_000.0, 1.0)
    assert (wide.MIN_TRADES, wide.MIN_QUARTERS, wide.MIN_MEAN_R, wide.Z) == (200, 20, 0.03, 3.0)
    assert (wide.LIVE_BARS, wide.MAX_SESSION_MOVE) == (400, 10.0)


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
    assert list(frame["date"]) == days
    assert counts == {"bars": 3, "missing": 0, "widened": 0, "bad_prints": 0, "volume_missing": 0}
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
        symbol="MADE", strategy=Scripted(plan, days), file_path="x",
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
        symbol="MADE", strategy=Scripted(plan, days), file_path="x",
        data=frame[["timestamp", "open", "high", "low", "close", "volume"]], trade_window_start=frame["timestamp"].iloc[250],
    )
    (record,) = engine.trades
    costs = sum(record[name] for name in ("spread_usd", "financing_usd", "commission_usd", "slippage_usd", "regulatory_usd", "fx_usd"))
    assert trade["sessions"] == 5.0 and record["pnl_usd"] > 0 and costs > 2.0
    assert trade["excess_r"] * 100.0 == pytest.approx(-costs, rel=0.01)
    # the end value discounted by the drift over the sessions held, less the position's size
    discounted = (record["notional_usd"] + record["pnl_usd"]) / (1.0 + growth) ** 5 - record["notional_usd"]
    assert trade["excess_r"] == pytest.approx(discounted / 100.0)
    subtracted = record["pnl_usd"] - record["notional_usd"] * ((1.0 + growth) ** 5 - 1.0)
    assert trade["excess_r"] != pytest.approx(subtracted / 100.0, rel=1e-6)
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
    assert figures["mark"] == {
        "enough_trades": True, "enough_quarters": False, "mean_at_least_floor": True, "excess_clear_of_zero": False,
        "passed": False,
    }
    assert figures["clearly_losing"] is False
    assert key_figures([], period=TEST) == {"trades": 0, "mark": {"passed": False}}
    assert key_figures([], period=TEST, judged=False) == {"trades": 0}


def _spread(mean: float, count: int = 400, width: float = 0.5) -> tuple[list[float], list[str]]:
    """``count`` results around ``mean`` over 40 quarters, each quarter's results summing to
    its share of the mean, so the standard error is 0 and the mean decides alone."""

    values = [mean + width * (1 if index % 2 else -1) for index in range(count)]
    quarters = [f"{2006 + (index // 10) // 4}Q{(index // 10) % 4 + 1}" for index in range(count)]
    return values, quarters


def test_the_test_period_mark_has_three_parts_and_reads_the_unrounded_figures() -> None:
    values, quarters = _spread(0.2)
    passing = key_figures(_trades(values, quarters), period=TEST)
    assert passing["mark"] == {
        "enough_trades": True, "enough_quarters": True, "mean_at_least_floor": True, "excess_clear_of_zero": True,
        "passed": True,
    }
    # the same trades in 19 quarters are too few quarters, in 20 enough
    for groups, expected in ((19, False), (20, True)):
        packed = [f"{2006 + (index % groups) // 4}Q{(index % groups) % 4 + 1}" for index in range(400)]
        mark = key_figures(_trades(values, packed), period=TEST)["mark"]
        assert mark["enough_quarters"] is expected and (expected or mark["passed"] is False)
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
    assert no_excess["mark"] == {
        "enough_trades": True, "enough_quarters": True, "mean_at_least_floor": True, "excess_clear_of_zero": False,
        "passed": False,
    }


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
        "keys": 17, "z": 3.0, "min_trades": 200, "min_quarters": 20, "min_mean_r": 0.03,
        "held_back_from": "2023-12-01", "warmup_bars": 250, "live_bars": 400,
    }
    assert after["judged"] is True
    # the bot's own stocks, or an unfinished run: the figures with no mark and no pass anywhere
    bare = study(test, {KEYS[0]: _trades(held[1], held[0])}, judged=False)
    assert bare["judged"] is False and not {"met_test_mark", "clearly_losing", "passed", "passed_keys"} & set(bare)
    for entry in bare["keys"].values():
        assert "passed" not in entry and all("mark" not in entry[period] and "clearly_losing" not in entry[period] for period in (TEST, HELD_BACK))
    assert bare["keys"][KEYS[0]][TEST]["mean_r"] == after["keys"][KEYS[0]][TEST]["mean_r"]


# --- kept away from the bot -----------------------------------------------------------------


def test_nothing_the_bot_runs_imports_the_study() -> None:
    def users(module: str) -> set[str]:
        return {
            path.relative_to(ROOT).as_posix()
            for folder in ("app", "scripts")
            for path in (ROOT / folder).rglob("*.py")
            if module in path.read_text() and path.name != f"{module}.py"
        }

    # Candidate 12 reads the same stock list through the same loader; nothing else uses it either.
    candidate_12 = {"app/research/weekly_losers.py", "scripts/research_weekly_losers.py"}
    # So does the test of the real-money trial's own trades.
    trial_trades = {"app/research/trial_trades.py", "scripts/research_trial_trades.py"}
    assert users("wide_universe") == {"scripts/research_wide_universe.py", *candidate_12, *trial_trades}
    assert users("trial_trades") == {"scripts/research_trial_trades.py"}
    assert users("weekly_losers") == {"scripts/research_weekly_losers.py"}


def test_the_study_reads_only_the_engine_the_strategies_and_the_stock_list() -> None:
    tree = ast.parse((ROOT / "app/research/wide_universe.py").read_text())
    modules = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    modules |= {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    assert {module for module in modules if module.startswith("app")} == {
        "app.backtesting.cost_model", "app.backtesting.engine", "app.backtesting.metrics",
        "app.backtesting.strategy_selection", "app.indicators", "app.strategies", "app.universe.us_stocks",
    }


# --- what a strategy is shown ---------------------------------------------------------------


class Tail:
    """A strategy shown only the last ``bars`` bars: what the study's shared pass must equal."""

    required_bars = 1

    def __init__(self, inner, bars: int) -> None:
        self.inner, self.bars, self.name = inner, bars, inner.name

    def generate_signal(self, data: pd.DataFrame, symbol: str):
        return self.inner.generate_signal(data.iloc[-self.bars:].reset_index(drop=True), symbol)


def _walk(count: int, start: str, seed: int = 3) -> tuple[list[date], pd.DataFrame]:
    days = _sessions(start, count)
    rng = np.random.default_rng(seed)
    closes = list(60.0 * np.exp(np.cumsum(rng.normal(0.0005, 0.02, count))))
    opens = [closes[0], *closes[:-1]]
    frame = _frame(days, closes, highs=[max(o, c) * 1.01 for o, c in zip(opens, closes, strict=True)],
                   lows=[min(o, c) * 0.99 for o, c in zip(opens, closes, strict=True)])
    return days, frame


def test_the_live_scan_shows_a_daily_strategy_400_bars() -> None:
    from app.screener.service_backtests import bars_for_timeframe

    assert bars_for_timeframe("1d") == wide.LIVE_BARS == 400


def test_a_strategy_is_shown_the_last_400_bars_on_every_traded_bar() -> None:
    days, frame = _walk(700, "2019-01-02")
    seen: list[pd.DataFrame] = []

    class Seeing:
        name = "seeing"
        required_bars = 1

        def generate_signal(self, data: pd.DataFrame, symbol: str) -> None:
            seen.append(data)

    assert run_stock(frame, "seeing", TEST, symbol="MADE", strategy_factory=Seeing) == []
    data, first = period_frame(frame, TEST)
    assert len(seen) == len(data) - first and [len(view) for view in seen[:150]] == list(range(251, 401))
    assert all(len(view) == 400 for view in seen[150:]) and all(list(view.index) == list(range(len(view))) for view in seen)
    assert list(seen[0]["timestamp"]) == list(data["timestamp"].iloc[:251])
    last = seen[-1]
    for column in wide.BAR_COLUMNS:
        assert list(last[column]) == list(data[column].iloc[-400:]), column
    assert list(last.columns) == wide.BAR_COLUMNS and (last["high"] > last["close"]).all()
    # a strategy that spoils the frame it is shown does not spoil the next one's
    spoiled: list[float] = []

    class Spoiling(Seeing):
        def generate_signal(self, data: pd.DataFrame, symbol: str) -> None:
            spoiled.append(float(data["close"].iloc[-1]))
            data["close"] = 0.0

    out = wide.run_keys(frame, TEST, symbol="MADE", strategies={"a": Spoiling(), "b": Spoiling()})
    assert out["errors"] == {} and 0.0 not in spoiled and spoiled[0::2] == spoiled[1::2]


def test_the_shared_pass_makes_the_signals_each_strategy_makes_alone_from_its_400_bars(tmp_path) -> None:
    """All 17 keys, real strategy code: the signals of the shared pass (one set of indicators a
    bar, through the repository's cache) equal each strategy's own answer to the same 400 bars."""

    settings = make_settings(tmp_path)
    _, frame = _walk(520, "2020-01-02", seed=5)
    data, _ = period_frame(frame, TEST)
    first = len(data) - 40
    strategies = {key: wide.strategy_for(key, settings) for key in KEYS}
    signals, errors = wide.signals_for(data, first, strategies, symbol="MADE")
    assert errors == {} and set(signals) == set(KEYS)

    def shape(signal) -> tuple:
        return (signal.action.value, signal.price, signal.stop_loss, signal.take_profit, signal.metadata.get("max_hold_bars"))

    made = 0
    for key in KEYS:
        alone = wide.strategy_for(key, settings)
        for index in range(first, len(data)):
            view = data[wide.BAR_COLUMNS].iloc[index + 1 - 400: index + 1].reset_index(drop=True)
            signal = alone.generate_signal(view, "MADE")
            assert (signal is None) == (index not in signals[key]), (key, index)
            if signal is not None:
                made += 1
                assert shape(signal) == shape(signals[key][index]), (key, index)
    assert made > 20


def test_replaying_the_signals_gives_the_trades_of_the_engine_asking_bar_by_bar(tmp_path) -> None:
    settings = make_settings(tmp_path)
    days, frame = _walk(900, "2019-06-03", seed=9)
    data, first = period_frame(frame, TEST)
    for key in ("ma_crossover", "trend_following", "connors_rsi2_reversion"):
        direct = BacktestEngine(config=wide.engine_config()).run(
            symbol="MADE", strategy=Tail(wide.strategy_for(key, settings), 400), file_path="x",
            data=data[wide.BAR_COLUMNS], trade_window_start=data["timestamp"].iloc[first],
        ).trades
        trades = run_stock(frame, key, TEST, symbol="MADE", settings=settings)
        assert len(trades) == len(direct) > 5
        cash = 10_000.0
        for row, record in zip(trades, direct, strict=True):
            assert row["r"] == pytest.approx(record["pnl_usd"] / (cash / 100.0)) and row["reason"] == record["reason"]
            cash += record["pnl_usd"]
    together = wide.run_keys(
        frame, TEST, symbol="MADE",
        strategies={key: wide.strategy_for(key, settings) for key in ("ma_crossover", "trend_following", "overnight_drift")},
    )
    for key in ("ma_crossover", "trend_following"):
        assert together["trades"][key] == run_stock(frame, key, TEST, symbol="MADE", settings=settings)
    assert together["errors"] == {} and set(together["trades"]) == {"ma_crossover", "trend_following", "overnight_drift"}
    assert len(together["trades"]["overnight_drift"]) > 100


def test_a_key_that_raises_has_no_run_on_that_stock_and_the_others_still_run() -> None:
    days, closes = _flat(600)
    frame = _frame(days, closes)

    class Raising:
        name = "raising"
        required_bars = 1
        calls = 0

        def generate_signal(self, data: pd.DataFrame, symbol: str) -> None:
            type(self).calls += 1
            if len(data) > 300:
                raise RuntimeError("boom")

    good = Scripted({300: ("buy", 95.0, 110.0, {"max_hold_bars": 3})}, days)
    out = wide.run_keys(frame, TEST, symbol="MADE", strategies={"bad": Raising(), "good": good})
    assert out["errors"] == {"bad": "RuntimeError: boom"} and list(out["trades"]) == ["good"]
    assert [trade["sessions"] for trade in out["trades"]["good"]] == [3.0]
    assert Raising.calls == 51  # stopped at its first error, not asked again
    with pytest.raises(RuntimeError, match="boom"):
        run_stock(frame, "bad", TEST, symbol="MADE", strategy_factory=Raising)
    assert wide.run_keys(_frame(_sessions("2023-01-03", 300), [5.0] * 300), TEST, symbol="MADE", strategies={"good": good}) is None


def test_the_engines_own_warnings_are_counted() -> None:
    days = _sessions("2010-01-04", 600)
    closes = [100.0] * 302 + [190.0] * 298  # doubles while held; out on a time limit
    out = wide.run_keys(
        _frame(days, closes), TEST, symbol="MADE",
        strategies={"scripted": Scripted({300: ("buy", 95.0, 400.0, {"max_hold_bars": 4})}, days)},
    )
    assert out["warnings"] == {"scripted": 1} and out["trades"]["scripted"][0]["r"] > 15
    quiet = wide.run_keys(
        _frame(days, [100.0] * 600), TEST, symbol="MADE",
        strategies={"scripted": Scripted({300: ("buy", 95.0, 400.0, {"max_hold_bars": 4})}, days)},
    )
    assert quiet["warnings"] == {}


def test_a_stop_or_target_already_reached_at_the_open_adds_no_part_of_a_session() -> None:
    days, closes = _flat(600)
    closes = list(closes)
    # the stop (95) is jumped at bar 303's open: out at that open, three sessions open to open
    opens = [100.0] * 600
    opens[303] = 90.0
    gap = _run(_frame(days, closes, opens=opens), {300: ("buy", 95.0, 110.0, None)})
    assert [(t["reason"], t["sessions"]) for t in gap] == [("stop_loss", 2.0)]
    # the open is exactly the stop: at the open too
    opens[303] = 95.0
    assert _run(_frame(days, closes, opens=opens), {300: ("buy", 95.0, 110.0, None)})[0]["sessions"] == 2.0
    # opens above the stop and falls through it inside the bar: half a session more
    opens[303] = 96.0
    lows = [100.0] * 600
    lows[303] = 90.0
    assert _run(_frame(days, closes, opens=opens, lows=lows), {300: ("buy", 95.0, 110.0, None)})[0]["sessions"] == 2.5
    # the target (110) is already passed at bar 302's open: filled at the target, at the open
    opens = [100.0] * 600
    opens[302] = 120.0
    over = _run(_frame(days, closes, opens=opens), {300: ("buy", 95.0, 110.0, None)})
    assert [(t["reason"], t["sessions"]) for t in over] == [("take_profit", 1.0)]
    opens[302] = 110.0
    assert _run(_frame(days, closes, opens=opens), {300: ("buy", 95.0, 110.0, None)})[0]["sessions"] == 1.0
    opens[302] = 109.0
    highs = [100.0] * 600
    highs[302] = 120.0
    assert _run(_frame(days, closes, opens=opens, highs=highs), {300: ("buy", 95.0, 110.0, None)})[0]["sessions"] == 1.5


def test_the_held_back_drift_is_the_mean_over_the_held_back_bars_only() -> None:
    days = _sessions("2021-06-01", 900)
    first = next(index for index, day in enumerate(days) if day >= HELD_BACK_FROM)
    rising_before = [50.0 * 1.002 ** min(index, first - 1) for index in range(900)]  # flat once held back
    plan = {first + 40: ("buy", rising_before[-1] * 0.9, rising_before[-1] * 1.5, {"max_hold_bars": 5})}
    (trade,) = _run(_frame(days, rising_before), plan, HELD_BACK)
    assert trade["excess_r"] == pytest.approx(trade["r"]) and trade["r"] < 0
    rising_after = [50.0 * 1.002 ** max(index - first + 1, 0) for index in range(900)]  # flat before
    (trade,) = _run(
        _frame(days, rising_after),
        {first + 40: ("buy", rising_after[first + 40] * 0.9, rising_after[first + 40] * 1.5, {"max_hold_bars": 5})},
        HELD_BACK,
    )
    assert trade["r"] > 0 > trade["excess_r"]


def test_the_excess_part_of_the_mark_uses_the_excess_own_standard_error() -> None:
    count = 400
    quarters = [f"{2006 + (index // 10) // 4}Q{(index // 10) % 4 + 1}" for index in range(count)]
    steady = [0.2 + (0.5 if index % 2 else -0.5) for index in range(count)]  # no error at all
    swing = [0.2 + (3.0 if (index // 10) % 2 else -3.0) for index in range(count)]  # a wide one
    # a steady result with a swinging excess does not clear zero; the other way round it does
    assert key_figures(_trades(steady, quarters, excess=swing), period=TEST)["mark"]["excess_clear_of_zero"] is False
    figures = key_figures(_trades(swing, quarters, excess=steady), period=TEST)
    assert figures["mark"]["excess_clear_of_zero"] is True and figures["se_r"] > 0.2 > figures["se_excess_r"] == 0.0


# --- a period is read from its own bars -----------------------------------------------------


def test_a_fault_in_a_later_bar_does_not_leave_a_stock_out_of_the_test_period() -> None:
    days = [*_sessions("2023-11-20", 12), date(2023, 12, 9)]  # the last one is a Saturday
    payload = _payload(days, [10.0] * 13, [10.0] * 13, [10.0] * 13, [10.0] * 13)
    with pytest.raises(Unreadable, match="weekend"):
        bars_from_chart(payload, today=TODAY)
    frame, counts = bars_from_chart(payload, today=TODAY, until=HELD_BACK_FROM)
    assert counts["bars"] == len(frame) == sum(day < HELD_BACK_FROM for day in days) and frame["date"].max() < HELD_BACK_FROM
    later = _payload(_sessions("2023-11-20", 12), [10.0] * 12, [10.0] * 12, [10.0] * 12, [10.0] * 11 + [0.0])
    assert len(bars_from_chart(later, today=TODAY, until=HELD_BACK_FROM)[0]) == 9
    # the gathering day still cuts when it is the earlier of the two
    assert len(bars_from_chart(later, today=date(2023, 11, 22), until=HELD_BACK_FROM)[0]) == 2


def test_a_price_that_is_not_a_finite_number_is_a_missing_price() -> None:
    days = _sessions("2010-01-04", 300)
    highs: list = [10.0] * 300
    highs[4] = float("inf")
    opens: list = [10.0] * 300
    opens[5] = "n/a"
    frame, counts = bars_from_chart(_payload(days, opens, highs, [10.0] * 300, [10.0] * 300, volumes=[5, -3, *[7] * 298]), today=TODAY)
    assert counts["missing"] == 2 and len(frame) == 298 and counts["volume_missing"] == 1 and list(frame["volume"][:2]) == [5.0, 0.0]
    payload = _payload(days, [10.0] * 300, [10.0] * 300, [10.0] * 300, [10.0] * 300)
    payload["chart"]["result"][0]["timestamp"][3] = "yesterday"
    with pytest.raises(Unreadable, match="not a time"):
        bars_from_chart(payload, today=TODAY)


def test_a_price_ten_times_or_a_tenth_of_the_one_beside_it_leaves_the_stock_out() -> None:
    days = _sessions("2010-01-04", 6)
    flat = [10.0] * 6
    for closes in ([10.0, 10.0, 0.09, 10.0, 10.0, 10.0], [10.0, 10.0, 10.0, 101.0, 101.0, 101.0]):
        with pytest.raises(Unreadable, match="ten times or a tenth"):
            bars_from_chart(_payload(days, closes, closes, closes, closes), today=TODAY)
    # an open ten times or a tenth of the close before it, or of its own close
    for opens in ([10.0, 10.0, 101.0, 10.0, 10.0, 10.0], [10.0, 10.0, 0.99, 10.0, 10.0, 10.0]):
        with pytest.raises(Unreadable, match="ten times or a tenth"):
            bars_from_chart(_payload(days, opens, [max(o, 10.0) for o in opens], [min(o, 10.0) for o in opens], flat), today=TODAY)
    # a high or a low alone that is not a price is a bad print: set to the bar's open or close, counted, the stock kept
    frame, counts = bars_from_chart(_payload(days, flat, [10.0, 10.0, 101.0, 10.0, 10.0, 10.0], flat, flat), today=TODAY)
    assert list(frame["high"]) == flat and counts["bad_prints"] == 1
    frame, counts = bars_from_chart(_payload(days, flat, flat, [10.0, 10.0, 0.9, 10.0, 0.99, 10.0], flat), today=TODAY)
    assert list(frame["low"]) == flat and counts["bad_prints"] == 2
    # a real crash or a real jump is kept: a fall of 61% and a rise to nine times
    hard = [10.0, 3.9, 3.9, 35.0, 35.0, 35.0]
    assert len(bars_from_chart(_payload(days, hard, hard, hard, hard), today=TODAY)[0]) == 6


# --- the runner -----------------------------------------------------------------------------


def _runner():
    spec = importlib.util.spec_from_file_location("research_wide_universe", ROOT / "scripts/research_wide_universe.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _gather(directory: Path, payloads: dict[str, dict], gathered_on: str = "2026-12-12") -> dict:
    """Raw files and the manifest that lists them, as ``fetch`` leaves them."""

    import hashlib

    (directory / "raw").mkdir(parents=True, exist_ok=True)
    files = {}
    for symbol, payload in payloads.items():
        body = json.dumps(payload).encode()
        (directory / "raw" / f"{symbol}.json").write_bytes(body)
        files[symbol] = {"sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)}
    manifest = {"gathered_on": gathered_on, "files": files}
    (directory / "manifest.json").write_text(json.dumps(manifest))
    return manifest


def _walk_payload(count: int, start: str, seed: int = 11) -> tuple[list[date], dict]:
    days = _sessions(start, count)
    closes = list(40.0 * np.exp(np.cumsum(np.random.default_rng(seed).normal(0.0004, 0.02, count))))
    opens = [closes[0], *closes[:-1]]
    return days, _payload(days, opens, [max(o, c) * 1.01 for o, c in zip(opens, closes, strict=True)],
                          [min(o, c) * 0.99 for o, c in zip(opens, closes, strict=True)], closes)


def test_the_held_back_period_needs_the_flag_and_a_finished_test_period_report_by_this_code(tmp_path, monkeypatch, capsys) -> None:
    runner = _runner()
    called: list = []
    monkeypatch.setattr(runner, "run", lambda *args: called.append(("run", args)) or 0)
    monkeypatch.setattr(runner, "report", lambda *args: called.append(("report", args)) or 0)
    held = (["run", "--period", "held_back"], ["report", "--held-back"])

    def attempt(extra: list[str]) -> int:
        monkeypatch.setattr("sys.argv", ["x", *extra, "--dir", str(tmp_path)])
        return runner.main()

    log = tmp_path / "OPS_LOG.md"
    log.write_text("nothing logged yet\n")
    monkeypatch.setattr(runner, "LOG", log)
    # no flag
    assert [attempt(extra) for extra in held] == [2, 2] and called == []
    assert "only after the test-period figures" in capsys.readouterr().out
    # the flag alone: no finished test-period report is saved
    assert [attempt([*extra, "--test-period-logged"]) for extra in held] == [2, 2] and called == []
    assert "no finished test-period report" in capsys.readouterr().out
    # an unfinished report, and one by other code, are not enough
    for saved in ({"complete": False, "code": runner.code_stamp()}, {"complete": True, "code": "other"}, ["complete"]):
        (tmp_path / "report_outside.json").write_text(json.dumps(saved))
        assert [attempt([*extra, "--test-period-logged"]) for extra in held] == [2, 2] and called == []
    (tmp_path / "report_outside.json").write_text(json.dumps({"complete": True, "code": runner.code_stamp()}))
    # a finished report by this code, its figures not logged: its SHA-256 is not in the log
    assert [attempt([*extra, "--test-period-logged"]) for extra in held] == [2, 2] and called == []
    import hashlib

    digest = hashlib.sha256((tmp_path / "report_outside.json").read_bytes()).hexdigest()
    assert f"SHA-256 ({digest}) is not in OPS_LOG.md" in capsys.readouterr().out
    log.write_text(f"test period logged, report sha256 {digest}\n")
    assert [attempt([*extra, "--test-period-logged"]) for extra in held] == [0, 0]
    assert called == [("run", (tmp_path, "held_back", "outside", 4, 3600.0, False)), ("report", (tmp_path, "outside", True))]
    # a report changed after it was logged is not the logged one
    (tmp_path / "report_outside.json").write_text(json.dumps({"complete": True, "code": runner.code_stamp(), "x": 1}))
    assert attempt(["run", "--period", "held_back", "--test-period-logged"]) == 2
    (tmp_path / "report_outside.json").write_text(json.dumps({"complete": True, "code": runner.code_stamp()}))
    # the bot's own stocks need their own finished report too, and the judged group's logged one
    assert attempt(["run", "--period", "held_back", "--group", "own", "--test-period-logged"]) == 2
    (tmp_path / "report_own.json").write_text(json.dumps({"complete": True, "code": runner.code_stamp()}))
    assert attempt(["run", "--period", "held_back", "--group", "own", "--test-period-logged"]) == 0
    (tmp_path / "report_outside.json").unlink()
    assert attempt(["run", "--period", "held_back", "--group", "own", "--test-period-logged"]) == 2
    # the test period needs neither
    assert attempt(["report"]) == 0 and called[-1] == ("report", (tmp_path, "outside", False))


def test_the_fetch_keeps_each_answer_once_stops_after_three_failures_and_gives_up_after_three_tries(tmp_path, monkeypatch) -> None:
    import hashlib
    import http.client

    runner = _runner()
    monkeypatch.setattr(runner, "GROUPS", {"outside": lambda: ["AA", "BB", "CC", "DD", "EE"], "own": lambda: ["FF", "GG"]})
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
            if self.body is None:
                raise http.client.IncompleteRead(b"half")
            return self.body

    def urlopen(request, timeout):
        symbol = request.full_url.split("/chart/")[1].split("?")[0]
        asked.append(symbol)
        answers = {"AA": good, "FF": b'{"chart": {"result": null}}', "GG": b"[1, 2]", "EE": None}
        if symbol in answers:
            return Answer(answers[symbol])
        raise TimeoutError("refused")

    monkeypatch.setattr(runner.urllib.request, "urlopen", urlopen)
    runner.fetch(tmp_path)
    assert asked == ["AA", "BB", "CC", "DD"]  # three failures in a row stop the gathering
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert list(manifest["files"]) == ["AA"] and (tmp_path / "raw/AA.json").read_bytes() == good
    assert manifest["files"]["AA"] == {"sha256": hashlib.sha256(good).hexdigest(), "bytes": len(good)}
    for _ in range(2):
        runner.fetch(tmp_path)
    # the stocks not tried yet are reached once the failed ones have had their three tries
    runner.fetch(tmp_path)
    assert json.loads((tmp_path / "tries.json").read_text()) == {"AA": 1, "BB": 3, "CC": 3, "DD": 3, "EE": 1, "FF": 1, "GG": 1}
    for _ in range(4):
        runner.fetch(tmp_path)
    # AA is never asked again; no stock is tried more than three times; a body cut short, an answer
    # without a result and an answer that is not a chart at all are each a failed try
    assert asked.count("AA") == 1 and all(asked.count(symbol) <= 3 for symbol in set(asked))
    assert json.loads((tmp_path / "tries.json").read_text()) == {"AA": 1, "BB": 3, "CC": 3, "DD": 3, "EE": 3, "FF": 3, "GG": 3}
    assert list(json.loads((tmp_path / "manifest.json").read_text())["files"]) == ["AA"]


def test_one_stock_writes_what_it_ran_and_what_it_ran_on(tmp_path, monkeypatch) -> None:
    runner = _runner()
    days, payload = _walk_payload(1300, "2019-01-02")
    manifest = _gather(tmp_path, {
        "AA": payload,
        "BB": _payload([date(2010, 1, 9)], [1], [1], [1], [1]),  # a weekend bar
        "CC": _payload(_sessions("2023-01-03", 300), [5] * 300, [5] * 300, [5] * 300, [5] * 300),  # too short
        "DD": payload,
    })
    monkeypatch.setattr(runner.study_module, "KEYS", ("ma_crossover", "trend_following"))
    for symbol in ("AA", "BB", "CC"):
        assert runner._one_stock(str(tmp_path), symbol, TEST) == symbol
    one = json.loads((tmp_path / "test/AA.json").read_text())
    assert set(one["trades"]) == {"ma_crossover", "trend_following"} and one["errors"] == {} and "no_run" not in one
    assert one["stamp"] == {"code": runner.code_stamp(), "raw": manifest["files"]["AA"]["sha256"], "gathered_on": "2026-12-12"}
    assert one["parameters"] == runner.parameters_stamp(runner.default_settings()) and len(one["parameters"]) == 64
    # the test period is read from its own bars: the count is the bars before the held-back date
    assert one["counts"]["bars"] == sum(day < HELD_BACK_FROM for day in days) < 1300
    assert max(trade["entry"] for trade in one["trades"]["ma_crossover"]) < "2023-12-01"
    assert "weekend" in json.loads((tmp_path / "test/BB.json").read_text())["left_out"]
    short = json.loads((tmp_path / "test/CC.json").read_text())
    assert short["no_run"] is True and short["trades"] == {}
    # a raw file that is no longer the one the manifest lists is left out, not run
    (tmp_path / "raw/DD.json").write_text(json.dumps(_walk_payload(1300, "2019-01-02", seed=12)[1]))
    runner._one_stock(str(tmp_path), "DD", TEST)
    assert "not the one the manifest lists" in json.loads((tmp_path / "test/DD.json").read_text())["left_out"]
    # anything else that goes wrong is written down and does not raise
    monkeypatch.setattr(runner.study_module, "run_keys", lambda *args, **kwargs: 1 / 0)
    assert runner._one_stock(str(tmp_path), "AA", TEST) == "AA"
    failed = json.loads((tmp_path / "test/AA.json").read_text())
    assert failed["failed"].startswith("ZeroDivisionError") and failed["trades"] == {}


def test_a_result_is_run_again_unless_this_code_made_it_from_this_raw_file(tmp_path, monkeypatch, capsys) -> None:
    from concurrent.futures import Future

    runner = _runner()
    manifest = _gather(tmp_path, {symbol: _payload([date(2010, 1, 4)], [1], [1], [1], [1], volumes=[index]) for index, symbol in enumerate("ABCDE")})
    monkeypatch.setattr(runner, "GROUPS", {"outside": lambda: ["A", "B", "C", "D", "E", "F"], "own": lambda: []})
    (tmp_path / "test").mkdir()
    stamp = runner._stamp(manifest, "A")
    (tmp_path / "test/A.json").write_text(json.dumps({"stamp": stamp}))  # made by this code from this file
    (tmp_path / "test/B.json").write_text(json.dumps({"stamp": {**runner._stamp(manifest, "B"), "code": "older"}}))
    (tmp_path / "test/C.json").write_text(json.dumps({"stamp": {**runner._stamp(manifest, "C"), "raw": "other"}}))
    (tmp_path / "test/D.json").write_text('{"stamp": {"co')  # cut short
    calls: list = []

    class Inline:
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
    # no time left: nothing is started, and the rest is reported as left
    assert runner.run(tmp_path, TEST, "outside", 2, 0.0) == 0 and calls == []
    assert "ran 0 stocks" in capsys.readouterr().out
    assert runner.run(tmp_path, TEST, "outside", 2, 60.0) == 0
    code = runner.code_stamp()
    assert calls == [(str(tmp_path), symbol, "test", code) for symbol in ("B", "C", "D", "E")]  # not A; F was never fetched
    assert runner._todo(tmp_path, TEST, "outside", manifest) == ["B", "C", "D", "E"]
    assert runner.run(tmp_path / "empty", TEST, "outside", 1, 60.0) == 1  # nothing fetched


def _result(runner, manifest: dict, symbol: str, period: str, trades: dict, **extra) -> dict:
    return {
        "symbol": symbol, "period": period, "stamp": runner._stamp(manifest, symbol), "trades": trades,
        "errors": {}, "warnings": {}, "parameters": "p1",
        "counts": {"bars": 1000, "missing": 1, "widened": 3, "volume_missing": 2}, "seconds": 0.0, **extra,
    }


def test_the_report_gives_marks_only_for_the_outside_stocks_and_only_when_every_stock_is_run(tmp_path, monkeypatch, capsys) -> None:
    runner = _runner()
    blank = _payload([date(2010, 1, 4)], [1], [1], [1], [1])
    manifest = _gather(tmp_path, {symbol: {**blank, "n": index} for index, symbol in enumerate(["AA", "BB", "CC", "DD", "EE", "OO"])})
    monkeypatch.setattr(runner, "GROUPS", {"outside": lambda: ["AA", "BB", "CC", "DD", "EE", "ZZ"], "own": lambda: ["OO"]})
    good, quarters = _spread(0.2)
    key, other = KEYS[0], KEYS[1]
    files = {
        "AA": _result(runner, manifest, "AA", "test", {key: _trades(good[:200], quarters[:200], symbol="AA")}, warnings={key: 2}),
        "BB": _result(runner, manifest, "BB", "test", {key: _trades(good[200:], quarters[200:], symbol="BB")},
                      errors={other: "ValueError: bad"}, warnings={key: 1}),
        "CC": {"symbol": "CC", "period": "test", "stamp": runner._stamp(manifest, "CC"), "trades": {}, "left_out": "a bar dated on a weekend"},
        "DD": {"symbol": "DD", "period": "test", "stamp": runner._stamp(manifest, "DD"), "trades": {}, "no_run": True,
               "counts": {"bars": 300, "missing": 0, "widened": 0, "volume_missing": 0}, "parameters": "p1"},
        "OO": _result(runner, manifest, "OO", "test", {key: _trades(good, quarters, symbol="OO")}),
    }
    (tmp_path / "test").mkdir()
    for symbol, value in files.items():
        (tmp_path / f"test/{symbol}.json").write_text(json.dumps(value))
    # EE is fetched and not run yet: the figures are shown with no mark
    runner.report(tmp_path, "outside", False)
    saved = json.loads((tmp_path / "report_outside.json").read_text())
    out = capsys.readouterr().out
    assert saved["complete"] is False and saved["study"]["judged"] is False and "NOT COMPLETE" in out and "mark {" not in out
    assert "met_test_mark" not in saved["study"] and "mark" not in saved["study"]["keys"][key]["test"]
    assert saved["notes"]["test"]["not_run_yet"] == ["EE"]
    # EE failed: every fetched stock now has a result, so the outside stocks are judged
    (tmp_path / "test/EE.json").write_text(json.dumps(
        {"symbol": "EE", "period": "test", "stamp": runner._stamp(manifest, "EE"), "trades": {}, "failed": "ZeroDivisionError: x"}
    ))
    # ZZ is not fetched and not yet given up: the fetch is not finished, so no mark yet
    runner.report(tmp_path, "outside", False)
    assert json.loads((tmp_path / "report_outside.json").read_text())["complete"] is False
    (tmp_path / "tries.json").write_text(json.dumps({"ZZ": 3}))
    runner.report(tmp_path, "outside", False)
    saved = json.loads((tmp_path / "report_outside.json").read_text())
    note = saved["notes"]["test"]
    assert saved["complete"] is True and saved["code"] == runner.code_stamp() and saved["study"]["judged"] is True
    assert saved["notes"]["not_fetched"] == ["ZZ"] and note["not_run_yet"] == []
    assert (note["stocks_run"], note["bars"], note["missing"], note["widened"], note["volume_missing"]) == (2, 2000, 2, 6, 4)
    assert note["left_out"] == {"CC": "a bar dated on a weekend"} and note["failed"] == {"EE": "ZeroDivisionError: x"}
    assert note["no_run"] == ["DD"] and note["key_errors"] == {other: {"BB": "ValueError: bad"}}
    assert note["warnings"] == {key: 3} and note["parameters"] == ["p1"]
    figures = saved["study"]["keys"][key]["test"]
    assert (figures["trades"], figures["stocks"]) == (400, 2) and saved["study"]["met_test_mark"] == [key]
    assert "passed" not in saved["study"] and "HELD_BACK" not in capsys.readouterr().out
    # the bot's own stocks: the same figures, no mark, no pass, whatever they are
    runner.report(tmp_path, "own", False)
    own = json.loads((tmp_path / "report_own.json").read_text())
    out = capsys.readouterr().out
    assert own["complete"] is True and own["study"]["judged"] is False and "no mark and no pass" in out and "mark {" not in out
    assert own["study"]["keys"][key]["test"]["trades"] == 400 and "met_test_mark" not in own["study"]
    # stocks built with different strategy settings are not one study
    files["BB"]["parameters"] = "p2"
    (tmp_path / "test/BB.json").write_text(json.dumps(files["BB"]))
    runner.report(tmp_path, "outside", False)
    assert json.loads((tmp_path / "report_outside.json").read_text())["complete"] is False
    # a result by other code is not pooled: it is a stock still to run
    files["BB"]["parameters"] = "p1"
    files["BB"]["stamp"] = {**files["BB"]["stamp"], "code": "older"}
    (tmp_path / "test/BB.json").write_text(json.dumps(files["BB"]))
    runner.report(tmp_path, "outside", False)
    stale = json.loads((tmp_path / "report_outside.json").read_text())
    assert stale["notes"]["test"]["not_run_yet"] == ["BB"] and stale["study"]["keys"][key]["test"]["trades"] == 200


def test_the_settings_are_the_codes_whatever_the_work_sessions_environment(tmp_path, monkeypatch) -> None:
    runner = _runner()
    plain = runner.parameters_stamp(runner.default_settings())
    monkeypatch.setenv("CONFLUENCE_MINIMUM_SCORE", "0.5")
    monkeypatch.setenv("confluence_minimum_relative_volume", "3.0")
    monkeypatch.setenv("MAX_RISK_PER_TRADE_PCT", "5")
    (tmp_path / ".env").write_text("CONFLUENCE_MINIMUM_ADX=99\nCONFLUENCE_MINIMUM_SCORE=0.1\n")
    monkeypatch.chdir(tmp_path)
    settings = runner.default_settings()
    assert runner.parameters_stamp(settings) == plain
    assert (settings.confluence_minimum_score, settings.confluence_minimum_relative_volume, settings.max_risk_per_trade_pct) == (0.84, 1.25, 1.0)
    # and the stamp does notice a setting that moved
    moved = make_settings(tmp_path, confluence_minimum_score=0.5)
    assert runner.parameters_stamp(moved) != plain


def test_a_result_file_is_whole_or_absent_and_the_code_stamp_follows_the_code(tmp_path, monkeypatch) -> None:
    runner = _runner()
    target = tmp_path / "out" / "X.json"
    runner._write(target, {"a": 1})
    assert json.loads(target.read_text()) == {"a": 1} and [path.name for path in target.parent.iterdir()] == ["X.json"]
    with pytest.raises(TypeError):
        runner._write(target, {"a": object()})  # cannot be written: the old file stands
    assert json.loads(target.read_text()) == {"a": 1}
    real = runner.code_files()
    assert {"app/research/wide_universe.py", "app/backtesting/engine.py", "app/backtesting/cost_model.py",
            "app/indicators.py", "app/runtime_settings.py", "app/strategies/ma_crossover.py",
            "scripts/research_wide_universe.py"} <= set(real) and len(real) > 200 and real == sorted(real)
    (tmp_path / "app" / "deep").mkdir(parents=True)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "app" / "one.py").write_text("x = 1\n")
    (tmp_path / "app" / "deep" / "two.py").write_text("y = 2\n")
    (tmp_path / "scripts" / "research_wide_universe.py").write_text("z = 3\n")
    (tmp_path / "app" / "notes.txt").write_text("not code\n")
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    assert runner.code_files() == ["app/deep/two.py", "app/one.py", "scripts/research_wide_universe.py"]
    before = runner.code_stamp()
    (tmp_path / "app" / "notes.txt").write_text("changed\n")
    assert runner.code_stamp() == before and len(before) == 64
    for path, text in (("app/deep/two.py", "y = 3\n"), ("scripts/research_wide_universe.py", "z = 4\n")):
        (tmp_path / path).write_text(text)
        changed = runner.code_stamp()
        assert changed != before
        before = changed
    (tmp_path / "app" / "three.py").write_text("")  # a new file, even an empty one
    assert runner.code_stamp() != before


# --- the readings fixed after the third review (2026-12-14) ---------------------------------


def test_a_one_session_glitch_leaves_the_stock_out_and_a_real_move_does_not() -> None:
    days = _sessions("2010-01-04", 6)
    flat = [10.0] * 6
    # a day left out of a 2-for-1 split adjustment (the whole row at half), and the reverse
    for closes in ([10.0, 10.0, 5.0, 10.0, 10.0, 10.0], [10.0, 10.0, 20.0, 10.0, 10.0, 10.0]):
        with pytest.raises(Unreadable, match=f"one-session glitch on {days[2].isoformat()}"):
            bars_from_chart(_payload(days, closes, closes, closes, closes), today=TODAY)
    # an open three times, or a half of, both the close before it and its own close
    for open_ in (30.0, 5.0):
        opens = [10.0, 10.0, open_, 10.0, 10.0, 10.0]
        with pytest.raises(Unreadable, match=f"one-session glitch on {days[2].isoformat()}"):
            bars_from_chart(_payload(days, opens, [max(o, 10.0) for o in opens], [min(o, 10.0) for o in opens], flat), today=TODAY)
    # real moves are kept: a fall to half that stays, a rise of 70% that half reverses, an open
    # 50% up that holds to the close, a 1.8-times spike exactly (not more than 1.8)
    for closes, opens in (
        ([10.0, 10.0, 5.0, 5.0, 5.2, 5.1], None),
        ([10.0, 10.0, 17.0, 13.0, 13.0, 13.0], None),
        ([10.0, 10.0, 15.0, 15.0, 15.0, 15.0], [10.0, 10.0, 15.0, 15.0, 15.0, 15.0]),
        ([10.0, 10.0, 18.0, 10.0, 10.0, 10.0], None),
    ):
        opens = closes if opens is None else opens
        frame, _ = bars_from_chart(_payload(days, opens, [max(o, c) for o, c in zip(opens, closes, strict=True)],
                                            [min(o, c) for o, c in zip(opens, closes, strict=True)], closes), today=TODAY)
        assert list(frame["close"]) == closes
    # the first and the last close have one neighbour only, so a spike is not judged there
    for closes in ([20.0, 10.0, 10.0, 10.0, 10.0, 10.0], [10.0, 10.0, 10.0, 10.0, 10.0, 20.0]):
        assert len(bars_from_chart(_payload(days, closes, closes, closes, closes), today=TODAY)[0]) == 6


def test_a_bar_dated_on_a_weekend_leaves_the_stock_out_even_without_a_price() -> None:
    payload = _payload([date(2010, 1, 8), date(2010, 1, 9)], [10.0, None], [10.0, None], [10.0, None], [10.0, None])
    with pytest.raises(Unreadable, match="weekend"):
        bars_from_chart(payload, today=TODAY)


def _overnight(count: int, growth: float, start: str = "2010-01-04") -> tuple[list[date], pd.DataFrame]:
    """A stock whose whole drift comes overnight: each bar opens ``growth`` above the close
    before it and closes at its open."""

    days = _sessions(start, count)
    closes = [50.0 * (1.0 + growth) ** index for index in range(count)]
    return days, _frame(days, closes, opens=closes, highs=[c * 1.001 for c in closes], lows=[c * 0.999 for c in closes])


def test_the_part_of_the_exit_day_is_discounted_at_the_stocks_own_open_to_close_drift() -> None:
    growth = 0.002
    days, frame = _overnight(600, growth)
    data, first = period_frame(frame, TEST)
    drift = float(data["close"].pct_change().iloc[first:].mean())
    day_drift = float((data["close"] / data["open"] - 1.0).iloc[first:].mean())
    assert drift == pytest.approx(growth) and day_drift == pytest.approx(0.0)
    # held to the last close: 299 whole sessions at the stock's drift, the last day's part at none
    closes = list(data["close"])
    plan = {300: ("buy", closes[300] * 0.5, closes[300] * 9.0, None)}
    (trade,) = _run(frame, plan)
    record = BacktestEngine(config=wide.engine_config()).run(
        symbol="MADE", strategy=Scripted(plan, days), file_path="x",
        data=frame[wide.BAR_COLUMNS], trade_window_start=frame["timestamp"].iloc[250],
    ).trades[0]
    assert (trade["reason"], trade["sessions"]) == ("end_of_data", 299.0)
    # 298 whole sessions (open of bar 301 to open of bar 599) at the drift, then the last day to its close
    expected = ((record["notional_usd"] + record["pnl_usd"]) / ((1.0 + drift) ** 298 * (1.0 + day_drift)) - record["notional_usd"]) / 100.0
    assert trade["excess_r"] == pytest.approx(expected)
    evenly = ((record["notional_usd"] + record["pnl_usd"]) / (1.0 + drift) ** 300 - record["notional_usd"]) / 100.0
    assert trade["excess_r"] > evenly  # the old control charged a night the trade never held
    # a stop inside a bar: the whole sessions at the drift, half of that day at the open-to-close drift
    lows = [c * 0.999 for c in closes]
    lows[305] = closes[305] * 0.9
    frame2 = _frame(days, closes, opens=closes, highs=[c * 1.001 for c in closes], lows=lows)
    (trade,) = _run(frame2, {300: ("buy", closes[300] * 0.95, closes[300] * 9.0, None)})
    record = BacktestEngine(config=wide.engine_config()).run(
        symbol="MADE", strategy=Scripted({300: ("buy", closes[300] * 0.95, closes[300] * 9.0, None)}, days), file_path="x",
        data=frame2[wide.BAR_COLUMNS], trade_window_start=frame2["timestamp"].iloc[250],
    ).trades[0]
    data2, _ = period_frame(frame2, TEST)
    day2 = float((data2["close"] / data2["open"] - 1.0).iloc[first:].mean())
    assert (trade["reason"], trade["sessions"]) == ("stop_loss", 4.5)
    growth_held = (1.0 + float(data2["close"].pct_change().iloc[first:].mean())) ** 4 * (1.0 + day2) ** 0.5
    assert trade["excess_r"] == pytest.approx(((record["notional_usd"] + record["pnl_usd"]) / growth_held - record["notional_usd"]) / 100.0)


def test_clearly_losing_needs_the_trades_and_quarters_the_mark_asks_for() -> None:
    count = 400
    quarters = [f"{2006 + (index // 10) // 4}Q{(index // 10) % 4 + 1}" for index in range(count)]
    losing = [-0.5 + (0.1 if index % 2 else -0.1) for index in range(count)]
    assert key_figures(_trades(losing, quarters), period=TEST)["clearly_losing"] is True
    assert key_figures(_trades(losing[:199], quarters[:199]), period=TEST)["clearly_losing"] is False  # too few trades
    few = [f"2010Q{index % 2 + 1}" for index in range(count)]  # two quarters
    assert key_figures(_trades(losing, few), period=TEST)["clearly_losing"] is False


def test_one_trade_cannot_hide_how_much_it_moved_the_figures() -> None:
    values, quarters = _spread(0.0)
    trades = _trades(values, quarters)
    trades[7].update(r=61.0, excess_r=60.0, warned=True)
    figures = key_figures(trades, period=TEST)
    assert (figures["largest_r"], figures["smallest_r"], figures["warned"]) == (61.0, -0.5, 1)
    plain = [trade for index, trade in enumerate(trades) if index != 7]
    assert figures["mean_r_without_warned"] == round(sum(t["r"] for t in plain) / len(plain), 4)
    assert figures["excess_r_without_warned"] == round(sum(t["excess_r"] for t in plain) / len(plain), 4)
    assert figures["mean_r"] > figures["mean_r_without_warned"] + 0.1
    assert "mean_r_without_warned" not in key_figures(_trades(values, quarters), period=TEST)


def test_a_trade_is_warned_as_the_engine_warns_it() -> None:
    days = _sessions("2010-01-04", 600)
    closes = [100.0] * 302 + [190.0] * 298
    (trade,) = _run(_frame(days, closes), {300: ("buy", 95.0, 400.0, {"max_hold_bars": 4})})
    assert trade["warned"] is True and trade["r"] > 15
    highs = [100.0] * 600
    highs[302] = 200.0  # the same rise, taken at the target: the engine does not warn a target
    (trade,) = _run(_frame(days, [100.0] * 600, highs=highs), {300: ("buy", 95.0, 190.0, None)})
    assert trade["reason"] == "take_profit" and trade["warned"] is False


class _Pool:
    """Runs each task in this process; a task for a symbol in ``deaths`` ends the pool, as a
    worker that dies does."""

    deaths: set[str] = set()
    pools: list[list[str]] = []

    def __init__(self, max_workers: int) -> None:
        self.symbols: list[str] = []
        type(self).pools.append(self.symbols)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def submit(self, function, *args):
        from concurrent.futures import Future
        from concurrent.futures.process import BrokenProcessPool

        future: Future = Future()
        self.symbols.append(args[1])
        if args[1] in self.deaths:
            future.set_exception(BrokenProcessPool("a worker died"))
        else:
            future.set_result(function(*args))
        return future


def test_a_worker_that_dies_does_not_stop_the_run_and_its_stock_is_found_and_written_down(tmp_path, monkeypatch, capsys) -> None:
    runner = _runner()
    manifest = _gather(tmp_path, {symbol: _payload([date(2010, 1, 4)], [1], [1], [1], [1], volumes=[index]) for index, symbol in enumerate("ABCDE")})
    monkeypatch.setattr(runner, "GROUPS", {"outside": lambda: list("ABCDE"), "own": lambda: []})
    ran: list[str] = []

    def one_stock(directory, symbol, period, code):
        ran.append(symbol)
        runner._write(Path(directory) / period / f"{symbol}.json", {"symbol": symbol, "stamp": runner._stamp(manifest, symbol, code)})
        return symbol

    monkeypatch.setattr(runner, "_one_stock", one_stock)
    monkeypatch.setattr(runner, "ProcessPoolExecutor", _Pool)
    _Pool.deaths, _Pool.pools = {"B"}, []
    assert runner.run(tmp_path, TEST, "outside", 2, 60.0) == 0
    # the pool dies at B: B and the stock beside it are suspects; the others go on in a new pool;
    # each suspect is then run alone, B twice, and B is written down as failed
    assert sorted(ran) == ["A", "C", "D", "E"]
    code = runner.code_stamp()
    died = json.loads((tmp_path / "test/B.json").read_text())
    assert died["failed"] == "its worker process died (run alone, twice)" and died["stamp"] == runner._stamp(manifest, "B", code)
    assert [pool for pool in _Pool.pools if pool == ["B"]] == [["B"], ["B"]]
    assert runner._todo(tmp_path, TEST, "outside", manifest) == [] and "0 left to run" in capsys.readouterr().out
    # a failed stock is run again only when asked
    _Pool.deaths = set()
    ran.clear()
    assert runner.run(tmp_path, TEST, "outside", 2, 60.0) == 0 and ran == []
    assert runner.run(tmp_path, TEST, "outside", 2, 60.0, retry_failed=True) == 0 and ran == ["B"]
    assert "failed" not in json.loads((tmp_path / "test/B.json").read_text())


def test_one_stock_without_a_readable_manifest_writes_nothing_and_does_not_raise(tmp_path) -> None:
    runner = _runner()
    (tmp_path / "manifest.json").write_text("{not json")
    assert runner._one_stock(str(tmp_path), "AA", TEST, "code") == "AA"
    assert not (tmp_path / "test").exists()


def test_stocks_built_with_other_strategy_settings_in_the_other_period_are_not_one_study(tmp_path, monkeypatch, capsys) -> None:
    runner = _runner()
    blank = _payload([date(2010, 1, 4)], [1], [1], [1], [1])
    manifest = _gather(tmp_path, {"AA": blank})
    monkeypatch.setattr(runner, "GROUPS", {"outside": lambda: ["AA"], "own": lambda: []})
    good, quarters = _spread(0.2)
    for period, fingerprint in (("test", "p1"), ("held_back", "p2")):
        (tmp_path / period).mkdir()
        result = _result(runner, manifest, "AA", period, {KEYS[0]: _trades(good, quarters, symbol="AA")})
        (tmp_path / period / "AA.json").write_text(json.dumps({**result, "parameters": fingerprint}))
    runner.report(tmp_path, "outside", False)
    assert json.loads((tmp_path / "report_outside.json").read_text())["complete"] is True
    runner.report(tmp_path, "outside", True)
    saved = json.loads((tmp_path / "report_outside_held_back.json").read_text())
    assert saved["complete"] is False and "passed" not in saved["study"]


def test_an_open_ten_times_the_close_before_it_is_screened_as_such_even_when_its_own_close_is_not() -> None:
    days = _sessions("2010-01-04", 6)
    closes = [10.0, 10.0, 20.0, 20.0, 20.0, 20.0]
    opens = [10.0, 10.0, 101.0, 20.0, 20.0, 20.0]  # 10.1 times the close before, 5 times its own close
    with pytest.raises(Unreadable, match=f"ten times or a tenth of the one beside it on {days[2].isoformat()}"):
        bars_from_chart(_payload(days, opens, [max(o, c) for o, c in zip(opens, closes, strict=True)],
                                 [min(o, c) for o, c in zip(opens, closes, strict=True)], closes), today=TODAY)


def test_a_trade_is_warned_only_over_75_percent() -> None:
    days = _sessions("2010-01-04", 600)
    (trade,) = _run(_frame(days, [100.0] * 302 + [160.0] * 298), {300: ("buy", 95.0, 400.0, {"max_hold_bars": 4})})
    assert trade["reason"] == "time_stop" and trade["warned"] is False  # about +60%
    (trade,) = _run(_frame(days, [100.0] * 302 + [180.0] * 298), {300: ("buy", 95.0, 400.0, {"max_hold_bars": 4})})
    assert trade["warned"] is True  # about +80%


def test_the_held_back_run_judges_missing_prices_on_its_own_bars(tmp_path, monkeypatch) -> None:
    runner = _runner()
    before = [stamp.date() for stamp in pd.bdate_range(end="2023-11-30", periods=300)]
    days = before + _sessions("2023-12-01", 100)
    flat = [10.0] * 400
    closes: list = list(flat)
    closes[3] = closes[4] = closes[5] = closes[6] = None  # 4 of 400 (1%) is kept; 5 is not
    closes[7] = None
    _gather(tmp_path, {"AA": _payload(days, flat, flat, flat, closes)})
    monkeypatch.setattr(runner.study_module, "KEYS", ("ma_crossover",))
    runner._one_stock(str(tmp_path), "AA", HELD_BACK)
    held = json.loads((tmp_path / "held_back/AA.json").read_text())
    assert "left_out" not in held and held["counts"]["missing"] == 5 and held["counts"]["bars"] == 395
    runner._one_stock(str(tmp_path), "AA", TEST)
    assert "5 of 300 bars miss a price" in json.loads((tmp_path / "test/AA.json").read_text())["left_out"]
