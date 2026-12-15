"""Rotation across the nine sector funds (roadmap stage 3, candidate 7) -- RESEARCH ONLY.

Fixed in OPS_LOG on 2026-12-15 before any run, and implemented exactly:

* funds: ``FUNDS``, the nine original sector funds; ``BENCHMARK`` is SPY;
* rule (Moskowitz and Grinblatt 1999; Faber 2010): at each month's last close each fund's
  return over the last ``LOOKBACK_MONTHS`` months (its month-end close over the month-end close
  that many months before) ranks the nine, and the top ``HOLD`` are held for the next month; a
  tie goes to the fund first in alphabetical order;
* traded at the next session's close, as candidate 2: a fund that drops out is sold whole, a
  fund that stays is not touched, a fund that comes in is bought with a third of the account's
  value (or the cash left, if less); sales first; cash earns 0%;
* each trade costs ``FEE_USD`` plus ``COST_BPS`` of its value; ``START_VALUE`` at the first
  month-end with ``LOOKBACK_MONTHS`` months behind it; beside it SPY, and the nine funds in
  equal parts, both bought on the first trade day at the same costs and held;
* every fund must have a bar on every exchange session (``vol_managed.check_sessions``, and no
  close filled in by ``fund_trend.closes_table``), and none on a day the exchange was shut
  (``check_no_closed_days``; the review of 12-15);
* complete calendar months only; the months from ``HELD_BACK_FROM`` on are held back and
  returned only when asked for;
* pass mark, one version, candidate 2's three parts (``fund_trend._period``, the same code), in
  both periods: the return is positive, the return per unit of risk is above SPY's, the worst
  fall on month-end values is smaller than SPY's.

It decides nothing, touches no database and is read by no gate, verdict or trading rule:
``study`` is a pure function of the prices it is given.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pandas as pd

from app.research import fund_trend, vol_managed
from app.research.fund_trend import COST_BPS, FEE_USD, HELD_BACK_FROM, START_VALUE
from app.utils import market_calendar

FUNDS = ("XLB", "XLE", "XLF", "XLI", "XLK", "XLP", "XLU", "XLV", "XLY")
BENCHMARK = "SPY"
LOOKBACK_MONTHS = 12
HOLD = 3


def check_no_closed_days(table: pd.DataFrame, through: pd.Timestamp) -> None:
    """Refuse a bar on a weekday the exchange was shut, up to ``through`` (a bar there could be
    taken for a session and traded at). The calendar's rules hold from 1998, this study's
    years; before 1998 the exchange was open on Martin Luther King Jr. Day."""

    shut = [
        day
        for day in table.index[table.index <= through]
        if not market_calendar.is_session_day(day.date()) or day.date() in vol_managed.CLOSED_AT_SHORT_NOTICE
    ]
    if shut:
        raise ValueError(f"a bar on {len(shut)} days the exchange was shut: {', '.join(str(d.date()) for d in shut[:10])}")


def ranked(month_ends: pd.DataFrame, place: int) -> list[str]:
    """The funds to hold after the month-end at ``place``: the top ``HOLD`` by their return over
    the last ``LOOKBACK_MONTHS`` months, a tie going to the fund first in alphabetical order."""

    if place < LOOKBACK_MONTHS:
        raise ValueError(f"a ranking needs {LOOKBACK_MONTHS} month-ends before it")
    now, then = month_ends.iloc[place], month_ends.iloc[place - LOOKBACK_MONTHS]
    returns = {fund: float(now[fund]) / float(then[fund]) - 1.0 for fund in FUNDS}
    return sorted(FUNDS, key=lambda fund: (-returns[fund], fund))[:HOLD]


def simulate(table: pd.DataFrame, now: datetime) -> dict[str, Any]:
    """The account's value at every month-end from the first signal on, for the rule, for SPY
    held and for the nine funds held in equal parts, and what the rule traded."""

    month_ends = fund_trend._month_ends(table, now)
    if len(month_ends) < LOOKBACK_MONTHS + 2:
        raise ValueError("history too short: fewer than two month-ends with a year behind them")
    vol_managed.check_sessions(table, month_ends.index[-1])
    check_no_closed_days(table, month_ends.index[-1])
    signal_ends = list(month_ends.index[LOOKBACK_MONTHS:])
    held_next = {end: ranked(month_ends, LOOKBACK_MONTHS + i) for i, end in enumerate(signal_ends)}
    days = list(table.index)
    position = {day: place for place, day in enumerate(days)}
    trade_day = {days[position[end] + 1]: end for end in signal_ends[:-1]}

    rate = COST_BPS / 10_000.0
    cash, units = START_VALUE, dict.fromkeys(FUNDS, 0.0)
    values = {signal_ends[0]: START_VALUE}
    trades: list[tuple[pd.Timestamp, str, str, float, float]] = []
    holding: dict[pd.Timestamp, dict[str, float]] = {}
    costs = 0.0
    spy_units = basket_units = None
    ends = set(signal_ends)
    for day in days[position[signal_ends[0]] + 1 : position[signal_ends[-1]] + 1]:
        prices = table.loc[day]
        if day in trade_day:
            wanted = held_next[trade_day[day]]
            for fund in FUNDS:  # sales first: their money is there for the purchases
                if units[fund] > 0 and fund not in wanted:
                    proceeds = units[fund] * float(prices[fund])
                    cost = FEE_USD + proceeds * rate
                    cash += proceeds - cost
                    costs += cost
                    trades.append((day, fund, "sell", proceeds, cost))
                    units[fund] = 0.0
            for fund in wanted:
                if units[fund] == 0:
                    total = cash + sum(units[name] * float(prices[name]) for name in FUNDS)
                    spend = min(total / HOLD, cash)
                    if spend <= FEE_USD:
                        continue
                    bought = (spend - FEE_USD) / (1.0 + rate)
                    units[fund] = bought / float(prices[fund])
                    cash -= spend
                    costs += spend - bought
                    trades.append((day, fund, "buy", bought, spend - bought))
            if spy_units is None:  # both comparisons start on the rule's first trade day
                spy_units = (START_VALUE - FEE_USD) / (1.0 + rate) / float(prices[BENCHMARK])
                part = START_VALUE / len(FUNDS)
                basket_units = {name: (part - FEE_USD) / (1.0 + rate) / float(prices[name]) for name in FUNDS}
        if day in ends:
            worth = {name: units[name] * float(prices[name]) for name in FUNDS if units[name] > 0}
            values[day] = cash + sum(worth.values())
            holding[day] = {
                "funds": float(len(worth)),
                "cash_share": cash / values[day],
                "largest_share": max(worth.values(), default=0.0) / values[day],
            }
    order = list(values)
    closes = table.loc[order]
    spy = [START_VALUE] + [spy_units * float(closes.loc[end, BENCHMARK]) for end in order[1:]]
    basket = [START_VALUE] + [
        sum(basket_units[name] * float(closes.loc[end, name]) for name in FUNDS) for end in order[1:]
    ]
    return {
        "ends": order,
        "strategy": [float(values[end]) for end in order],
        "benchmark": [float(value) for value in spy],
        "basket": [float(value) for value in basket],
        "trades": [(day, fund, side, float(value), float(cost)) for day, fund, side, value, cost in trades],
        "costs": float(costs),
        "held": {end: list(held_next[end]) for end in signal_ends},
        "holding": holding,
    }


def _period(run: dict[str, Any], first: int, last: int) -> dict[str, Any]:
    """Candidate 2's figures and mark for a period, with what was in fact held: the funds held
    and the cash and largest fund's shares at the month-end that closes each of the period's
    months (what was held through it), and the period's own costs (the review of 12-15)."""

    period = fund_trend._period(run, first, last)
    period.pop("funds_held_mean")  # it counts the ranking's three, not what was held
    ends = run["ends"]
    after = [run["holding"][ends[place]] for place in range(first + 1, last + 1)]
    period["holding_at_month_ends"] = {
        "funds_mean": round(sum(entry["funds"] for entry in after) / len(after), 3),
        "cash_share_mean": round(sum(entry["cash_share"] for entry in after) / len(after), 4),
        "cash_share_highest": round(max(entry["cash_share"] for entry in after), 4),
        "largest_fund_share_highest": round(max(entry["largest_share"] for entry in after), 4),
    }
    start, end = ends[first], ends[last]
    period["costs_usd"] = round(sum(trade[4] for trade in run["trades"] if start < trade[0] <= end), 2)
    return period


