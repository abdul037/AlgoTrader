"""Trend-following across a basket of funds (roadmap stage 3, candidate 2) -- RESEARCH ONLY.

Everything that defines the test was written into OPS_LOG on 2026-12-11 before any price was
seen, and this module implements exactly that, with nothing fitted here:

* basket: ``FUNDS``, ten funds;
* rule (the published 10-month timing model, Faber 2007): on the last trading day of a month a
  fund is held for the next month if its close is above the average of its last
  ``AVERAGE_MONTHS`` month-end closes;
* a fund that comes in is bought with a tenth of the account's value on that day (or the cash
  left, if less); a fund that stays is not touched; a fund that goes out is sold whole; money
  not in a fund is cash at 0%;
* prices are daily closes with dividends included; a month-end signal is traded at the next
  session's close; each trade costs ``FEE_USD`` plus ``COST_BPS`` of its value;
* complete calendar months only, counted from the month after the first month-end at which
  every fund has ``AVERAGE_MONTHS`` month-ends; the last ``HELD_BACK_MONTHS`` of them as of
  2026-12-11, that is every month from ``HELD_BACK_FROM`` on, are held back and reported only
  when asked for;
* beside it, both bought on the first trade day at the same costs and never sold: ``BENCHMARK``
  with all the money, and the ten funds with a tenth each;
* pass mark, in the test period and again in the held-back period: the return is positive,
  the return per unit of risk (mean monthly return over its sample standard deviation) is
  higher than the benchmark's, and the worst fall on month-end values is smaller than the
  benchmark's.

It decides nothing. Nothing here is read by a gate, a verdict, a paper rule or an eToro rule,
and it touches no database: ``study`` is a pure function of the prices it is given, and the
only caller is the read-only route ``GET /scorecard/fund-trend`` (app/dashboard/scorecard.py).
"""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import datetime
from typing import Any

import pandas as pd

from app.utils import market_calendar

FUNDS = ("SPY", "QQQ", "IWM", "EFA", "EEM", "TLT", "IEF", "GLD", "DBC", "VNQ")
BENCHMARK = "SPY"
AVERAGE_MONTHS = 10
HELD_BACK_MONTHS = 36
# The first held-back month, fixed (the last 36 complete months when the test was written down,
# 2026-12-11): a later call cannot slide the split and show a held-back month as a test one.
HELD_BACK_FROM = (2023, 12)
START_VALUE = 10_000.0
FEE_USD = 1.0
COST_BPS = 5.0
STALE_DAYS = 10  # a fund whose last bar is older than this is not the fund's history to date
FILL_DAYS = 3  # a fund's missing session takes its last close, for at most this many sessions
Z95 = 1.96


def fetch_daily(loader: Callable[..., pd.DataFrame], funds: tuple[str, ...] = FUNDS) -> dict[str, pd.DataFrame]:
    """Each fund's whole daily history with dividends included, through ``loader`` (the bot's
    ``load_yfinance_history``). Raises when a fund cannot be had: there is no study on nine."""

    return {fund: loader(fund, period="max", interval="1d", auto_adjust=True) for fund in funds}


