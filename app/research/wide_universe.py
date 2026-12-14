"""The bot's daily strategies on stocks outside its universe (roadmap stage 3, candidate 5).

RESEARCH ONLY, and offline: nothing here is imported by the bot, scheduled, stored or read by a
gate, a verdict, a paper rule or an eToro rule. ``scripts/research_wide_universe.py`` fetches
the prices and runs it in a work session.

Fixed in OPS_LOG on 2026-12-12 before any price or result was seen (the first entry, then the
readings fixed after the independent review, still before any run), and implemented exactly:

* stocks: the repository's own 200-stock list less the 22 the bot trades and less GOOG;
* prices: Yahoo daily bars from ``FIRST_BAR``, sessions before the day of the gathering, the
  open, high, low and close scaled by the adjusted close over the close; the test period's run
  is parsed from its own bars alone, the held-back run from the whole history (its earlier bars
  are its warm-up) with the missing-price rule judged on its own bars;
* engine and costs: the bot's daily evidence run unchanged (``BacktestEngine``, $10,000, 1% risk
  a trade, eToro's fee on the default cost model), each stock run straight through instead of
  being cut at the end of 14-day folds;
* what a strategy is shown: the last ``LIVE_BARS`` bars on every bar, as the live scan shows
  it (two keys read a volume-weighted price that runs from the first bar they are shown);
* keys: the daily strategies that can trade from one stock's bars (``KEYS``);
* periods: the test period is the bars before ``HELD_BACK_FROM`` (the first ``WARMUP_BARS`` are
  warm-up); the held-back period trades from ``HELD_BACK_FROM`` with the earlier bars as warm-up;
* a trade's result in R: its dollars over 1% of the account before its entry;
* the control for survivors: each trade's excess is its end value discounted by the stock's own
  average daily return over the traded bars for each whole session held (open to open) and by
  its own average open-to-close return for the part of the exit day held, less the position's
  size (discounting, not subtracting: subtracting is not neutral when winners and losers are
  held for different lengths; the exit day apart: most of these stocks' drift comes overnight);
* error range: cluster-robust over the calendar quarter of the entry;
* pass mark per key (``Z`` standard errors because ``len(KEYS)`` keys are tried): in the test
  period at least ``MIN_TRADES`` trades in at least ``MIN_QUARTERS`` quarters, a mean of at
  least ``MIN_MEAN_R`` and the mean excess less ``Z`` standard errors above zero; held back, the
  mean and the mean excess above zero. A key is clearly losing when it has the trades and
  quarters the mark asks for and its mean plus ``Z`` standard errors is below zero.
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
from app.indicators import precomputed_indicators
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
LIVE_BARS = 400  # the daily bars the live scan shows a strategy (app/screener/service_backtests.py)
MAX_MISSING_SHARE = 0.01
MAX_SESSION_MOVE = 10.0  # a price ten times, or a tenth of, the one beside it is not a price
# A price this many times both of its neighbours, or this fraction of both, is a one-session
# glitch (a day left out of a split adjustment, a bad open), not a move: the stock is left out.
SPIKE = 1.8
WARNED_PCT = 75.0  # the engine's own warning: a trade over +75% not closed at its target
START_CASH = 10_000.0
RISK_PCT = 1.0
MIN_TRADES = 200
MIN_QUARTERS = 20
MIN_MEAN_R = 0.03
Z = 3.0  # standard errors: one chance in twenty over the whole family of keys
Z95 = 1.96  # shown beside it, for one key read alone
TEST, HELD_BACK = "test", "held_back"
BAR_COLUMNS = ["timestamp", "open", "high", "low", "close", "volume"]
# Sessions added to the open-to-open count, by how the engine closed the trade. A stop or a
# target reached inside the exit bar adds half a session; one already reached at that bar's
# open adds none (``_at_the_open``).
_EXIT_SESSIONS = {
    "stop_loss": 0.5,
    "take_profit": 0.5,
    "time_stop": 0.0,  # at the exit bar's open
    "strategy_exit": 0.0,
    "end_of_data": 1.0,  # at the last bar's close
}  # the part of the exit day held: discounted at the stock's open-to-close mean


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


def _number(value: Any) -> float | None:
    """``value`` as a finite number, or None (missing, not a number, infinite)."""

    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def bars_from_chart(
    payload: dict[str, Any], *, today: date, until: date | None = None, judged_from: date | None = None
) -> tuple[pd.DataFrame, dict[str, int]]:
    """Yahoo's chart answer as the engine's frame (``timestamp`` in UTC, ``open``, ``high``,
    ``low``, ``close``, ``volume``, and the New York ``date``), prices scaled by the adjusted
    close over the close, sessions from ``FIRST_BAR`` to the day before ``today`` (and before
    ``until`` when given: the test period is read from its own bars alone, so a fault in a later
    bar cannot leave a stock out of it). ``judged_from``: the missing-price rule counts only the
    bars from that day (the held-back period's, when its run reads the whole history).

    Left out (``Unreadable``): a bar dated on a weekend, a price at or below zero, too many bars
    without a price, two bars on one date, a close or an open ten times or a tenth of the close
    before it (or an open against its own close), and a one-session glitch: a close ``SPIKE``
    times both closes beside it (or a ``SPIKE``-th of both), or an open ``SPIKE`` times the
    close before it and its own close (or a ``SPIKE``-th of both). A high ten times the higher
    of the bar's open and close, or a low a tenth of the lower, is a bad print: it is set to
    that open or close and counted (``bad_prints``), and the stock is kept.

    Also returns the counts the log needs: ``missing`` bars dropped for a missing price,
    ``widened`` bars whose high or low did not contain the open and close after scaling,
    ``bad_prints`` and ``volume_missing`` (a missing or negative volume, set to 0)."""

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

    end = today if until is None else min(today, until)
    rows: list[dict[str, Any]] = []
    missing = volume_missing = judged_missing = judged_total = 0
    judged = judged_from or FIRST_BAR
    for index, stamp in enumerate(stamps):
        try:
            day = datetime.fromtimestamp(int(stamp), NEW_YORK).date()
        except (TypeError, ValueError, OverflowError, OSError) as exc:
            raise Unreadable(f"a stamp that is not a time: {type(exc).__name__}") from exc
        if day < FIRST_BAR or day >= end:
            continue
        if day.weekday() >= 5:
            raise Unreadable(f"a bar dated on a weekend: {day.isoformat()}")
        counted = day >= judged
        judged_total += counted
        prices = [_number(columns[name][index]) for name in ("open", "high", "low", "close")]
        prices.append(_number(adjusted[index]))
        if any(value is None for value in prices):
            missing += 1
            judged_missing += counted
            continue
        open_, high, low, close, adj = prices
        if min(open_, high, low, close, adj) <= 0:
            raise Unreadable(f"a price at or below zero on {day.isoformat()}")
        volume = _number(columns["volume"][index])
        if volume is None or volume < 0:
            volume_missing += 1
            volume = 0.0
        factor = adj / close
        rows.append(
            {"date": day, "open": open_ * factor, "high": high * factor, "low": low * factor,
             "close": adj, "volume": volume}
        )
    if not rows:
        raise Unreadable("no bars")
    if judged_missing > MAX_MISSING_SHARE * judged_total:
        raise Unreadable(f"{judged_missing} of {judged_total} bars miss a price")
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
    _screen(frame)
    bad_high = frame["high"] > MAX_SESSION_MOVE * top
    bad_low = frame["low"] < bottom / MAX_SESSION_MOVE
    frame.loc[bad_high, "high"] = top[bad_high]
    frame.loc[bad_low, "low"] = bottom[bad_low]
    frame["timestamp"] = [pd.Timestamp(day, tz=NEW_YORK).tz_convert("UTC") for day in frame["date"]]
    counts = {
        "bars": len(frame), "missing": missing, "widened": widened,
        "bad_prints": int((bad_high | bad_low).sum()), "volume_missing": volume_missing,
    }
    return frame[["timestamp", "date", "open", "high", "low", "close", "volume"]], counts


def _screen(frame: pd.DataFrame) -> None:
    """Leave the stock out (``Unreadable``) for a close or an open that is not a price: ten
    times or a tenth of the close before it (an open also against its own close), or a
    one-session glitch at ``SPIKE``. ``frame`` is sorted by date."""

    close, open_ = frame["close"], frame["open"]
    before, after = close.shift(1), close.shift(-1)
    step = close / before
    gap, inside = open_ / before, open_ / close
    wild = (
        (step > MAX_SESSION_MOVE) | (step < 1.0 / MAX_SESSION_MOVE)
        | (gap > MAX_SESSION_MOVE) | (gap < 1.0 / MAX_SESSION_MOVE)
        | (inside > MAX_SESSION_MOVE) | (inside < 1.0 / MAX_SESSION_MOVE)
    )
    if wild.any():
        raise Unreadable(f"a price ten times or a tenth of the one beside it on {frame['date'][wild].iloc[0].isoformat()}")
    neighbours_high = pd.concat([before, after], axis=1).max(axis=1, skipna=False)
    neighbours_low = pd.concat([before, after], axis=1).min(axis=1, skipna=False)
    open_high = pd.concat([before, close], axis=1).max(axis=1, skipna=False)
    open_low = pd.concat([before, close], axis=1).min(axis=1, skipna=False)
    spike = (
        (close > SPIKE * neighbours_high) | (close < neighbours_low / SPIKE)
        | (open_ > SPIKE * open_high) | (open_ < open_low / SPIKE)
    )
    if spike.any():
        raise Unreadable(f"a one-session glitch on {frame['date'][spike].iloc[0].isoformat()}")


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


class _Replay:
    """Hands the engine the signals worked out beforehand, by the bar each was made on."""

    required_bars = 1

    def __init__(self, name: str, signals: dict[int, Any]) -> None:
        self.name = name
        self.signals = signals

    def generate_signal(self, data: pd.DataFrame, symbol: str) -> Any:
        return self.signals.get(len(data) - 1)


def signals_for(
    data: pd.DataFrame, first: int, strategies: dict[str, Any], *, symbol: str
) -> tuple[dict[str, dict[int, Any]], dict[str, str]]:
    """Every strategy's signal on every traded bar, each made from the last ``LIVE_BARS`` bars
    up to that bar, in bar order (what the engine would ask for bar by bar). The indicators of
    one bar's view are worked out once and shared by the strategies, through the repository's
    own cache. A strategy that raises is stopped and named in the second value."""

    bars = data[BAR_COLUMNS]
    signals: dict[str, dict[int, Any]] = {key: {} for key in strategies}
    errors: dict[str, str] = {}
    for index in range(first, len(bars)):
        shown = bars.iloc[max(0, index + 1 - LIVE_BARS): index + 1].reset_index(drop=True)
        with precomputed_indicators(shown):
            for key, strategy in strategies.items():
                if key in errors:
                    continue
                try:
                    signal = strategy.generate_signal(shown.copy(), symbol)  # its own copy, as the engine's slice is
                except Exception as exc:  # noqa: BLE001 - one key never stops the others
                    errors[key] = f"{type(exc).__name__}: {exc}"[:200]
                    continue
                if signal is not None:
                    signals[key][index] = signal
    return signals, errors


def _at_the_open(trade: dict[str, Any], bar_open: float, half_spread: float) -> bool:
    """Whether a stop or a target was already reached at the exit bar's open (the engine then
    fills a stop at the open and a target at its level, both at the open's time)."""

    level = float(trade["exit_price"]) / (1.0 - half_spread)  # a long sells at the bid
    if trade["reason"] == "stop_loss":
        return level >= bar_open * (1.0 - 1e-9)  # filled at the open: the worse of the two
    return bar_open >= level * (1.0 - 1e-9)  # the open is at or over the target


def _rows(result: Any, data: pd.DataFrame, first: int, *, key: str, symbol: str, half_spread: float) -> list[dict[str, Any]]:
    """The engine's trades with each one's result and excess in R."""

    closes = data["close"].astype("float64")
    daily = closes.pct_change().iloc[first:]
    drift = float(daily.mean()) if len(daily) else 0.0
    intraday = (closes / data["open"].astype("float64") - 1.0).iloc[first:]
    day_drift = float(intraday.mean()) if len(intraday) else 0.0
    index_of = {pd.Timestamp(stamp).value: position for position, stamp in enumerate(data["timestamp"])}
    cash = START_CASH
    rows: list[dict[str, Any]] = []
    for trade in result.trades:
        entry, exit_ = (index_of[pd.Timestamp(trade[name]).value] for name in ("entry_time", "exit_time"))
        reason = trade["reason"]
        part = _EXIT_SESSIONS[reason]
        if reason in ("stop_loss", "take_profit") and _at_the_open(trade, float(data["open"].iloc[exit_]), half_spread):
            part = 0.0
        sessions = (exit_ - entry) + part
        risk = cash * RISK_PCT / 100.0
        pnl = float(trade["pnl_usd"])
        notional = float(trade["notional_usd"])
        growth = (1.0 + drift) ** (exit_ - entry) * (1.0 + day_drift) ** part
        excess_usd = (notional + pnl) / growth - notional
        day = data["date"].iloc[entry]
        rows.append(
            {
                "symbol": symbol,
                "key": key,
                "entry": day.isoformat(),
                "quarter": f"{day.year}Q{(day.month - 1) // 3 + 1}",
                "reason": reason,
                "sessions": sessions,
                "r": pnl / risk,
                "excess_r": excess_usd / risk,
                "financing_r": float(trade.get("financing_usd", 0.0) or 0.0) / risk,
                "warned": float(trade.get("pnl_pct", 0.0) or 0.0) > WARNED_PCT and reason != "take_profit",
            }
        )
        cash += pnl
    return rows


def run_keys(
    frame: pd.DataFrame, period: str, *, symbol: str, strategies: dict[str, Any]
) -> dict[str, Any] | None:
    """Every key in ``strategies`` on one stock over one period. None when the stock has no
    run in that period; otherwise ``trades`` (by key), ``errors`` (a key that raised has no
    run on this stock) and ``warnings`` (the engine's own, counted by key)."""

    cut = period_frame(frame, period)
    if cut is None:
        return None
    data, first = cut
    signals, errors = signals_for(data, first, strategies, symbol=symbol)
    config = engine_config()
    half_spread = config.cost_model.half_spread_fraction()
    out: dict[str, Any] = {"trades": {}, "errors": errors, "warnings": {}}
    for key in strategies:
        if key in errors:
            continue
        try:
            result = BacktestEngine(config=config).run(
                symbol=symbol,
                strategy=_Replay(key, signals[key]),
                data=data[BAR_COLUMNS].copy(),
                file_path=f"research:wide_universe:{period}",
                trade_window_start=data["timestamp"].iloc[first],
            )
            out["trades"][key] = _rows(result, data, first, key=key, symbol=symbol, half_spread=half_spread)
        except Exception as exc:  # noqa: BLE001 - one key never stops the others
            errors[key] = f"{type(exc).__name__}: {exc}"[:200]
            continue
        if result.warnings:
            out["warnings"][key] = len(result.warnings)
    return out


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
    key's strategy (tests). A strategy that raises, raises here."""

    if strategy_factory is None and settings is None:
        raise ValueError("settings are needed to build the key's strategy")
    if period_frame(frame, period) is None:
        return None
    strategy = strategy_factory() if strategy_factory is not None else strategy_for(key, settings)
    out = run_keys(frame, period, symbol=symbol, strategies={key: strategy})
    if key in out["errors"]:
        raise RuntimeError(out["errors"][key])
    return out["trades"][key]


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


def key_figures(trades: list[dict[str, Any]], *, period: str, judged: bool = True) -> dict[str, Any]:
    """One key's pooled figures over its trades in one period and, when ``judged``, its mark
    for that period (compared on the unrounded figures)."""

    count = len(trades)
    figures: dict[str, Any] = {"trades": count}
    if count == 0:
        if judged:
            figures["mark"] = {"passed": False}
        return figures
    quarters = [trade["quarter"] for trade in trades]
    mean, error = _clustered([trade["r"] for trade in trades], quarters)
    excess, excess_error = _clustered([trade["excess_r"] for trade in trades], quarters)
    groups = len(set(quarters))
    figures.update(
        {
            "stocks": len({trade["symbol"] for trade in trades}),
            "quarters": groups,
            "mean_r": round(mean, 4),
            "se_r": None if error is None else round(error, 4),
            "excess_r": round(excess, 4),
            "se_excess_r": None if excess_error is None else round(excess_error, 4),
            "share_gaining": round(sum(trade["r"] > 0 for trade in trades) / count, 3),
            "mean_sessions": round(sum(trade["sessions"] for trade in trades) / count, 2),
            "mean_financing_r": round(sum(trade["financing_r"] for trade in trades) / count, 4),
            # shown beside the mark, never part of it: how much one trade can move the figures
            "largest_r": round(max(trade["r"] for trade in trades), 4),
            "smallest_r": round(min(trade["r"] for trade in trades), 4),
            "warned": sum(bool(trade.get("warned")) for trade in trades),
        }
    )
    plain = [trade for trade in trades if not trade.get("warned")]
    if plain and len(plain) < count:
        figures["mean_r_without_warned"] = round(sum(trade["r"] for trade in plain) / len(plain), 4)
        figures["excess_r_without_warned"] = round(sum(trade["excess_r"] for trade in plain) / len(plain), 4)
    for name, centre, spread in (("r", mean, error), ("excess_r", excess, excess_error)):
        for label, width in (("range95", Z95), ("range_family", Z)):
            figures[f"{name}_{label}"] = (
                None if spread is None else [round(centre - width * spread, 4), round(centre + width * spread, 4)]
            )
    if not judged:
        return figures
    if period == TEST:
        mark = {
            "enough_trades": count >= MIN_TRADES,
            "enough_quarters": groups >= MIN_QUARTERS,
            "mean_at_least_floor": mean >= MIN_MEAN_R,
            "excess_clear_of_zero": excess_error is not None and excess - Z * excess_error > 0,
        }
        figures["clearly_losing"] = (
            count >= MIN_TRADES and groups >= MIN_QUARTERS and error is not None and mean + Z * error < 0
        )
    else:
        mark = {"mean_positive": mean > 0, "excess_positive": excess > 0}
    mark["passed"] = all(mark.values())
    figures["mark"] = mark
    return figures


def study(
    test: dict[str, list[dict[str, Any]]],
    held_back: dict[str, list[dict[str, Any]]] | None = None,
    *,
    judged: bool = True,
) -> dict[str, Any]:
    """Every key's figures. Without ``held_back`` (the held-back trades by key) the held-back
    period stays unread. With it every key's held-back figures are shown, for the record, and a
    key passes only when it met the test-period mark and meets the held-back one. With
    ``judged`` off (the bot's own stocks, an unfinished run) there is no mark and no pass."""

    keys: dict[str, Any] = {}
    for key in KEYS:
        entry: dict[str, Any] = {TEST: key_figures(test.get(key, []), period=TEST, judged=judged)}
        if held_back is not None:
            entry[HELD_BACK] = key_figures(held_back.get(key, []), period=HELD_BACK, judged=judged)
            if judged:
                entry["passed"] = bool(entry[TEST]["mark"]["passed"] and entry[HELD_BACK]["mark"]["passed"])
        keys[key] = entry
    out: dict[str, Any] = {
        "rule": {
            "keys": len(KEYS), "z": Z, "min_trades": MIN_TRADES, "min_quarters": MIN_QUARTERS,
            "min_mean_r": MIN_MEAN_R, "held_back_from": HELD_BACK_FROM.isoformat(),
            "warmup_bars": WARMUP_BARS, "live_bars": LIVE_BARS,
        },
        "judged": judged,
        "keys": keys,
    }
    if not judged:
        return out
    out["met_test_mark"] = [key for key in KEYS if keys[key][TEST]["mark"]["passed"]]
    out["clearly_losing"] = [key for key in KEYS if keys[key][TEST].get("clearly_losing")]
    if held_back is not None:
        out["passed_keys"] = [key for key in KEYS if keys[key]["passed"]]
        out["passed"] = bool(out["passed_keys"])
    return out


__all__ = [
    "BAR_COLUMNS", "FIRST_BAR", "SPIKE", "HELD_BACK", "HELD_BACK_FROM", "KEYS", "LEFT_OUT_KEYS", "LIVE_BARS",
    "MIN_MEAN_R", "MIN_QUARTERS", "MIN_TEST_BARS", "MIN_TRADES", "OWN_STOCKS", "TEST", "WARMUP_BARS",
    "Z", "Unreadable", "bars_from_chart", "engine_config", "key_figures", "outside_stocks",
    "period_frame", "run_keys", "run_stock", "signals_for", "strategy_for", "study", "yahoo_symbol",
]
