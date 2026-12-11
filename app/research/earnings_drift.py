"""The drift after an earnings surprise, as an event study (roadmap stage 3, candidate 3) --
RESEARCH ONLY.

Fixed in OPS_LOG on 2026-12-11 before any outcome was seen, and implemented exactly:

* stocks: the bot's own universe without funds; reports: Yahoo's earnings history;
* event: a report whose surprise is ``THRESHOLD_PCT`` or more;
* entry: the close of the first session on which the report is known -- stamped before 09:30
  New York it is known that session, stamped 16:00 or later or at midnight (no time given) the
  next one, anything between that session -- so the report day's own jump is never earned;
* exit: the close ``HOLD_SESSIONS`` sessions after the entry session;
* each event is ``STAKE_USD`` at ``FEE_USD`` plus ``COST_BPS`` a side; events may overlap;
* control for the stocks being today's survivors: an event's excess is its net return less the
  mean net return of the SAME stock over every ``HOLD_SESSIONS``-session window of the same
  period that its earnings history covers (from the entry session of its first report);
* the unit of the error range is the calendar quarter of the entry: the figure is the mean of
  the quarters' mean excesses, and its range that mean -/+ 1.96 standard errors across quarters;
* test period: entries before ``HELD_BACK_FROM_DAY``; held back: entries from that day on,
  reported only when asked for;
* pass mark: in the test period at least ``MIN_TEST_EVENTS`` events and the whole range of the
  excess above zero; in the held-back period the mean excess positive; in both, the events'
  mean net return above SPY's net return over the same windows.

``coverage`` is the probe that comes first: counts and date ranges only, no return and no
surprise figure. Nothing here decides anything or touches a database; the only caller is the
read-only route ``GET /scorecard/earnings-drift``.
"""

from __future__ import annotations

import math
from datetime import datetime, time
from typing import Any

import numpy as np
import pandas as pd

from app.research import fund_trend
from app.research.fund_trend import COST_BPS, FEE_USD, Z95
from app.utils import market_calendar

BENCHMARK = "SPY"
THRESHOLD_PCT = 5.0
HOLD_SESSIONS = 15
STAKE_USD = 1_000.0
MIN_TEST_EVENTS = 200
HELD_BACK_FROM_DAY = pd.Timestamp("2023-12-01")
SESSION_OPEN, SESSION_CLOSE = time(9, 30), time(16, 0)
RATE = COST_BPS / 10_000.0


def closes_of(frame: pd.DataFrame, symbol: str) -> pd.Series:
    """A stock's daily closes by New York session date (the fund study's own reading of a
    daily frame: weekend-dated bars and closes at or below zero are refused)."""

    return fund_trend.closes_table({symbol: frame}, (symbol,))[symbol]


def known_place(stamp: pd.Timestamp, sessions: pd.DatetimeIndex) -> int | None:
    """The place in ``sessions`` of the first session on which a report stamped ``stamp`` is
    known (None: no such session in the data yet)."""

    local = stamp.tz_convert(market_calendar.NEW_YORK)
    day = pd.Timestamp(local.date())
    if local.time() == time(0, 0) or local.time() >= SESSION_CLOSE:
        day += pd.Timedelta(days=1)
    place = int(sessions.searchsorted(day))
    return place if place < len(sessions) else None


def net_return(entry: Any, exit_: Any) -> Any:
    """What ``STAKE_USD`` put in at ``entry`` and taken out at ``exit_`` returns after both
    sides' costs (a number or an array)."""

    bought = (STAKE_USD - FEE_USD) / (1.0 + RATE)
    proceeds = bought * exit_ / entry
    return (proceeds - FEE_USD - proceeds * RATE) / STAKE_USD - 1.0


def _past_reports(reports: pd.DataFrame, now: datetime) -> pd.DataFrame:
    frame = reports.loc[reports["surprise_pct"].notna() & (reports["at"] <= pd.Timestamp(now))]
    return frame.sort_values("at")


