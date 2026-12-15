"""Volatility-managed SPY (roadmap stage 3, candidate 6) -- RESEARCH ONLY.

Fixed in OPS_LOG on 2026-12-15 before any run, and implemented exactly:

* rule (Moreira and Muir 2017; Harvey and others 2018): at each month's last close the
  volatility is the sample standard deviation of SPY's last ``WINDOW`` daily close-to-close
  returns times the square root of ``SESSIONS_A_YEAR``; the share of the account held in SPY
  for the next month is ``TARGET_VOLATILITY`` over that volatility, capped (a volatility of
  zero is held at the cap); it is set at the next session's close, buying or selling the
  difference; the rest is cash at 0%;
* two versions, both judged (``CAPS``): A capped at 1.0, no borrowing; B capped at 2.0, the
  part above the account's value borrowed and charged ``FINANCING_DAILY`` of the borrowed
  amount for each calendar day from one close to the next (the cost model's overnight rate);
* each trade costs ``FEE_USD`` plus ``COST_BPS`` of its value (candidates 2 and 4), solved
  exactly so that the share held after the trade's cost is the rule's share; when there is no
  difference to buy or sell (under ``NOTHING_TO_TRADE_USD``: version A held at 1.0 two months
  running) there is no trade and no fee (the review of 12-15);
* SPY must have a bar on every exchange session from its first bar to the last month-end
  (``market_calendar``, and the closures announced at short notice, ``CLOSED_AT_SHORT_NOTICE``):
  a missing session would make two days one "daily" return or move a month-end (the review);
* the account starts with ``START_VALUE`` at the first month-end with ``WINDOW`` returns;
  beside it SPY bought on the first trade day at the same costs and never sold;
* complete calendar months only; the months from ``HELD_BACK_FROM`` on are held back and
  returned only when asked for;
* pass mark, per version, candidate 2's three parts (``fund_trend._period``, the same code), in
  both periods: the return is positive, the return per unit of risk is above SPY's, the worst
  fall on month-end values is smaller than SPY's. The candidate passes if a version does.

It decides nothing, touches no database and is read by no gate, verdict or trading rule:
``study`` is a pure function of the prices it is given.
"""

from __future__ import annotations

import math
from datetime import date, datetime
from typing import Any

import pandas as pd

from app.research import fund_trend
from app.research.fund_trend import COST_BPS, FEE_USD, HELD_BACK_FROM, START_VALUE
from app.utils import market_calendar

SYMBOL = "SPY"
TARGET_VOLATILITY = 0.15
WINDOW = 21
SESSIONS_A_YEAR = 252
CAPS = {"A": 1.0, "B": 2.0}
FINANCING_DAILY = 0.00015  # CostModel.overnight_fee_daily_pct: 0.015% a calendar day
NOTHING_TO_TRADE_USD = 0.01
# Weekdays the exchange closed at short notice since SPY's first bar (days of mourning, 2001-09,
# a storm); the holiday rules are in ``market_calendar``.
CLOSED_AT_SHORT_NOTICE = frozenset(
    {
        date(1994, 4, 27), date(2001, 9, 11), date(2001, 9, 12), date(2001, 9, 13), date(2001, 9, 14),
        date(2004, 6, 11), date(2007, 1, 2), date(2012, 10, 29), date(2012, 10, 30), date(2018, 12, 5),
        date(2025, 1, 9),
    }
)


def check_sessions(table: pd.DataFrame, through: pd.Timestamp) -> None:
    """Refuse a history with no bar on an exchange session between its first bar and
    ``through``."""

    have = set(table.index)
    missing = [
        day
        for day in pd.bdate_range(table.index[0], through)
        if market_calendar.is_session_day(day.date()) and day.date() not in CLOSED_AT_SHORT_NOTICE and day not in have
    ]
    if missing:
        shown = ", ".join(str(day.date()) for day in missing[:10])
        raise ValueError(f"no bar on {len(missing)} exchange sessions: {shown}")


