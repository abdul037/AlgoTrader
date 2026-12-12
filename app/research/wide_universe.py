"""The bot's daily strategies on stocks outside its universe (roadmap stage 3, candidate 5).

RESEARCH ONLY, and offline: nothing here is imported by the bot, scheduled, stored or read by a
gate, a verdict, a paper rule or an eToro rule. ``scripts/research_wide_universe.py`` fetches
the prices and runs it in a work session.

Fixed in OPS_LOG on 2026-12-12 before any price or result was seen, and implemented exactly:

* stocks: the repository's own 200-stock list less the 22 the bot trades and less GOOG;
* prices: Yahoo daily bars from ``FIRST_BAR``, sessions before the day of the gathering, the
  open, high, low and close scaled by the adjusted close over the close;
* engine and costs: the bot's daily evidence run unchanged (``BacktestEngine``, $10,000, 1% risk
  a trade, eToro's fee on the default cost model), each stock run straight through instead of
  being cut at the end of 14-day folds;
* keys: the daily strategies that can trade from one stock's bars (``KEYS``);
* periods: the test period is the bars before ``HELD_BACK_FROM`` (the first ``WARMUP_BARS`` are
  warm-up); the held-back period trades from ``HELD_BACK_FROM`` with the earlier bars as warm-up;
* a trade's result in R: its dollars over 1% of the account before its entry;
* the control for survivors: each trade's excess is its result less the position's size times
  the stock's own average daily return over the traded bars, compounded over the sessions held;
* error range: cluster-robust over the calendar quarter of the entry;
* pass mark per key (``Z`` standard errors because ``len(KEYS)`` keys are tried): in the test
  period at least ``MIN_TRADES`` trades, a mean of at least ``MIN_MEAN_R`` and the mean excess
  less ``Z`` standard errors above zero; held back, the mean and the mean excess above zero.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from app.backtesting.cost_model import CostModel, with_etoro_trade_fees
from app.backtesting.engine import BacktestEngine, EngineConfig
from app.backtesting.metrics import bars_per_year_for
from app.backtesting.strategy_selection import strategy_kwargs_for
from app.strategies import get_strategy, get_strategy_specs
from app.universe.us_stocks import ADDITIONAL_LIQUID_US_100, DEFAULT_TOP_100_US

NEW_YORK = ZoneInfo("America/New_York")
TIMEFRAME = "1d"
# The 22 stocks the bot trades (the list the earnings probe printed on 2026-12-12).
OWN_STOCKS: tuple[str, ...] = (
    "AAPL", "ADBE", "AMD", "AMZN", "AVGO", "BAC", "COST", "CRM", "CSCO", "DIS", "GOOGL",
    "INTC", "JPM", "META", "MSFT", "NFLX", "NVDA", "PYPL", "QCOM", "TSLA", "WMT", "XOM",
)
SAME_COMPANY = frozenset({"GOOG"})  # one company with GOOGL, which the bot trades
# Daily strategies that cannot trade from one stock's bars, and why.
LEFT_OUT_KEYS = {
    "pairs_stat_arb": "needs a second stock",
    "post_earnings_drift": "has no earnings source",
}
KEYS: tuple[str, ...] = (
    "atr_donchian_trend_breakout", "connors_rsi2_reversion", "ema_trend_stack",
    "inside_bar_narrow_range_breakout", "ma_crossover", "mean_reversion", "momentum_breakout",
    "multi_timeframe_trend_pullback", "overnight_drift", "pullback_trend",
    "regime_aligned_trend_continuation", "regime_filtered_mean_reversion",
    "relative_strength_momentum", "rsi_trend_continuation", "rsi_vwap_ema_confluence",
    "trend_following", "volatility_contraction_breakout",
)
FIRST_BAR = date(2005, 1, 3)
HELD_BACK_FROM = date(2023, 12, 1)
WARMUP_BARS = 250
MIN_TEST_BARS = 500
MAX_MISSING_SHARE = 0.01
START_CASH = 10_000.0
RISK_PCT = 1.0
MIN_TRADES = 200
MIN_MEAN_R = 0.03
Z = 3.0  # standard errors: one chance in twenty over the whole family of keys
Z95 = 1.96  # shown beside it, for one key read alone
TEST, HELD_BACK = "test", "held_back"
# Sessions added to the open-to-open count, by how the engine closed the trade.
_EXIT_SESSIONS = {
    "stop_loss": 0.5,  # inside the exit bar
    "take_profit": 0.5,
    "time_stop": 0.0,  # at the exit bar's open
    "strategy_exit": 0.0,
    "end_of_data": 1.0,  # at the last bar's close
}


class Unreadable(ValueError):
    """A stock's price history that the study leaves out (the message says why)."""


