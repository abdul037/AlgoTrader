"""The real-money trial's own trades on past prices (OPS_LOG 2026-12-26, "the trial's trades").

RESEARCH ONLY, run by hand; nothing the bot runs imports it. It answers one question before any
real money: do the trades app/broker/etoro_live_trial.py would copy make money after eToro's costs?

Candidate 5 (app/research/wide_universe.py) tested these two keys with their full signals only. The
practice lane, and so the trial, also takes their "weak" signals (a breakout whose volume did not
confirm), which no backtest had switched on, and the copy refuses chased moves. Here:

* signals: both keys as the bot builds them, weak ones on, each made from the last 400 daily bars;
  a weak one only for the reasons the bot allows;
* copy rules that can be read from a stock's own bars: no chase (rise over 20 sessions, RSI, one-year
  closing high) and a stop at most 8% away, by the mirror's own functions;
* one position a stock at a time (the inside-bar key first when both fire), bought at the next open,
  closed at its stop or target by the bot's own backtest engine;
* a result in R: the change in price over the planned distance to the stop, less eToro's costs as it
  quoted them on 2026-12-26: 0.165% of the position each way, and at 2x 0.029% a night;
* the control for a list of stocks picked today: candidate 5's (each trade against the stock's own
  average drift over the same time). SPY over the same days is shown beside it.

NOT covered: the planner's "buy now" label (the trial would drop it), the scan's score, the 22 stocks
the bot trades (a list picked with hindsight), and an entry later than the next open.
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from app.backtesting.cost_model import CostModel
from app.backtesting.engine import BacktestEngine, EngineConfig
from app.broker.etoro_live_mirror import (
    HARD_MAX_STOP_DISTANCE_PCT,
    extension_blockers,
    stop_distance_pct,
)
from app.research import wide_universe as wide
from app.screener.extension import entry_extension

KEYS = ("inside_bar_narrow_range_breakout", "momentum_breakout")
COST_EACH_WAY = 0.00165  # $1.50 and $0.15 of spread on $1,000
NIGHT_AT_2X = 0.00029  # $0.29 a night on $1,000; three nights over a weekend
Z = 2.0  # one set of trades is judged, not a family of keys
_NARROW, _ROLLING = 7, 20  # the inside-bar key's and momentum_breakout's own windows

GROSS = EngineConfig(  # no cost inside the engine: costs are taken off each trade afterwards
    initial_cash=wide.START_CASH,
    risk_per_trade_pct=wide.RISK_PCT,
    cost_model=CostModel(spread_bps=0.0, extended_hours_spread_bps=0.0, overnight_fee_daily_pct=0.0, min_position_usd=0.0),
)


def possible_bars(data: pd.DataFrame) -> dict[str, pd.Series]:
    """The bars on which each key can signal at all, from the first conditions of its own code, so
    that it need not run on the others. The inside-bar key: a close over the high of the bar before,
    which was narrow (0.75 of the median range of the 7 bars up to it) or inside the one before it.
    Momentum: a close beyond the 20 bars before."""

    close, high, low = (data[name].astype("float64") for name in ("close", "high", "low"))
    reach = high - low
    narrow = reach <= reach.rolling(_NARROW).median() * 0.75 * (1.0 + 1e-9)
    inside = (high <= high.shift(1)) & (low >= low.shift(1))
    return {
        KEYS[0]: (close > high.shift(1)) & (narrow | inside).shift(1, fill_value=False),
        KEYS[1]: (close > high.rolling(_ROLLING).max().shift(1)) | (close < low.rolling(_ROLLING).min().shift(1)),
    }


def signals_for(data: pd.DataFrame, first: int, settings: Any, *, symbol: str) -> dict[str, dict[int, Any]]:
    """Each key's signals by bar, weak ones included, on the bars the live scan would show it."""

    possible, bars = possible_bars(data), data[wide.BAR_COLUMNS]
    signals: dict[str, dict[int, Any]] = {key: {} for key in KEYS}
    for key in KEYS:
        strategy = wide.strategy_for(key, settings)
        strategy._paper_weak_signal_enabled = True
        strategy._paper_weak_signal_min_reward_to_risk = settings.paper_supervised_weak_valid_min_reward_to_risk
        for index in range(first, len(bars)):
            if possible[key].iloc[index]:
                shown = bars.iloc[max(0, index + 1 - wide.LIVE_BARS): index + 1].reset_index(drop=True)
                signal = strategy.generate_signal(shown, symbol)
                if signal is not None:
                    signals[key][index] = signal
    return signals


def is_weak(signal: Any) -> bool:
    return (signal.metadata or {}).get("source") == "supervised_weak_valid"