def closes_table(daily: dict[str, pd.DataFrame], funds: tuple[str, ...] = FUNDS) -> pd.DataFrame:
    """Daily closes, a column a fund, indexed by New York session date, from the first day every
    fund has a close."""

    columns = {}
    for fund in funds:
        frame = daily.get(fund)
        if frame is None or len(frame) == 0:
            raise ValueError(f"no history for {fund}")
        stamps = pd.to_datetime(frame["timestamp"], utc=True).dt.tz_convert(market_calendar.NEW_YORK)
        series = pd.Series(frame["close"].astype(float).to_numpy(), index=stamps.dt.tz_localize(None).dt.normalize())
        columns[fund] = series[~series.index.duplicated(keep="last")]
    table = pd.DataFrame(columns).sort_index()
    if (table.index.dayofweek >= 5).any():
        # Daily bars stamped at midnight UTC, say, would all read as the day before.
        raise ValueError("history has a bar on a Saturday or Sunday: its dates are not session dates")
    first = max(series.index.min() for series in columns.values())
    table = table.loc[table.index >= first]
    table.attrs["filled"] = {fund: int(table[fund].isna().sum()) for fund in funds}
    table = table.ffill(limit=FILL_DAYS)  # forward only: a missing close takes the one before it
    if table.isna().any().any():
        gaps = sorted(fund for fund in funds if table[fund].isna().any())
        raise ValueError(f"history has gaps longer than {FILL_DAYS} sessions: {', '.join(gaps)}")
    if (table <= 0).any().any():
        raise ValueError("history has a close at or below zero")
    return table


def _month_ends(table: pd.DataFrame, now: datetime) -> pd.DataFrame:
    """The last close of each complete calendar month (the month ``now`` is in is not one)."""

    today = now.astimezone(market_calendar.NEW_YORK)
    complete = table.loc[table.index < pd.Timestamp(year=today.year, month=today.month, day=1)]
    return complete.groupby([complete.index.year, complete.index.month]).tail(1)


def simulate(table: pd.DataFrame, month_ends: pd.DataFrame, funds: tuple[str, ...]) -> dict[str, Any]:
    """The account's value at every month-end from the first signal on, for the rule and for
    the two things it is compared with, and what the rule traded."""

    signal_ends = month_ends.index[AVERAGE_MONTHS - 1 :]
    if len(signal_ends) < 2:
        raise ValueError("history too short: fewer than two month-ends with a 10-month average")
    held_next = month_ends > month_ends.rolling(AVERAGE_MONTHS).mean()
    days = table.index
    position = {day: place for place, day in enumerate(days)}
    trade_day = {}
    for end in signal_ends[:-1]:  # the last signal's month is not complete yet: never traded
        trade_day[days[position[end] + 1]] = end

    cash, units = START_VALUE, dict.fromkeys(funds, 0.0)
    values, trades, costs = {signal_ends[0]: START_VALUE}, [], 0.0
    spy_units = basket_units = None
    month_end_days = set(signal_ends)
    rate = COST_BPS / 10_000.0
    for day in days[position[signal_ends[0]] + 1 : position[signal_ends[-1]] + 1]:
        prices = table.loc[day]
        if day in trade_day:
            wanted = held_next.loc[trade_day[day]]
            for fund in funds:  # sales first: their money is there for the purchases
                if units[fund] > 0 and not bool(wanted[fund]):
                    proceeds = units[fund] * prices[fund]
                    cost = FEE_USD + proceeds * rate
                    cash += proceeds - cost
                    costs += cost
                    trades.append((day, fund, "sell", round(proceeds, 2)))
                    units[fund] = 0.0
            for fund in funds:
                if units[fund] == 0 and bool(wanted[fund]):
                    total = cash + sum(units[name] * prices[name] for name in funds)
                    spend = min(total / len(funds), cash)
                    if spend <= FEE_USD:
                        continue
                    bought = (spend - FEE_USD) / (1.0 + rate)
                    units[fund] = bought / prices[fund]
                    cash -= spend
                    costs += spend - bought
                    trades.append((day, fund, "buy", round(bought, 2)))
            if spy_units is None:  # both comparisons start on the rule's first trade day
                spy_units = (START_VALUE - FEE_USD) / (1.0 + rate) / prices[BENCHMARK]
                tenth = START_VALUE / len(funds)
                basket_units = {name: (tenth - FEE_USD) / (1.0 + rate) / prices[name] for name in funds}
        if day in month_end_days:
            values[day] = cash + sum(units[name] * prices[name] for name in funds)
    ends = list(values)
    closes = table.loc[ends]
    spy = [START_VALUE] + [spy_units * closes.loc[end, BENCHMARK] for end in ends[1:]]
    basket = [START_VALUE] + [sum(basket_units[name] * closes.loc[end, name] for name in funds) for end in ends[1:]]
    return {  # plain floats: the figures and the mark's parts go out as JSON
        "ends": ends,
        "strategy": [float(values[end]) for end in ends],
        "benchmark": [float(value) for value in spy],
        "basket": [float(value) for value in basket],
        "trades": [(day, fund, side, float(value)) for day, fund, side, value in trades],
        "costs": float(costs),
        "held": {end: [fund for fund in funds if bool(held_next.loc[end, fund])] for end in signal_ends},
    }