def share_for(returns: pd.Series, cap: float) -> tuple[float, float]:
    """The volatility of ``returns`` (a year's rate) and the share of the account the rule holds
    for it, capped."""

    if len(returns) != WINDOW or returns.isna().any():
        raise ValueError(f"the volatility needs {WINDOW} daily returns")
    volatility = float(returns.std(ddof=1)) * math.sqrt(SESSIONS_A_YEAR)
    if volatility <= 0.0:
        return volatility, cap
    return volatility, min(cap, TARGET_VOLATILITY / volatility)


def _trade_cost(share: float, value: float, holding: float) -> float:
    """The cost of setting the SPY held to ``share`` of the account's value after the cost
    itself: ``FEE_USD`` plus ``COST_BPS`` of the value traded, solved exactly."""

    rate = COST_BPS / 10_000.0
    buy = (FEE_USD + rate * (share * value - holding)) / (1.0 + rate * share)
    if share * (value - buy) >= holding:
        return buy
    return (FEE_USD + rate * (holding - share * value)) / (1.0 - rate * share)


def simulate(table: pd.DataFrame, now: datetime, cap: float) -> dict[str, Any]:
    """The account's value at every month-end from the first signal on, for the rule and for
    SPY held, with the shares decided, the trades, the costs and the financing."""

    closes = table[SYMBOL]
    returns = closes.pct_change()
    month_ends = fund_trend._month_ends(table, now)
    check_sessions(table, month_ends.index[-1])
    days = list(closes.index)
    position = {day: place for place, day in enumerate(days)}
    signal_ends = [end for end in month_ends.index if position[end] >= WINDOW]
    if len(signal_ends) < 2:
        raise ValueError(f"history too short: fewer than two month-ends with {WINDOW} returns")
    decided: dict[pd.Timestamp, dict[str, float]] = {}
    trade_day: dict[pd.Timestamp, float] = {}
    for end in signal_ends:
        place = position[end]
        volatility, share = share_for(returns.iloc[place - WINDOW + 1 : place + 1], cap)
        decided[end] = {"volatility": volatility, "share": share}
        if end != signal_ends[-1]:  # the last month-end's next month is not complete: never traded
            trade_day[days[place + 1]] = share

    cash, units = START_VALUE, 0.0
    values = {signal_ends[0]: START_VALUE}
    trades: list[tuple[pd.Timestamp, str, float, float]] = []
    financing: dict[pd.Timestamp, float] = {}
    costs = 0.0
    spy_units = None
    ends = set(signal_ends)
    previous = signal_ends[0]
    for day in days[position[signal_ends[0]] + 1 : position[signal_ends[-1]] + 1]:
        price = float(closes[day])
        if cash < 0.0:  # the borrowed part pays for each calendar day since the last close
            charge = -cash * FINANCING_DAILY * (day - previous).days
            cash -= charge
            financing[day] = charge
        if day in trade_day and abs(trade_day[day] * (cash + units * price) - units * price) >= NOTHING_TO_TRADE_USD:
            share = trade_day[day]
            holding = units * price
            value = cash + holding
            cost = _trade_cost(share, value, holding)
            wanted = share * (value - cost)
            trades.append((day, "buy" if wanted >= holding else "sell", abs(wanted - holding), cost))
            units = wanted / price
            cash = value - cost - wanted
            costs += cost
            if spy_units is None:  # SPY held starts on the rule's first trade day
                rate = COST_BPS / 10_000.0
                spy_units = (START_VALUE - FEE_USD) / (1.0 + rate) / price
        if day in ends:
            values[day] = cash + units * price
        previous = day
    order = list(values)
    held = [START_VALUE] + [spy_units * float(closes[end]) for end in order[1:]]
    return {
        "ends": order,
        "strategy": [float(values[end]) for end in order],
        "benchmark": [float(value) for value in held],
        "basket": [float(value) for value in held],  # ``fund_trend._period`` wants one; dropped
        "trades": [(day, side, float(size), float(cost)) for day, side, size, cost in trades],
        "costs": float(costs),
        "financing": financing,
        "decided": decided,
        "held": {end: [SYMBOL] for end in order},
    }


