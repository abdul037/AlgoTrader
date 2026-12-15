"""Buying SPY's sharp dips, RSI(2) (roadmap stage 3, candidate 8) -- RESEARCH ONLY.

Fixed in OPS_LOG on 2026-12-15 before any run, and implemented exactly:

* rule (Connors and Alvarez 2008), on each session's close: RSI(2) is Wilder's relative
  strength index over ``RSI_SESSIONS`` sessions (each average = (previous average + today's)
  / 2, started from the mean of the first two changes; no loss in the average reads 100). Out
  of SPY: a close above its ``TREND_SESSIONS``-session simple average with RSI(2) below
  ``RSI_BELOW`` buys. In SPY: a close above its ``EXIT_SESSIONS``-session simple average sells;
* each order is filled at the next session's open (``NEXT_OPEN``, the judged version); the
  literature's fill at the signal's own close (``SAME_CLOSE``) is shown beside with no mark;
* all the account in or out, cash at 0%, no stop; each trade costs ``FEE_USD`` plus ``COST_BPS``
  of its value; ``START_VALUE`` at the first month-end with ``TREND_SESSIONS`` sessions behind
  it; beside it SPY bought at the first fill at the same costs and held; month-end values at
  the close;
* every session present (``vol_managed.check_sessions``) and no bar on a day the exchange was
  shut (``sector_rotation.check_no_closed_days``), over the whole history: before 1998 the
  exchange opened on Martin Luther King Jr. Day, which the calendar does not know, so those
  four days (``MLK_SESSIONS_BEFORE_1998``) must have a bar instead; every open inside its own
  day's low and high (``OPEN_TOLERANCE``), since every judged fill is at an open, and the opens
  equal to the session before's close (stale in old data) counted (the review of 12-15);
* complete calendar months only; the months from ``HELD_BACK_FROM`` on are held back and
  returned only when asked for;
* pass mark, one version, candidate 2's three parts (``fund_trend._period``) in both periods.

It decides nothing, touches no database and is read by no gate, verdict or trading rule:
``study`` is a pure function of the prices it is given.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pandas as pd

from app.research import fund_trend, sector_rotation, vol_managed
from app.research.fund_trend import COST_BPS, FEE_USD, HELD_BACK_FROM, START_VALUE
from app.utils import market_calendar

SYMBOL = "SPY"
RSI_SESSIONS = 2
RSI_BELOW = 10.0
TREND_SESSIONS = 200
EXIT_SESSIONS = 5
NEXT_OPEN, SAME_CLOSE = "next_open", "same_close"
MLK_SESSIONS_BEFORE_1998 = tuple(pd.Timestamp(day) for day in ("1994-01-17", "1995-01-16", "1996-01-15", "1997-01-20"))
OPEN_TOLERANCE = 0.001
SPIKE = 0.08  # a one-day move this large undone by half or more the next day is counted, not refused


def wilder_rsi(closes: pd.Series, sessions: int = RSI_SESSIONS) -> pd.Series:
    """Wilder's RSI: the first averages are the mean of the first ``sessions`` changes, then
    each is (previous * (sessions - 1) + today's) / sessions. No loss in the average reads 100."""

    changes = closes.diff()
    out = pd.Series(float("nan"), index=closes.index)
    gain = loss = None
    for place in range(1, len(closes)):
        up, down = max(float(changes.iloc[place]), 0.0), max(-float(changes.iloc[place]), 0.0)
        if place < sessions:
            continue
        if gain is None:
            window = changes.iloc[1 : sessions + 1]
            gain = float(window.clip(lower=0.0).mean())
            loss = float((-window).clip(lower=0.0).mean())
        else:
            gain = (gain * (sessions - 1) + up) / sessions
            loss = (loss * (sessions - 1) + down) / sessions
        out.iloc[place] = 100.0 if loss == 0.0 else 100.0 - 100.0 / (1.0 + gain / loss)
    return out


def session_table(daily: pd.DataFrame) -> pd.DataFrame:
    """SPY's open, high, low and close by New York session date. Refuses an open outside its
    day's low and high; counts the opens equal to the session before's close (``attrs``)."""

    stamps = pd.to_datetime(daily["timestamp"], utc=True).dt.tz_convert(market_calendar.NEW_YORK)
    index = pd.DatetimeIndex(stamps.dt.tz_localize(None).dt.normalize())
    columns = {name: daily[name].astype(float).to_numpy() for name in ("open", "high", "low", "close")}
    table = pd.DataFrame(columns, index=index).sort_index()
    if table.index.duplicated().any():
        raise ValueError("two bars on one session")
    if (table.index.dayofweek >= 5).any():
        raise ValueError("history has a bar on a Saturday or Sunday: its dates are not session dates")
    if table.isna().any().any() or (table <= 0).any().any():
        raise ValueError("history has a missing or non-positive open, high, low or close")
    outside = (table["open"] < table["low"] * (1.0 - OPEN_TOLERANCE)) | (table["open"] > table["high"] * (1.0 + OPEN_TOLERANCE))
    if outside.any():
        days = ", ".join(str(day.date()) for day in table.index[outside][:10])
        raise ValueError(f"{int(outside.sum())} opens outside their day's low and high: {days}")
    outside = (table["close"] < table["low"] * (1.0 - OPEN_TOLERANCE)) | (table["close"] > table["high"] * (1.0 + OPEN_TOLERANCE))
    if outside.any():  # candidate 9 fills at closes (its review of 12-15)
        days = ", ".join(str(day.date()) for day in table.index[outside][:10])
        raise ValueError(f"{int(outside.sum())} closes outside their day's low and high: {days}")
    stale = (table["open"] - table["close"].shift(1)).abs() <= 1e-9 * table["open"]
    table.attrs["stale_opens"] = {str(day.date()): True for day in table.index[stale]}
    moves = table["close"].pct_change()
    table.attrs["stale_closes"] = int(((table["close"] - table["close"].shift(1)).abs() <= 1e-9 * table["close"]).sum())
    undone = (moves.abs() > SPIKE) & (moves * moves.shift(-1) < 0) & (moves.shift(-1).abs() > moves.abs() / 2)
    table.attrs["one_day_jumps_undone"] = int(undone.sum())
    return table


def check_session_dates(table: pd.DataFrame, through: pd.Timestamp) -> None:
    """Every session up to ``through`` has a bar and no shut day has one, over the whole history,
    with Martin Luther King Jr. Day a session before 1998."""

    vol_managed.check_sessions(table, through)
    early = [day for day in MLK_SESSIONS_BEFORE_1998 if table.index[0] <= day <= through]
    missing = [day for day in early if day not in table.index]
    if missing:
        raise ValueError(f"no bar on {len(missing)} sessions: {', '.join(str(day.date()) for day in missing)}")
    sector_rotation.check_no_closed_days(table.drop(index=early), through)


def simulate(table: pd.DataFrame, now: datetime, fill: str = NEXT_OPEN, slip_bps: float = 0.0) -> dict[str, Any]:
    """The account's value at every month-end from the first one with ``TREND_SESSIONS``
    sessions behind it, for the rule and for SPY held, with the fills and the round trips.
    ``slip_bps`` moves every fill against the rule (buys higher, sells lower): shown only, to
    find what slippage a fill could bear (candidate 9's review); the benchmark pays none."""

    if fill not in (NEXT_OPEN, SAME_CLOSE):
        raise ValueError(f"unknown fill: {fill}")
    closes, opens = table["close"], table["open"]
    month_ends = fund_trend._month_ends(table[["close"]].rename(columns={"close": SYMBOL}), now)
    check_session_dates(table, month_ends.index[-1])
    days = list(table.index)
    position = {day: place for place, day in enumerate(days)}
    ends = [end for end in month_ends.index if position[end] >= TREND_SESSIONS - 1]
    if len(ends) < 2:
        raise ValueError(f"history too short: fewer than two month-ends with {TREND_SESSIONS} sessions")
    rsi = wilder_rsi(closes)
    trend = closes.rolling(TREND_SESSIONS).mean()
    exit_mean = closes.rolling(EXIT_SESSIONS).mean()

    rate = COST_BPS / 10_000.0
    cash, units = START_VALUE, 0.0
    values = {ends[0]: START_VALUE}
    fills: list[tuple[pd.Timestamp, str, float, float]] = []
    trips: list[float] = []
    entry_cost_basis = 0.0
    in_spy: dict[pd.Timestamp, bool] = {}
    pending: str | None = None
    spy_units = None
    end_set = set(ends)

    slip = slip_bps / 10_000.0

    def execute(day: pd.Timestamp, side: str, price: float) -> None:
        nonlocal cash, units, entry_cost_basis, spy_units
        if side == "buy":
            entry_cost_basis = cash
            bought = (cash - FEE_USD) / (1.0 + rate)
            units, cash = bought / (price * (1.0 + slip)), 0.0
            fills.append((day, "buy", bought, entry_cost_basis - bought))
            if spy_units is None:
                spy_units = (START_VALUE - FEE_USD) / (1.0 + rate) / price
        else:
            proceeds = units * price * (1.0 - slip)
            cost = FEE_USD + proceeds * rate
            cash, units = proceeds - cost, 0.0
            fills.append((day, "sell", proceeds, cost))
            trips.append(cash / entry_cost_basis - 1.0)

    def signal(day: pd.Timestamp) -> str | None:
        close = float(closes[day])
        if units == 0.0:
            if close > float(trend[day]) and float(rsi[day]) < RSI_BELOW:
                return "buy"
            return None
        return "sell" if close > float(exit_mean[day]) else None

    for place in range(position[ends[0]], position[ends[-1]] + 1):
        day = days[place]
        if place > position[ends[0]]:
            if fill == NEXT_OPEN and pending is not None:
                execute(day, pending, float(opens[day]))
            pending = None
        wanted = signal(day)
        # The account opens at the first month-end's close, so a close fill starts after it; a
        # next-open order on the last month-end would fill past the study.
        if wanted is not None and fill == SAME_CLOSE and day != ends[0]:
            execute(day, wanted, float(closes[day]))
        elif wanted is not None and fill == NEXT_OPEN and day != ends[-1]:
            pending = wanted
        if place > position[ends[0]]:
            in_spy[day] = units > 0.0
        if day in end_set and day != ends[0]:
            values[day] = cash + units * float(closes[day])
    order = list(values)
    held = [START_VALUE] + [
        (spy_units * float(closes[end]) if spy_units is not None and end >= fills[0][0] else START_VALUE)
        for end in order[1:]
    ]
    return {
        "ends": order,
        "strategy": [float(values[end]) for end in order],
        "benchmark": [float(value) for value in held],
        "basket": [float(value) for value in held],  # ``fund_trend._period`` wants one; dropped
        "trades": fills,
        "trips": trips,
        "held": {end: [SYMBOL] for end in order},
        "in_spy": in_spy,
    }


def _period(run: dict[str, Any], first: int, last: int) -> dict[str, Any]:
    period = fund_trend._period(run, first, last)
    period.pop("basket")
    period.pop("funds_held_mean")
    start, end = run["ends"][first], run["ends"][last]
    sells = [index for index, fill in enumerate(run["trades"]) if fill[1] == "sell"]
    trips = [run["trips"][number] for number, index in enumerate(sells) if start < run["trades"][index][0] <= end]
    period["round_trips"] = {  # each counted in the period of its sale
        "count": len(trips),
        "share_gaining": round(sum(trip > 0 for trip in trips) / len(trips), 3) if trips else None,
        "mean_pct": round(100.0 * sum(trips) / len(trips), 3) if trips else None,
    }
    period["costs_usd"] = round(sum(fill[3] for fill in run["trades"] if start < fill[0] <= end), 2)
    sessions = [held for day, held in run["in_spy"].items() if start < day <= end]
    period["share_of_sessions_in_spy"] = round(sum(sessions) / len(sessions), 4)
    return period


def study(daily: pd.DataFrame, *, now: datetime, include_held_back: bool = False) -> dict[str, Any]:
    """The whole study from SPY's daily history: the judged version (filled at the next open)
    and, with no mark, the literature's (filled at the signal's close). The held-back period's
    figures are computed either way but returned only with ``include_held_back``."""

    table = session_table(daily)
    fund_trend.check_current({SYMBOL: daily}, table, now, (SYMBOL,))
    result: dict[str, Any] = {
        "computed_at": now.isoformat(),
        "research_only": True,
        "symbol": SYMBOL,
        "rule": {
            "rsi_sessions": RSI_SESSIONS, "rsi_below": RSI_BELOW, "trend_sessions": TREND_SESSIONS,
            "exit_sessions": EXIT_SESSIONS, "start_value": START_VALUE, "fee_usd": FEE_USD, "cost_bps": COST_BPS,
            "held_back_from": f"{HELD_BACK_FROM[0]}-{HELD_BACK_FROM[1]:02d}",
        },
        "data": {
            "first": str(table.index[0].date()), "last": str(table.index[-1].date()), "sessions": len(table),
            "stale_opens_before_1998": sum(day < "1998-01-01" for day in table.attrs["stale_opens"]),
            "stale_opens_from_1998": sum(day >= "1998-01-01" for day in table.attrs["stale_opens"]),
        },
        "versions": {},
    }
    for fill in (NEXT_OPEN, SAME_CLOSE):
        run = simulate(table, now, fill)
        last = len(run["ends"]) - 1
        before = [place for place, end in enumerate(run["ends"]) if (end.year, end.month) < HELD_BACK_FROM]
        split = before[-1] if before else 0
        if split < 36 or last <= split:
            raise ValueError("history too short for a test period and a held-back one")
        version: dict[str, Any] = {
            "judged": fill == NEXT_OPEN,
            "first_month_end": run["ends"][0].strftime("%Y-%m-%d"),
            "test": _period(run, 0, split),
        }
        held_back = _period(run, split, last)
        if include_held_back:
            version["held_back"] = held_back
        else:
            version["held_back"] = {"hidden": True, "from": held_back["from"], "to": held_back["to"]}
        result["versions"][fill] = version
    if include_held_back:
        judged = result["versions"][NEXT_OPEN]
        result["passed"] = bool(judged["test"]["mark"]["passed"] and judged["held_back"]["mark"]["passed"])
    return result


__all__ = [
    "EXIT_SESSIONS",
    "NEXT_OPEN",
    "RSI_BELOW",
    "RSI_SESSIONS",
    "SAME_CLOSE",
    "SYMBOL",
    "TREND_SESSIONS",
    "session_table",
    "simulate",
    "study",
    "wilder_rsi",
]