def outside_stocks() -> list[str]:
    """The repository's list less the bot's own stocks and ``SAME_COMPANY``, in its order."""

    seen: set[str] = set()
    out: list[str] = []
    for symbol in [*DEFAULT_TOP_100_US, *ADDITIONAL_LIQUID_US_100]:
        if symbol in seen or symbol in OWN_STOCKS or symbol in SAME_COMPANY:
            continue
        seen.add(symbol)
        out.append(symbol)
    return out


def yahoo_symbol(symbol: str) -> str:
    return symbol.upper().replace(".", "-")


def bars_from_chart(payload: dict[str, Any], *, today: date) -> tuple[pd.DataFrame, dict[str, int]]:
    """Yahoo's chart answer as the engine's frame (``timestamp`` in UTC, ``open``, ``high``,
    ``low``, ``close``, ``volume``, and the New York ``date``), prices scaled by the adjusted
    close over the close, sessions from ``FIRST_BAR`` to the day before ``today``.

    Also returns the counts the log needs: ``missing`` bars dropped for a missing price,
    ``widened`` bars whose high or low did not contain the open and close after scaling,
    ``volume_missing`` bars given a volume of 0. Raises ``Unreadable`` for a history the
    study leaves out."""

    try:
        result = payload["chart"]["result"][0]
        stamps = list(result["timestamp"])
        quote = result["indicators"]["quote"][0]
        adjusted = list(result["indicators"]["adjclose"][0]["adjclose"])
        columns = {name: list(quote[name]) for name in ("open", "high", "low", "close", "volume")}
    except (KeyError, IndexError, TypeError) as exc:
        raise Unreadable(f"not a chart answer: {type(exc).__name__}") from exc
    if any(len(values) != len(stamps) for values in [adjusted, *columns.values()]):
        raise Unreadable("columns of different lengths")

    rows: list[dict[str, Any]] = []
    missing = volume_missing = total = 0
    for index, stamp in enumerate(stamps):
        day = datetime.fromtimestamp(int(stamp), NEW_YORK).date()
        if day < FIRST_BAR or day >= today:
            continue
        total += 1
        prices = [columns[name][index] for name in ("open", "high", "low", "close")] + [adjusted[index]]
        if any(value is None or (isinstance(value, float) and math.isnan(value)) for value in prices):
            missing += 1
            continue
        open_, high, low, close, adj = (float(value) for value in prices)
        if min(open_, high, low, close, adj) <= 0:
            raise Unreadable(f"a price at or below zero on {day.isoformat()}")
        if day.weekday() >= 5:
            raise Unreadable(f"a bar dated on a weekend: {day.isoformat()}")
        volume = columns["volume"][index]
        if volume is None or (isinstance(volume, float) and math.isnan(volume)):
            volume_missing += 1
            volume = 0.0
        factor = adj / close
        rows.append(
            {"date": day, "open": open_ * factor, "high": high * factor, "low": low * factor,
             "close": adj, "volume": float(volume)}
        )
    if not rows:
        raise Unreadable("no bars")
    if missing > MAX_MISSING_SHARE * total:
        raise Unreadable(f"{missing} of {total} bars miss a price")
    frame = pd.DataFrame(rows)
    if frame["date"].duplicated().any():
        raise Unreadable("two bars on one date")
    frame = frame.sort_values("date").reset_index(drop=True)
    top = frame[["open", "close"]].max(axis=1)
    bottom = frame[["open", "close"]].min(axis=1)
    tolerance = 1e-9 * frame["close"]
    widened = int(((frame["high"] < top - tolerance) | (frame["low"] > bottom + tolerance)).sum())
    frame["high"] = frame[["high"]].join(top.rename("top")).max(axis=1)
    frame["low"] = frame[["low"]].join(bottom.rename("bottom")).min(axis=1)
    frame["timestamp"] = [pd.Timestamp(day, tz=NEW_YORK).tz_convert("UTC") for day in frame["date"]]
    counts = {"bars": len(frame), "missing": missing, "widened": widened, "volume_missing": volume_missing}
    return frame[["timestamp", "date", "open", "high", "low", "close", "volume"]], counts