def study(daily: dict[str, pd.DataFrame], *, now: datetime, include_held_back: bool = False) -> dict[str, Any]:
    """The whole study from the ten funds' daily histories. The held-back period's figures are
    computed either way but returned only with ``include_held_back``."""

    funds = (BENCHMARK, *FUNDS)
    table = fund_trend.closes_table(daily, funds)
    filled = {fund: count for fund, count in table.attrs["filled"].items() if count}
    if filled:
        raise ValueError(f"closes filled in, so a fund has no bar on a session: {filled}")
    fund_trend.check_current(daily, table, now, funds)
    run = simulate(table, now)
    last = len(run["ends"]) - 1
    before = [place for place, end in enumerate(run["ends"]) if (end.year, end.month) < HELD_BACK_FROM]
    split = before[-1] if before else 0
    if split < 36 or last <= split:
        raise ValueError("history too short for a test period and a held-back one")
    result: dict[str, Any] = {
        "computed_at": now.isoformat(),
        "research_only": True,
        "funds": list(FUNDS),
        "benchmark": BENCHMARK,
        "rule": {
            "lookback_months": LOOKBACK_MONTHS, "hold": HOLD, "start_value": START_VALUE,
            "fee_usd": FEE_USD, "cost_bps": COST_BPS,
            "held_back_from": f"{HELD_BACK_FROM[0]}-{HELD_BACK_FROM[1]:02d}",
        },
        "data": {"first": str(table.index[0].date()), "last": str(table.index[-1].date()), "sessions": len(table)},
        "first_signal": run["ends"][0].strftime("%Y-%m-%d"),
        "test": _period(run, 0, split),
    }
    held_back = _period(run, split, last)
    if include_held_back:
        result["held_back"] = held_back
        result["held_for_next_month"] = run["held"][run["ends"][-1]]
        result["passed"] = bool(result["test"]["mark"]["passed"] and held_back["mark"]["passed"])
    else:
        result["held_back"] = {"hidden": True, "from": held_back["from"], "to": held_back["to"]}
    return result


__all__ = ["BENCHMARK", "FUNDS", "HOLD", "LOOKBACK_MONTHS", "check_no_closed_days", "ranked", "simulate", "study"]
