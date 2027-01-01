"""The drift after an earnings surprise, as an event study (roadmap stage 3, candidate 3) --
RESEARCH ONLY.

Fixed in OPS_LOG on 2026-12-11 before any outcome was seen, and implemented exactly:

* stocks: the bot's own universe without funds, one share class a company (``SAME_COMPANY``);
  reports: Yahoo's earnings history;
* event: a report whose surprise is ``THRESHOLD_PCT`` or more;
* entry: the close of the first session on which the report is known -- stamped before 09:30
  New York it is known that session, stamped 16:00 or later or at midnight (no time given) the
  next one, anything between that session -- so the report day's own jump is never earned;
* exit: the close ``HOLD_SESSIONS`` sessions after the entry session;
* only sessions before the day of the call are used (Yahoo's daily history carries the session
  in progress, which is not a close), and a report dated before the stock's first bar is no
  event;
* each event is ``STAKE_USD`` at ``FEE_USD`` plus ``COST_BPS`` a side; events may overlap; of
  two report rows on one entry session the earlier stamp counts; an event without an SPY close
  on both its days is dropped;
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

``coverage`` is the probe that comes first: counts and dates only, no return and no surprise
figure, and the report stamps counted by New York hour (the entry rule rests on those stamps
being New York clock time). A stock whose history cannot be read is left out and listed.
Nothing here decides anything or touches a database. The study is finished; its route on the
scorecard closed on 2027-01-01, as it read Yahoo.
"""

from __future__ import annotations

import math
from datetime import datetime, time
from typing import Any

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
SESSION_CLOSE = time(16, 0)
RATE = COST_BPS / 10_000.0
# Share classes of one company: the first is left out when the second is in the universe.
SAME_COMPANY = {"GOOG": "GOOGL"}


def one_class_a_company(stocks: list[str]) -> list[str]:
    present = set(stocks)
    return [stock for stock in stocks if SAME_COMPANY.get(stock) not in present]


def closes_of(frame: pd.DataFrame, symbol: str, now: datetime) -> pd.Series:
    """A stock's daily closes by New York session date, sessions before the day of ``now`` only
    (the fund study's own reading of a daily frame: weekend-dated bars and closes at or below
    zero are refused)."""

    closes = fund_trend.closes_table({symbol: frame}, (symbol,))[symbol]
    today = pd.Timestamp(now.astimezone(market_calendar.NEW_YORK).date())
    closes = closes.loc[closes.index < today]
    if len(closes) <= HOLD_SESSIONS:
        raise ValueError(f"{symbol} has {len(closes)} closed sessions")
    return closes


def known_place(stamp: pd.Timestamp, sessions: pd.DatetimeIndex) -> int | None:
    """The place in ``sessions`` of the first session on which a report stamped ``stamp`` is
    known (None: before the stock's first bar, or its session is not in the data yet)."""

    local = stamp.tz_convert(market_calendar.NEW_YORK)
    day = pd.Timestamp(local.date())
    if local.time() == time(0, 0) or local.time() >= SESSION_CLOSE:
        day += pd.Timedelta(days=1)
    if day < sessions[0]:
        return None
    place = int(sessions.searchsorted(day))
    return place if place < len(sessions) else None


def net_return(entry: Any, exit_: Any) -> Any:
    """What ``STAKE_USD`` put in at ``entry`` and taken out at ``exit_`` returns after both
    sides' costs (a number or an array)."""

    bought = (STAKE_USD - FEE_USD) / (1.0 + RATE)
    proceeds = bought * exit_ / entry
    return (proceeds - FEE_USD - proceeds * RATE) / STAKE_USD - 1.0


def _past_reports(reports: pd.DataFrame, now: datetime) -> pd.DataFrame:
    """The reports made (a surprise figure, stamped no later than ``now``), oldest first; rows
    with the same stamp stay in the order given."""

    frame = reports.loc[reports["surprise_pct"].notna() & (reports["at"] <= pd.Timestamp(now))]
    return frame.sort_values("at", kind="stable")


def _places(reports: pd.DataFrame, sessions: pd.DatetimeIndex, now: datetime) -> list[tuple[int, float]]:
    """(entry place, surprise) of every past report whose entry session is in the data, one a
    session: the earliest stamp counts."""

    seen: dict[int, float] = {}
    past = _past_reports(reports, now)
    for stamp, surprise in zip(past["at"], past["surprise_pct"], strict=True):
        place = known_place(pd.Timestamp(stamp), sessions)
        if place is not None and place not in seen:
            seen[place] = float(surprise)
    return sorted(seen.items())