def engine_config() -> EngineConfig:
    """The bot's daily evidence run (app/backtesting/batch.py for ``1d``): no session-end
    flatten, no stop floor, no entry delay, eToro's stock fee on the default cost model."""

    return EngineConfig(
        initial_cash=START_CASH,
        risk_per_trade_pct=RISK_PCT,
        bars_per_year=bars_per_year_for(TIMEFRAME),
        cost_model=with_etoro_trade_fees(CostModel(), crypto=False),
    )


def strategy_for(key: str, settings: Any) -> Any:
    """``key`` built as the batch backtest builds it for the daily timeframe."""

    spec = next(spec for spec in get_strategy_specs(timeframe=TIMEFRAME) if spec.name == key)
    return get_strategy(spec.name, **strategy_kwargs_for(settings, spec))


def period_frame(frame: pd.DataFrame, period: str) -> tuple[pd.DataFrame, int] | None:
    """The bars a period's run is given and the index of its first traded bar, or None when
    the stock has no run in that period. The test period gets the bars before
    ``HELD_BACK_FROM`` and nothing else."""

    if period == TEST:
        data = frame.loc[frame["date"] < HELD_BACK_FROM].reset_index(drop=True)
        if len(data) < MIN_TEST_BARS:
            return None
        return data, WARMUP_BARS
    if period != HELD_BACK:
        raise ValueError(f"unknown period: {period}")
    data = frame.reset_index(drop=True)
    later = data.index[data["date"] >= HELD_BACK_FROM]
    if len(later) == 0:
        return None
    first = max(int(later[0]), WARMUP_BARS)
    if first >= len(data):
        return None
    return data, first


def run_stock(
    frame: pd.DataFrame,
    key: str,
    period: str,
    *,
    symbol: str,
    settings: Any = None,
    strategy_factory: Callable[[], Any] | None = None,
) -> list[dict[str, Any]] | None:
    """One key on one stock over one period: its trades, each with its result and its excess
    in R. None when the stock has no run in that period. ``strategy_factory`` replaces the
    key's strategy (tests)."""

    cut = period_frame(frame, period)
    if cut is None:
        return None
    data, first = cut
    if strategy_factory is None and settings is None:
        raise ValueError("settings are needed to build the key's strategy")
    strategy = strategy_factory() if strategy_factory is not None else strategy_for(key, settings)
    result = BacktestEngine(config=engine_config()).run(
        symbol=symbol,
        strategy=strategy,
        data=data[["timestamp", "open", "high", "low", "close", "volume"]].copy(),
        file_path=f"research:wide_universe:{period}",
        trade_window_start=data["timestamp"].iloc[first],
    )
    closes = data["close"].astype("float64")
    daily = closes.pct_change().iloc[first:]
    drift = float(daily.mean()) if len(daily) else 0.0
    index_of = {pd.Timestamp(stamp).value: position for position, stamp in enumerate(data["timestamp"])}
    cash = START_CASH
    trades: list[dict[str, Any]] = []
    for trade in result.trades:
        entry, exit_ = (index_of[pd.Timestamp(trade[name]).value] for name in ("entry_time", "exit_time"))
        sessions = (exit_ - entry) + _EXIT_SESSIONS[trade["reason"]]
        risk = cash * RISK_PCT / 100.0
        pnl = float(trade["pnl_usd"])
        drift_usd = float(trade["notional_usd"]) * ((1.0 + drift) ** sessions - 1.0)
        day = data["date"].iloc[entry]
        trades.append(
            {
                "symbol": symbol,
                "key": key,
                "entry": day.isoformat(),
                "quarter": f"{day.year}Q{(day.month - 1) // 3 + 1}",
                "reason": trade["reason"],
                "sessions": sessions,
                "r": pnl / risk,
                "excess_r": (pnl - drift_usd) / risk,
                "financing_r": float(trade.get("financing_usd", 0.0) or 0.0) / risk,
            }
        )
        cash += pnl
    return trades