def refusals(signal: Any, shown: pd.DataFrame, allowed: set[str]) -> list[str]:
    """Why the trial would not copy a long signal, by the rules a stock's own bars can answer."""

    reasons = extension_blockers(entry_extension(shown, timeframe=wide.TIMEFRAME), wide.TIMEFRAME)
    distance = stop_distance_pct(signal.price, signal.stop_loss)
    if distance is None or distance > HARD_MAX_STOP_DISTANCE_PCT:
        reasons.append("stop_too_far")
    if is_weak(signal) and not {str(r).lower() for r in signal.metadata["weak_signal_reasons"]} <= allowed:
        reasons.append("weak_reason_not_allowed")
    return reasons


def _longs(signals: dict[str, dict[int, Any]]) -> dict[int, tuple[str, Any]]:
    """One long a bar, the first key of ``KEYS`` when both fire."""

    out: dict[int, tuple[str, Any]] = {}
    for key in KEYS:
        for index, signal in signals[key].items():
            if signal.action.value == "buy" and signal.stop_loss and signal.take_profit:
                out.setdefault(index, (key, signal))
    return out


def trades_of(
    data: pd.DataFrame, first: int, longs: dict[int, tuple[str, Any]], *, symbol: str, spy: pd.DataFrame
) -> list[dict[str, Any]]:
    """The engine's trades from ``longs``, each with its results in R."""

    result = BacktestEngine(config=GROSS).run(
        symbol=symbol,
        strategy=wide._Replay("trial", {index: signal for index, (_, signal) in longs.items()}),
        data=data[wide.BAR_COLUMNS].copy(),
        file_path="research:trial_trades",
        trade_window_start=data["timestamp"].iloc[first],
    )
    opens, closes = data["open"].astype("float64"), data["close"].astype("float64")
    drift = float(closes.pct_change().iloc[first:].mean())
    day_drift = float((closes / opens - 1.0).iloc[first:].mean())
    index_of = {pd.Timestamp(stamp).value: at for at, stamp in enumerate(data["timestamp"])}
    rows = []
    for trade in result.trades:
        entry, exit_ = (index_of[pd.Timestamp(trade[name]).value] for name in ("entry_time", "exit_time"))
        key, signal = longs[entry - 1]
        distance = stop_distance_pct(signal.price, signal.stop_loss) / 100.0
        part = wide._EXIT_SESSIONS[trade["reason"]]
        if trade["reason"] in ("stop_loss", "take_profit") and wide._at_the_open(trade, float(opens.iloc[exit_]), 0.0):
            part = 0.0
        ratio = float(trade["exit_price"]) / float(trade["entry_price"])
        growth = (1.0 + drift) ** (exit_ - entry) * (1.0 + day_drift) ** part
        day, last = data["date"].iloc[entry], data["date"].iloc[exit_]
        nights = (last - day).days
        cost = 2.0 * COST_EACH_WAY / distance
        market = _spy(spy, day, last, at_open=part == 0.0)
        rows.append(
            {
                "symbol": symbol,
                "key": key,
                "weak": is_weak(signal),
                "entry": day.isoformat(),
                "quarter": f"{day.year}Q{(day.month - 1) // 3 + 1}",
                "reason": trade["reason"],
                "sessions": exit_ - entry + part,
                "stop_pct": distance * 100.0,
                "gross_r": (ratio - 1.0) / distance,
                "r": (ratio - 1.0) / distance - cost,
                "r_2x": (ratio - 1.0) / distance - cost - NIGHT_AT_2X * nights / distance,
                "excess_r": (ratio / growth - 1.0) / distance - cost,
                "spy_r": None if market is None else market / distance,
            }
        )
    return rows


def _spy(spy: pd.DataFrame, day: Any, last: Any, *, at_open: bool) -> float | None:
    """SPY's change from the entry day's open to the exit (its open, or that day's close)."""

    if day not in spy.index or last not in spy.index:
        return None
    return float(spy.at[last, "open" if at_open else "close"]) / float(spy.at[day, "open"]) - 1.0