def _figures(values: list[float]) -> dict[str, Any]:
    """Return, yearly rate, return per unit of risk and worst fall of a run of month-end values
    (the first is the value the period starts from)."""

    months = len(values) - 1
    returns = [values[i] / values[i - 1] - 1.0 for i in range(1, len(values))]
    mean = sum(returns) / months
    spread = math.sqrt(sum((value - mean) ** 2 for value in returns) / (months - 1)) if months > 1 else 0.0
    peak, worst = values[0], 0.0
    for value in values:
        peak = max(peak, value)
        worst = min(worst, value / peak - 1.0)
    total = values[-1] / values[0] - 1.0
    return {
        "months": months,
        "return_pct": round(100.0 * total, 2),
        "yearly_pct": round(100.0 * ((1.0 + total) ** (12.0 / months) - 1.0), 2),
        "per_risk": round(mean / spread, 4) if spread > 0 else None,
        "worst_fall_pct": round(100.0 * worst, 2),
        "end_value": round(values[-1], 2),
        "_returns": returns,
        "_exact": (total, mean / spread if spread > 0 else None, worst),  # the mark reads these
    }


def _period(run: dict[str, Any], first: int, last: int) -> dict[str, Any]:
    """The figures of the months ``first + 1`` to ``last`` (places in ``run['ends']``; the value
    at ``first`` is the period's start) and the pass mark's three parts."""

    ends = run["ends"]
    parts = {name: _figures(run[name][first : last + 1]) for name in ("strategy", "benchmark", "basket")}
    ours, theirs = parts["strategy"], parts["benchmark"]
    gaps = [a - b for a, b in zip(ours["_returns"], theirs["_returns"], strict=True)]
    count = len(gaps)
    mean = sum(gaps) / count
    error = math.sqrt(sum((gap - mean) ** 2 for gap in gaps) / (count - 1) / count) if count > 1 else 0.0
    years: dict[int, list[float]] = {}
    for place in range(first + 1, last + 1):
        year = years.setdefault(ends[place].year, [1.0, 1.0])
        year[0] *= run["strategy"][place] / run["strategy"][place - 1]
        year[1] *= run["benchmark"][place] / run["benchmark"][place - 1]
    start, end = ends[first], ends[last]
    in_period = [trade for trade in run["trades"] if start < trade[0] <= end]
    held = [len(run["held"][ends[place]]) for place in range(first, last)]
    (total, ratio, worst), (_, their_ratio, their_worst) = ours["_exact"], theirs["_exact"]
    mark = {  # on the unrounded figures: a rounded tie must not decide a part
        "return_positive": bool(total > 0),
        "per_risk_above_benchmark": bool(ratio is not None and their_ratio is not None and ratio > their_ratio),
        "worst_fall_smaller": bool(worst > their_worst),
    }
    mark["passed"] = all(mark.values())
    for figures in parts.values():
        figures.pop("_returns")
        figures.pop("_exact")
    return {
        "from": ends[first + 1].strftime("%Y-%m"),
        "to": end.strftime("%Y-%m"),
        **parts,
        "monthly_gap_to_benchmark_pct": {
            "mean": round(100.0 * mean, 3),
            "low": round(100.0 * (mean - Z95 * error), 3),
            "high": round(100.0 * (mean + Z95 * error), 3),
        },
        "years": [[year, round(100.0 * (a - 1.0), 1), round(100.0 * (b - 1.0), 1)] for year, (a, b) in years.items()],
        "trades": len(in_period),
        "funds_held_mean": round(sum(held) / len(held), 2),
        "mark": mark,
    }