def _clustered(values: list[float], clusters: list[str]) -> tuple[float, float | None]:
    """The mean and its cluster-robust standard error (None with fewer than two clusters)."""

    count = len(values)
    mean = sum(values) / count
    sums: dict[str, float] = {}
    for value, cluster in zip(values, clusters, strict=True):
        sums[cluster] = sums.get(cluster, 0.0) + (value - mean)
    groups = len(sums)
    if groups < 2:
        return mean, None
    variance = (groups / (groups - 1)) * sum(total * total for total in sums.values()) / (count * count)
    return mean, math.sqrt(variance)


def key_figures(trades: list[dict[str, Any]], *, period: str) -> dict[str, Any]:
    """One key's pooled figures over its trades in one period, and its mark for that period
    (compared on the unrounded figures)."""

    count = len(trades)
    figures: dict[str, Any] = {"trades": count}
    if count == 0:
        figures["mark"] = {"passed": False}
        return figures
    quarters = [trade["quarter"] for trade in trades]
    mean, error = _clustered([trade["r"] for trade in trades], quarters)
    excess, excess_error = _clustered([trade["excess_r"] for trade in trades], quarters)
    figures.update(
        {
            "stocks": len({trade["symbol"] for trade in trades}),
            "quarters": len(set(quarters)),
            "mean_r": round(mean, 4),
            "se_r": None if error is None else round(error, 4),
            "excess_r": round(excess, 4),
            "se_excess_r": None if excess_error is None else round(excess_error, 4),
            "share_gaining": round(sum(trade["r"] > 0 for trade in trades) / count, 3),
            "mean_sessions": round(sum(trade["sessions"] for trade in trades) / count, 2),
            "mean_financing_r": round(sum(trade["financing_r"] for trade in trades) / count, 4),
        }
    )
    for name, centre, spread in (("r", mean, error), ("excess_r", excess, excess_error)):
        for label, width in (("range95", Z95), ("range_family", Z)):
            figures[f"{name}_{label}"] = (
                None if spread is None else [round(centre - width * spread, 4), round(centre + width * spread, 4)]
            )
    if period == TEST:
        mark = {
            "enough_trades": count >= MIN_TRADES,
            "mean_at_least_floor": mean >= MIN_MEAN_R,
            "excess_clear_of_zero": excess_error is not None and excess - Z * excess_error > 0,
        }
        figures["clearly_losing"] = error is not None and mean + Z * error < 0
    else:
        mark = {"mean_positive": mean > 0, "excess_positive": excess > 0}
    mark["passed"] = all(mark.values())
    figures["mark"] = mark
    return figures


def study(
    test: dict[str, list[dict[str, Any]]],
    held_back: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Every key's figures. Without ``held_back`` (the held-back trades by key) the held-back
    period stays unread. With it every key's held-back figures are shown, for the record, and a
    key passes only when it met the test-period mark and meets the held-back one."""

    keys: dict[str, Any] = {}
    for key in KEYS:
        entry: dict[str, Any] = {TEST: key_figures(test.get(key, []), period=TEST)}
        if held_back is not None:
            entry[HELD_BACK] = key_figures(held_back.get(key, []), period=HELD_BACK)
            entry["passed"] = bool(entry[TEST]["mark"]["passed"] and entry[HELD_BACK]["mark"]["passed"])
        keys[key] = entry
    out: dict[str, Any] = {
        "rule": {
            "keys": len(KEYS), "z": Z, "min_trades": MIN_TRADES, "min_mean_r": MIN_MEAN_R,
            "held_back_from": HELD_BACK_FROM.isoformat(), "warmup_bars": WARMUP_BARS,
        },
        "keys": keys,
        "met_test_mark": [key for key in KEYS if keys[key][TEST]["mark"]["passed"]],
        "clearly_losing": [key for key in KEYS if keys[key][TEST].get("clearly_losing")],
    }
    if held_back is not None:
        out["passed_keys"] = [key for key in KEYS if keys[key]["passed"]]
        out["passed"] = bool(out["passed_keys"])
    return out


__all__ = [
    "FIRST_BAR", "HELD_BACK", "HELD_BACK_FROM", "KEYS", "LEFT_OUT_KEYS", "MIN_MEAN_R", "MIN_TEST_BARS",
    "MIN_TRADES", "OWN_STOCKS", "TEST", "WARMUP_BARS", "Z", "Unreadable", "bars_from_chart",
    "engine_config", "key_figures", "outside_stocks", "period_frame", "run_stock", "strategy_for",
    "study", "yahoo_symbol",
]