def _stock_events(
    places: list[tuple[int, float]], sessions: pd.DatetimeIndex, spy_days: pd.DatetimeIndex
) -> list[int]:
    """The entry places of a stock's events: a surprise at the threshold or above, an exit
    session in the data, and an SPY close on both days."""

    last_entry = len(sessions) - HOLD_SESSIONS
    return [
        place
        for place, surprise in places
        if surprise >= THRESHOLD_PCT
        and place < last_entry
        and sessions[place] in spy_days
        and sessions[place + HOLD_SESSIONS] in spy_days
    ]


def _readable(
    prices: dict[str, pd.DataFrame], reports: dict[str, pd.DataFrame], now: datetime
) -> tuple[dict[str, pd.Series], dict[str, str]]:
    """Each stock's closes, and the stocks left out because their history cannot be read."""

    closes: dict[str, pd.Series] = {}
    left_out: dict[str, str] = {}
    for symbol in sorted(reports):
        if symbol == BENCHMARK or symbol not in prices:
            continue
        try:
            closes[symbol] = closes_of(prices[symbol], symbol, now)
        except ValueError as exc:
            left_out[symbol] = str(exc)[:160]
    return closes, left_out


def coverage(
    prices: dict[str, pd.DataFrame], reports: dict[str, pd.DataFrame], failed: dict[str, str], now: datetime
) -> dict[str, Any]:
    """The probe: what the source gives, in counts and dates only."""

    spy_days = closes_of(prices[BENCHMARK], BENCHMARK, now).index
    closes, left_out = _readable(prices, reports, now)
    symbols: dict[str, Any] = {}
    totals = {"reports": 0, "events": 0, "events_test": 0, "events_held_back": 0}
    hours: dict[str, int] = {}
    for symbol, series in closes.items():
        sessions = series.index
        past = _past_reports(reports[symbol], now)
        events = _stock_events(_places(reports[symbol], sessions, now), sessions, spy_days)
        test = sum(1 for place in events if sessions[place] < HELD_BACK_FROM_DAY)
        local = past["at"].dt.tz_convert(market_calendar.NEW_YORK)
        for hour, count in local.dt.hour.value_counts().items():
            hours[str(int(hour))] = hours.get(str(int(hour)), 0) + int(count)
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
        "left_out": left_out,
        "totals": {**totals, "symbols": len(symbols)},
        "stamps_by_new_york_hour": dict(sorted(hours.items(), key=lambda item: int(item[0]))),
        "enough_for_the_test": totals["events_test"] >= MIN_TEST_EVENTS,
    }


def collect(
    prices: dict[str, pd.DataFrame], reports: dict[str, pd.DataFrame], now: datetime
) -> tuple[list[dict[str, Any]], dict[str, dict[str, float]], dict[str, str]]:
    """Every event (symbol, entry day, period, net return, SPY's net return over the same
    window, the stock's baseline), each stock's baseline mean window return in each period,
    and the stocks left out."""

    spy = closes_of(prices[BENCHMARK], BENCHMARK, now)
    closes, left_out = _readable(prices, reports, now)
    events: list[dict[str, Any]] = []
    baselines: dict[str, dict[str, float]] = {}
    for symbol, series in closes.items():
        sessions, values = series.index, series.to_numpy(dtype=float)
        places = _places(reports[symbol], sessions, now)
        if not places:
            continue
        last_entry = len(values) - HOLD_SESSIONS  # entries at places below this have an exit
        split = int(sessions.searchsorted(HELD_BACK_FROM_DAY))
        first = places[0][0]
        windows = net_return(values[:last_entry], values[HOLD_SESSIONS:])
        baselines[symbol] = {}
        for period, lo, hi in (("test", first, min(split, last_entry)), ("held_back", max(first, split), last_entry)):
            if hi > lo:
                baselines[symbol][period] = float(windows[lo:hi].mean())
        for place in _stock_events(places, sessions, spy.index):
            entry_day, exit_day = sessions[place], sessions[place + HOLD_SESSIONS]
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
    return events, baselines, left_out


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
    whole = fund_trend.closes_table({BENCHMARK: prices[BENCHMARK]}, (BENCHMARK,))
    fund_trend.check_current({BENCHMARK: prices[BENCHMARK]}, whole, now, (BENCHMARK,))
    events, baselines, left_out = collect(prices, reports, now)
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
        "symbols": sorted(baselines),
        "failed": dict(sorted(failed.items())),
        "left_out": left_out,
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
    "SAME_COMPANY",
    "STAKE_USD",
    "THRESHOLD_PCT",
    "closes_of",
    "collect",
    "coverage",
    "known_place",
    "net_return",
    "one_class_a_company",
    "study",
]