def _period(run: dict[str, Any], first: int, last: int) -> dict[str, Any]:
    period = fund_trend._period(run, first, last)
    period.pop("basket")
    period.pop("funds_held_mean")
    ends = run["ends"]
    shares = [run["decided"][ends[place]]["share"] for place in range(first, last)]
    start, end = ends[first], ends[last]
    period["share_held"] = {
        "mean": round(sum(shares) / len(shares), 4),
        "lowest": round(min(shares), 4),
        "highest": round(max(shares), 4),
        "months_below_1": sum(share < 1.0 for share in shares),
        "months_above_1": sum(share > 1.0 for share in shares),
    }
    period["costs_usd"] = round(sum(trade[3] for trade in run["trades"] if start < trade[0] <= end), 2)
    period["financing_usd"] = round(sum(charge for day, charge in run["financing"].items() if start < day <= end), 2)
    return period


def study(daily: pd.DataFrame, *, now: datetime, include_held_back: bool = False) -> dict[str, Any]:
    """The whole study from SPY's daily history, both versions. The held-back period's figures
    are computed either way but returned only with ``include_held_back``."""

    frames = {SYMBOL: daily}
    table = fund_trend.closes_table(frames, (SYMBOL,))
    fund_trend.check_current(frames, table, now, (SYMBOL,))
    result: dict[str, Any] = {
        "computed_at": now.isoformat(),
        "research_only": True,
        "symbol": SYMBOL,
        "rule": {
            "target_volatility": TARGET_VOLATILITY, "window": WINDOW, "sessions_a_year": SESSIONS_A_YEAR,
            "caps": dict(CAPS), "financing_daily": FINANCING_DAILY, "start_value": START_VALUE,
            "fee_usd": FEE_USD, "cost_bps": COST_BPS,
            "held_back_from": f"{HELD_BACK_FROM[0]}-{HELD_BACK_FROM[1]:02d}",
        },
        "data": {
            "first": str(table.index[0].date()),
            "last": str(table.index[-1].date()),
            "rows": int(len(daily)),
            "filled_closes": table.attrs["filled"][SYMBOL],
        },
        "versions": {},
    }
    passed = []
    for name, cap in CAPS.items():
        run = simulate(table, now, cap)
        last = len(run["ends"]) - 1
        before = [place for place, end in enumerate(run["ends"]) if (end.year, end.month) < HELD_BACK_FROM]
        split = before[-1] if before else 0
        if split < 36 or last <= split:
            raise ValueError("history too short for a test period and a held-back one")
        version: dict[str, Any] = {
            "cap": cap,
            "first_month_end": run["ends"][0].strftime("%Y-%m-%d"),
            "test": _period(run, 0, split),
        }
        held_back = _period(run, split, last)
        if include_held_back:
            version["held_back"] = held_back
            version["passed"] = bool(version["test"]["mark"]["passed"] and held_back["mark"]["passed"])
            version["share_for_next_month"] = round(run["decided"][run["ends"][-1]]["share"], 4)
            passed.append(version["passed"])
        else:
            version["held_back"] = {"hidden": True, "from": held_back["from"], "to": held_back["to"]}
        result["versions"][name] = version
    if include_held_back:
        result["passed"] = any(passed)
    return result


__all__ = [
    "CAPS",
    "CLOSED_AT_SHORT_NOTICE",
    "FINANCING_DAILY",
    "NOTHING_TO_TRADE_USD",
    "SESSIONS_A_YEAR",
    "SYMBOL",
    "TARGET_VOLATILITY",
    "WINDOW",
    "check_sessions",
    "share_for",
    "simulate",
    "study",
]