def check_current(
    daily: dict[str, pd.DataFrame], table: pd.DataFrame, now: datetime, funds: tuple[str, ...]
) -> None:
    """Refuse a history that is not the funds' history to date: one that ends more than
    ``STALE_DAYS`` ago, or in which a fund has no close of its own on the last session of the
    last complete month (that month would be valued on an earlier day and say nothing)."""

    today = now.astimezone(market_calendar.NEW_YORK).date()
    age = (pd.Timestamp(today) - table.index[-1]).days
    if age > STALE_DAYS:
        raise ValueError(f"history ends {table.index[-1].date()}, {age} days ago")
    month_end = pd.Timestamp(market_calendar.previous_session_day(today.replace(day=1)))
    for fund in funds:
        stamps = pd.to_datetime(daily[fund]["timestamp"], utc=True).dt.tz_convert(market_calendar.NEW_YORK)
        if not (stamps.dt.tz_localize(None).dt.normalize() == month_end).any():
            raise ValueError(f"{fund} has no close on {month_end.date()}, the last month-end")


def study(
    daily: dict[str, pd.DataFrame],
    *,
    now: datetime,
    include_held_back: bool = False,
    funds: tuple[str, ...] = FUNDS,
) -> dict[str, Any]:
    """The whole study from the funds' daily histories. The held-back period's figures are
    computed either way but returned only with ``include_held_back``."""

    table = closes_table(daily, funds)
    check_current(daily, table, now, funds)
    run = simulate(table, _month_ends(table, now), funds)
    last = len(run["ends"]) - 1
    before = [place for place, end in enumerate(run["ends"]) if (end.year, end.month) < HELD_BACK_FROM]
    split = before[-1] if before else 0
    if split < HELD_BACK_MONTHS or last <= split:
        raise ValueError("history too short for a test period longer than the held-back one")
    result: dict[str, Any] = {
        "computed_at": now.isoformat(),
        "research_only": True,
        "funds": list(funds),
        "benchmark": BENCHMARK,
        "rule": {
            "average_months": AVERAGE_MONTHS, "held_back_months": HELD_BACK_MONTHS, "start_value": START_VALUE,
            "fee_usd": FEE_USD, "cost_bps": COST_BPS,
        },
        "data": {
            fund: {
                "first": str(pd.to_datetime(daily[fund]["timestamp"], utc=True).min().date()),
                "last": str(pd.to_datetime(daily[fund]["timestamp"], utc=True).max().date()),
                "rows": int(len(daily[fund])),
                "filled_closes": table.attrs["filled"][fund],
            }
            for fund in funds
        },
        "first_signal": run["ends"][0].strftime("%Y-%m-%d"),
        "test": _period(run, 0, split),
    }
    held_back = _period(run, split, last)
    if include_held_back:
        result["held_back"] = held_back
        result["costs_usd"] = round(run["costs"], 2)
        result["held_after_last_month"] = run["held"][run["ends"][-1]]
        result["passed"] = bool(result["test"]["mark"]["passed"] and held_back["mark"]["passed"])
    else:
        result["held_back"] = {"hidden": True, "from": held_back["from"], "to": held_back["to"]}
    return result


__all__ = [
    "AVERAGE_MONTHS",
    "BENCHMARK",
    "COST_BPS",
    "FEE_USD",
    "FUNDS",
    "HELD_BACK_FROM",
    "HELD_BACK_MONTHS",
    "START_VALUE",
    "check_current",
    "closes_table",
    "fetch_daily",
    "simulate",
    "study",
]
