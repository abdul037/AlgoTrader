"""The turn of the month on SPY (roadmap stage 3, candidate 4) -- RESEARCH ONLY.

Fixed in OPS_LOG on 2026-12-11 before any outcome was seen, and implemented exactly:

* rule (Lakonishok and Smidt 1988; McConnell and Xu 2008): SPY is bought at the close of the
  second-to-last session of each month and sold at the close of the third session of the next
  month, so it earns the last session of a month and the first three of the next; cash at 0%
  otherwise;
* prices are SPY's daily closes with dividends, its whole history; the account starts with
  ``START_VALUE`` at the first month-end in the data and months are counted from the one after
  (the first month in the data is never bought in: it may be a part of a month);
* each trade costs ``FEE_USD`` plus ``COST_BPS`` of its value, with all the money in at each
  purchase;
* beside it: SPY bought at that first month-end at the same costs and never sold;
* complete calendar months only; the months from ``HELD_BACK_FROM`` on are held back and
  reported only when asked for;
* pass mark, candidate 2's three parts (``fund_trend._period``, the same code), in both
  periods: the return is positive, the return per unit of risk is above SPY's, the worst fall
  on month-end values is smaller than SPY's.

It decides nothing and touches no database: ``study`` is a pure function of the prices it is
given. It is finished; its route on the scorecard closed on 2027-01-01, as it read Yahoo.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pandas as pd

from app.research import fund_trend
from app.research.fund_trend import COST_BPS, FEE_USD, HELD_BACK_FROM, START_VALUE
from app.utils import market_calendar

SYMBOL = "SPY"
BUY_SESSIONS_BEFORE_END = 2  # bought at the close of the second-to-last session
SELL_SESSION = 3  # sold at the close of the third session of the next month
MIN_SESSIONS = 10  # a complete month with fewer sessions is not a month of SPY history


def simulate(table: pd.DataFrame, now: datetime) -> dict[str, Any]:
    """The account's value at every month-end from the first one in the data, for the rule and
    for SPY held, and the rule's trades."""

    today = now.astimezone(market_calendar.NEW_YORK)
    closes = table[SYMBOL].loc[table.index < pd.Timestamp(year=today.year, month=today.month, day=1)]
    months = [list(group.index) for _, group in closes.groupby([closes.index.year, closes.index.month])]
    if len(months) < 3:
        raise ValueError("history too short: fewer than three complete months")
    rate = COST_BPS / 10_000.0
    start = months[0][-1]
    cash, units = START_VALUE, 0.0
    values, trades, costs = {start: START_VALUE}, [], 0.0
    held_units = (START_VALUE - FEE_USD) / (1.0 + rate) / float(closes[start])
    for sessions in months[1:]:
        if len(sessions) < MIN_SESSIONS:
            raise ValueError(f"{sessions[0].strftime('%Y-%m')} has {len(sessions)} sessions")
        if units > 0:  # bought near the end of last month: out at the third session's close
            day = sessions[SELL_SESSION - 1]
            proceeds = units * float(closes[day])
            cost = FEE_USD + proceeds * rate
            cash, units = proceeds - cost, 0.0
            costs += cost
            trades.append((day, SYMBOL, "sell", proceeds))
        day = sessions[-BUY_SESSIONS_BEFORE_END]
        bought = (cash - FEE_USD) / (1.0 + rate)
        costs += cash - bought
        units, cash = bought / float(closes[day]), 0.0
        trades.append((day, SYMBOL, "buy", bought))
        values[sessions[-1]] = cash + units * float(closes[sessions[-1]])
    ends = list(values)
    held = [START_VALUE] + [held_units * float(closes[end]) for end in ends[1:]]
    sessions_counted = sum(len(sessions) for sessions in months[1:])
    # Earned: the last session of every month bought in, and the first three of every month
    # entered holding (all but the first of them).
    sessions_earned = (len(months) - 1) + SELL_SESSION * (len(months) - 2)
    return {
        "ends": ends,
        "strategy": [float(values[end]) for end in ends],
        "benchmark": held,
        "basket": held,  # ``fund_trend._period`` wants one; it is dropped from the answer
        "trades": trades,
        "costs": float(costs),
        "held": {end: [SYMBOL] for end in ends},
        "share_of_sessions_held": sessions_earned / sessions_counted,
    }


def _period(run: dict[str, Any], first: int, last: int) -> dict[str, Any]:
    period = fund_trend._period(run, first, last)
    period.pop("basket")
    period.pop("funds_held_mean")
    return period


def study(daily: pd.DataFrame, *, now: datetime, include_held_back: bool = False) -> dict[str, Any]:
    """The whole study from SPY's daily history. The held-back period's figures are computed
    either way but returned only with ``include_held_back``."""

    frames = {SYMBOL: daily}
    table = fund_trend.closes_table(frames, (SYMBOL,))
    fund_trend.check_current(frames, table, now, (SYMBOL,))
    run = simulate(table, now)
    last = len(run["ends"]) - 1
    before = [place for place, end in enumerate(run["ends"]) if (end.year, end.month) < HELD_BACK_FROM]
    split = before[-1] if before else 0
    if split < 36 or last <= split:
        raise ValueError("history too short for a test period and a held-back one")
    result: dict[str, Any] = {
        "computed_at": now.isoformat(),
        "research_only": True,
        "symbol": SYMBOL,
        "rule": {
            "buy_sessions_before_month_end": BUY_SESSIONS_BEFORE_END, "sell_session_of_next_month": SELL_SESSION,
            "start_value": START_VALUE, "fee_usd": FEE_USD, "cost_bps": COST_BPS,
            "held_back_from": f"{HELD_BACK_FROM[0]}-{HELD_BACK_FROM[1]:02d}",
        },
        "data": {
            "first": str(table.index[0].date()),
            "last": str(table.index[-1].date()),
            "rows": int(len(daily)),
            "filled_closes": table.attrs["filled"][SYMBOL],
        },
        "first_month_end": run["ends"][0].strftime("%Y-%m-%d"),
        "share_of_sessions_held": round(run["share_of_sessions_held"], 4),
        "test": _period(run, 0, split),
    }
    held_back = _period(run, split, last)
    if include_held_back:
        result["held_back"] = held_back
        result["costs_usd"] = round(run["costs"], 2)
        result["passed"] = bool(result["test"]["mark"]["passed"] and held_back["mark"]["passed"])
    else:
        result["held_back"] = {"hidden": True, "from": held_back["from"], "to": held_back["to"]}
    return result


__all__ = ["BUY_SESSIONS_BEFORE_END", "SELL_SESSION", "SYMBOL", "simulate", "study"]