def _places(reports: pd.DataFrame, sessions: pd.DatetimeIndex, now: datetime) -> list[tuple[int, float]]:
    """(entry place, surprise) of every past report with a surprise figure whose entry session
    is in the data, one a session (a second report on the same session is a duplicate row)."""

    seen: dict[int, float] = {}
    past = _past_reports(reports, now)
    for stamp, surprise in zip(past["at"], past["surprise_pct"], strict=True):
        place = known_place(pd.Timestamp(stamp), sessions)
        if place is not None and place not in seen:
            seen[place] = float(surprise)
    return sorted(seen.items())


def coverage(
    prices: dict[str, pd.DataFrame], reports: dict[str, pd.DataFrame], failed: dict[str, str], now: datetime
) -> dict[str, Any]:
    """The probe: what the source gives, in counts and dates only."""

    symbols: dict[str, Any] = {}
    totals = {"reports": 0, "events": 0, "events_test": 0, "events_held_back": 0}
    for symbol in sorted(reports):
        if symbol not in prices:
            continue
        sessions = closes_of(prices[symbol], symbol).index
        past = _past_reports(reports[symbol], now)
        places = _places(reports[symbol], sessions, now)
        events = [place for place, surprise in places if surprise >= THRESHOLD_PCT and place + HOLD_SESSIONS < len(sessions)]
        test = sum(1 for place in events if sessions[place] < HELD_BACK_FROM_DAY)
        local = past["at"].dt.tz_convert(market_calendar.NEW_YORK)
        symbols[symbol] = {
            "reports": int(len(past)),
            "first_report": str(local.min().date()) if len(past) else None,
            "last_report": str(local.max().date()) if len(past) else None,
            "with_a_time": int((local.dt.time != time(0, 0)).sum()),
            "events": len(events),
            "events_test": test,
            "events_held_back": len(events) - test,
            "prices_first": str(sessions[0].date()),
            "prices_last": str(sessions[-1].date()),
        }
        totals["reports"] += len(past)
        totals["events"] += len(events)
        totals["events_test"] += test
        totals["events_held_back"] += len(events) - test
    return {
        "computed_at": now.isoformat(),
        "research_only": True,
        "probe": True,
        "symbols": symbols,
        "failed": dict(sorted(failed.items())),
        "totals": {**totals, "symbols": len(symbols)},
        "enough_for_the_test": totals["events_test"] >= MIN_TEST_EVENTS,
    }


def collect(
    prices: dict[str, pd.DataFrame], reports: dict[str, pd.DataFrame], now: datetime
) -> tuple[list[dict[str, Any]], dict[str, dict[str, float]]]:
    """Every event (symbol, entry day, period, net return, SPY's net return over the same
    window) and each stock's baseline mean window return in each period."""

    spy = closes_of(prices[BENCHMARK], BENCHMARK)
    events: list[dict[str, Any]] = []
    baselines: dict[str, dict[str, float]] = {}
    for symbol in sorted(reports):
        if symbol not in prices or symbol == BENCHMARK:
            continue
        closes = closes_of(prices[symbol], symbol)
        sessions, values = closes.index, closes.to_numpy(dtype=float)
        places = _places(reports[symbol], sessions, now)
        if not places:
            continue
        last_entry = len(values) - HOLD_SESSIONS  # entries at places below this have an exit
        split = int(sessions.searchsorted(HELD_BACK_FROM_DAY))
        first = places[0][0]
        windows = net_return(values[: last_entry], values[HOLD_SESSIONS:]) if last_entry > 0 else np.array([])
        baselines[symbol] = {}
        for period, lo, hi in (("test", first, min(split, last_entry)), ("held_back", max(first, split), last_entry)):
            if hi > lo:
                baselines[symbol][period] = float(windows[lo:hi].mean())
        for place, surprise in places:
            if surprise < THRESHOLD_PCT or place >= last_entry:
                continue
            entry_day, exit_day = sessions[place], sessions[place + HOLD_SESSIONS]
            if entry_day not in spy.index or exit_day not in spy.index:
                continue
            period = "test" if entry_day < HELD_BACK_FROM_DAY else "held_back"
            events.append(
                {
                    "symbol": symbol,
                    "entry": entry_day,
                    "period": period,
                    "net": float(net_return(values[place], values[place + HOLD_SESSIONS])),
                    "spy": float(net_return(float(spy[entry_day]), float(spy[exit_day]))),
                    "baseline": baselines[symbol][period],
                }
            )
    return events, baselines