def run_stock(frame: pd.DataFrame, period: str, *, symbol: str, settings: Any, spy: pd.DataFrame) -> dict[str, Any] | None:
    """One stock in one period: the trial's trades, the same without the copy rules, how many
    signals each rule refused, and candidate 5's own reading of the full signals (a check of this
    harness against its published figures)."""

    cut = wide.period_frame(frame, period)
    if cut is None:
        return None
    data, first = cut
    signals = signals_for(data, first, settings, symbol=symbol)
    longs = _longs(signals)
    allowed = {str(reason).lower() for reason in settings.paper_supervised_weak_valid_allowed_reasons}
    refused: dict[str, int] = {}
    kept: dict[int, tuple[str, Any]] = {}
    for index, (key, signal) in longs.items():
        shown = data[wide.BAR_COLUMNS].iloc[max(0, index + 1 - wide.LIVE_BARS): index + 1]
        reasons = refusals(signal, shown, allowed)
        for reason in reasons:
            refused[reason] = refused.get(reason, 0) + 1
        if not reasons:
            kept[index] = (key, signal)
    out: dict[str, Any] = {
        "signals": len(longs), "kept": len(kept), "refused": refused,
        "trial": trades_of(data, first, kept, symbol=symbol, spy=spy),
        "without_copy_rules": trades_of(data, first, longs, symbol=symbol, spy=spy),
        "candidate_5": {},
    }
    config = wide.engine_config()
    for key in KEYS:
        full = {index: signal for index, signal in signals[key].items() if not is_weak(signal)}
        result = BacktestEngine(config=config).run(
            symbol=symbol, strategy=wide._Replay(key, full), data=data[wide.BAR_COLUMNS].copy(),
            file_path="research:trial_trades:check", trade_window_start=data["timestamp"].iloc[first],
        )
        half = config.cost_model.half_spread_fraction()
        out["candidate_5"][key] = [
            row["r"] for row in wide._rows(result, data, first, key=key, symbol=symbol, half_spread=half)
        ]
    return out


def figures(trades: list[dict[str, Any]]) -> dict[str, Any]:
    """A set's pooled figures; errors are clustered by the calendar quarter of the entry."""

    count = len(trades)
    out: dict[str, Any] = {"trades": count}
    if count == 0:
        return out
    quarters = [trade["quarter"] for trade in trades]
    out.update(stocks=len({t["symbol"] for t in trades}), quarters=len(set(quarters)))
    for name in ("gross_r", "r", "r_2x", "excess_r"):
        mean, error = wide._clustered([trade[name] for trade in trades], quarters)
        out[name] = {"mean": mean, "se": error}
    market = [trade["spy_r"] for trade in trades if trade["spy_r"] is not None]
    out["spy_r"] = sum(market) / len(market) if market else None
    out["share_gaining"] = sum(t["r"] > 0 for t in trades) / count
    out["mean_sessions"] = sum(t["sessions"] for t in trades) / count
    out["median_stop_pct"] = float(pd.Series([t["stop_pct"] for t in trades]).median())
    out["worst_r"] = min(t["r"] for t in trades)
    out["best_r"] = max(t["r"] for t in trades)
    out["share_losing_over_1_5r"] = sum(t["r"] < -1.5 for t in trades) / count
    out["share_losing_over_2r"] = sum(t["r"] < -2.0 for t in trades) / count
    return out


def mark(shown: dict[str, Any], period: str) -> dict[str, Any]:
    """The pass mark fixed in OPS_LOG before the run, on unrounded figures, at 1x."""

    if not shown["trades"]:
        return {"passed": False}
    mean, excess, error = shown["r"]["mean"], shown["excess_r"]["mean"], shown["excess_r"]["se"]
    if period == wide.TEST:
        parts = {
            "enough_trades": shown["trades"] >= wide.MIN_TRADES,
            "enough_quarters": shown["quarters"] >= wide.MIN_QUARTERS,
            "mean_at_least_0_03r": mean >= wide.MIN_MEAN_R,
            "lead_over_the_stock_clear_of_zero": error is not None and excess - Z * error > 0,
        }
    else:
        parts = {"mean_positive": mean > 0, "lead_over_the_stock_positive": excess > 0}
    return {**parts, "passed": all(parts.values())}


def report(stocks: dict[str, dict[str, Any]], period: str) -> dict[str, Any]:
    """The judged set (``trial``) with its mark, then everything shown beside it."""

    trial = [trade for result in stocks.values() for trade in result["trial"]]
    loose = [trade for result in stocks.values() for trade in result["without_copy_rules"]]
    shown = figures(trial)
    refused: dict[str, int] = {}
    for result in stocks.values():
        for reason, count in result["refused"].items():
            refused[reason] = refused.get(reason, 0) + count
    checks = {}
    for key in KEYS:
        values = [r for result in stocks.values() for r in result["candidate_5"][key]]
        checks[key] = {"trades": len(values), "mean_r": sum(values) / len(values) if values else None}
    return {
        "period": period,
        "stocks_run": len(stocks),
        "signals": sum(result["signals"] for result in stocks.values()),
        "copyable": sum(result["kept"] for result in stocks.values()),
        "refused": refused,
        "trial": shown,
        "mark": mark(shown, period),
        "by_part": {
            f"{key} {name}": figures([t for t in trial if t["key"] == key and t["weak"] is weak])
            for key in KEYS
            for name, weak in (("full", False), ("weak", True))
        },
        "without_copy_rules": figures(loose),
        "candidate_5_check": checks,
    }