def _period(events: list[dict[str, Any]], *, test: bool) -> dict[str, Any]:
    count = len(events)
    if count == 0:
        return {"events": 0, "mark": {"passed": False}}
    nets = [event["net"] for event in events]
    spys = [event["spy"] for event in events]
    excess = [event["net"] - event["baseline"] for event in events]
    quarters: dict[tuple[int, int], list[float]] = {}
    for event, value in zip(events, excess, strict=True):
        quarters.setdefault((event["entry"].year, (event["entry"].month - 1) // 3 + 1), []).append(value)
    means = [sum(values) / len(values) for values in quarters.values()]
    mean = sum(means) / len(means)
    error = (
        math.sqrt(sum((value - mean) ** 2 for value in means) / (len(means) - 1) / len(means)) if len(means) > 1 else None
    )
    low = mean - Z95 * error if error is not None else None
    high = mean + Z95 * error if error is not None else None
    event_mean, spy_mean = sum(nets) / count, sum(spys) / count
    if test:
        mark = {
            "enough_events": bool(count >= MIN_TEST_EVENTS),
            "excess_range_above_zero": bool(low is not None and low > 0),
            "above_spy": bool(event_mean > spy_mean),
        }
    else:
        mark = {"excess_positive": bool(mean > 0), "above_spy": bool(event_mean > spy_mean)}
    mark["passed"] = all(mark.values())
    entries = [event["entry"] for event in events]

    def pct(value: float | None) -> float | None:
        return round(100.0 * value, 3) if value is not None else None

    return {
        "from": str(min(entries).date()),
        "to": str(max(entries).date()),
        "events": count,
        "quarters": len(means),
        "symbols": len({event["symbol"] for event in events}),
        "mean_event_return_pct": pct(event_mean),
        "mean_spy_return_pct": pct(spy_mean),
        "share_of_events_gaining": round(sum(1 for value in nets if value > 0) / count, 3),
        "excess_pct": {
            "mean": pct(mean), "low": pct(low), "high": pct(high),
            "mean_over_events": pct(sum(excess) / count),
        },
        "mark": mark,
    }


def study(
    prices: dict[str, pd.DataFrame],
    reports: dict[str, pd.DataFrame],
    failed: dict[str, str],
    *,
    now: datetime,
    include_held_back: bool = False,
) -> dict[str, Any]:
    """The whole study. The held-back period's figures are computed either way but returned
    only with ``include_held_back``."""

    if BENCHMARK not in prices:
        raise ValueError(f"no history for {BENCHMARK}")
    spy = closes_of(prices[BENCHMARK], BENCHMARK)
    fund_trend.check_current({BENCHMARK: prices[BENCHMARK]}, spy.to_frame(), now, (BENCHMARK,))
    events, _ = collect(prices, reports, now)
    test = _period([event for event in events if event["period"] == "test"], test=True)
    held_back = _period([event for event in events if event["period"] == "held_back"], test=False)
    result: dict[str, Any] = {
        "computed_at": now.isoformat(),
        "research_only": True,
        "rule": {
            "threshold_pct": THRESHOLD_PCT, "hold_sessions": HOLD_SESSIONS, "stake_usd": STAKE_USD,
            "fee_usd": FEE_USD, "cost_bps": COST_BPS, "held_back_from": str(HELD_BACK_FROM_DAY.date()),
            "min_test_events": MIN_TEST_EVENTS,
        },
        "symbols": sorted(symbol for symbol in reports if symbol in prices and symbol != BENCHMARK),
        "failed": dict(sorted(failed.items())),
        "test": test,
    }
    if include_held_back:
        result["held_back"] = held_back
        result["passed"] = bool(test["mark"]["passed"] and held_back["mark"]["passed"])
    else:
        result["held_back"] = {"hidden": True, "from": str(HELD_BACK_FROM_DAY.date())}
    return result


__all__ = [
    "BENCHMARK",
    "HELD_BACK_FROM_DAY",
    "HOLD_SESSIONS",
    "MIN_TEST_EVENTS",
    "STAKE_USD",
    "THRESHOLD_PCT",
    "closes_of",
    "collect",
    "coverage",
    "known_place",
    "net_return",
    "study",
]
