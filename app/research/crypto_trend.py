"""Crypto trend by channel breakouts (candidate 16) -- RESEARCH ONLY.

The rule and the mark are in OPS_LOG under 2026-12-29, written before any price was fetched; this
module does exactly that and fits nothing. A pure function of the prices it is given: no database,
no network, read by no gate and no trading rule.
"""

from __future__ import annotations

import math
from datetime import date
from typing import Any

import pandas as pd

COINS = ("BTCUSDT", "ETHUSDT")
ENTRY_DAYS = 55
EXIT_DAYS = 20
COST = 0.011  # a fill: 1% eToro, 0.1% spread and slippage
NIGHT_FEE = 0.115 / 365  # a calendar day, of the position: every short, and longs too at 2x
PARTS = {"test": (date(2017, 12, 1), date(2023, 11, 30)), "held_back": (date(2023, 12, 1), date(2026, 11, 30))}
MIN_TRADES = {"test": 50, "held_back": 25}
MIN_TRADES_PER_COIN = 10
MAX_MISSING = 0.01
ERRORS = 2.0


def targets(closes: list[float], first: int, last: int) -> list[int]:
    """The side wanted after each close from ``first`` to ``last``, flat before; closes before
    ``first`` only fill the channels."""

    if first < ENTRY_DAYS:
        raise ValueError(f"{ENTRY_DAYS} closes are needed before the part starts, there are {first}")
    side, wanted = 0, []
    for i in range(first, last + 1):
        close, short_channel, long_channel = closes[i], closes[i - EXIT_DAYS : i], closes[i - ENTRY_DAYS : i]
        if (side == 1 and close < min(short_channel)) or (side == -1 and close > max(short_channel)):
            side = 0
        if side == 0:
            side = 1 if close > max(long_channel) else -1 if close < min(long_channel) else 0
        wanted.append(side)
    return wanted


def run_coin(table: pd.DataFrame, part: str, *, cost: float = COST, delay: int = 1) -> dict[str, Any]:
    """One coin over one part: a result for each day and the closed trades. A day runs from its
    open to the next open, the part's last day to its close."""

    start, end = PARTS[part]
    days = list(table.index)
    first = next(i for i, day in enumerate(days) if day >= start)
    last = max(i for i, day in enumerate(days) if day <= end)
    span = (end - start).days + 1
    if (span - (last - first + 1)) / span > MAX_MISSING:
        raise ValueError(f"over {MAX_MISSING:.0%} of the days are missing: no test")
    opens, highs, lows, closes = (table[c].tolist() for c in ("open", "high", "low", "close"))
    wanted = targets(closes, first, last)
    side = [0] * delay + wanted[: len(wanted) - delay]

    daily, moves, trades, entry = [], [], [], None
    for n, i in enumerate(range(first, last + 1)):
        before = side[n - 1] if n else 0
        final = i == last
        leaving = closes[i] if final else opens[i + 1]
        nights = 1 if final else (days[i + 1] - days[i]).days
        move = leaving / opens[i] - 1
        result = side[n] * move - cost * abs(side[n] - before) - (NIGHT_FEE * nights if side[n] < 0 else 0.0)
        if final:
            result -= cost * abs(side[n])
        daily.append(result)
        moves.append(move)
        if side[n] and side[n] != before:
            entry = i
        if side[n] and (final or side[n + 1] != side[n]):
            trades.append(_trade(side[n], opens[entry], leaving, highs[entry : i + 1], lows[entry : i + 1],
                                 (days[i] - days[entry]).days + nights, days[entry], cost))
    return {"days": days[first : last + 1], "side": side, "daily": daily, "moves": moves, "trades": trades}


def _trade(side: int, entry: float, leaving: float, highs: list[float], lows: list[float],
           nights: int, day: date, cost: float) -> dict[str, Any]:
    gross = side * (leaving / entry - 1)
    against = 1 - min(lows) / entry if side > 0 else max(highs) / entry - 1
    at_2x = -1.0 if against >= 0.5 else max(-1.0, 2 * (gross - 2 * cost - NIGHT_FEE * nights))
    return {"side": side, "day": day.isoformat(), "nights": nights, "against": against, "at_2x": at_2x,
            "result": gross - 2 * cost - (NIGHT_FEE * nights if side < 0 else 0.0)}


def quarter(day: date) -> tuple[int, int]:
    return day.year + (day.month == 12), day.month % 12 // 3


def by_quarter(days: list[date], values: list[float]) -> list[float]:
    sums: dict[tuple[int, int], float] = {}
    for day, value in zip(days, values, strict=True):
        sums[quarter(day)] = sums.get(quarter(day), 0.0) + value
    return list(sums.values())


def in_errors(values: list[float]) -> dict[str, float]:
    mean = sum(values) / len(values)
    error = math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1) / len(values))
    return {"mean": mean, "error": error, "errors": mean / error if error else 0.0, "n": len(values)}


def study(prices: dict[str, pd.DataFrame], part: str, *, cost: float = COST, delay: int = 1) -> dict[str, Any]:
    runs = {coin: run_coin(prices[coin], part, cost=cost, delay=delay) for coin in COINS}
    days = runs[COINS[0]]["days"]
    if any(run["days"] != days for run in runs.values()):
        raise ValueError("the coins do not have the same days")
    share = 1 / len(COINS)
    result = [share * sum(run["daily"][n] for run in runs.values()) for n in range(len(days))]
    exposure = {coin: sum(run["side"]) / len(days) for coin, run in runs.items()}
    holding = [share * sum(exposure[c] * run["moves"][n] for c, run in runs.items()) for n in range(len(days))]
    trades = [trade for run in runs.values() for trade in run["trades"]]
    quarters = in_errors(by_quarter(days, result))
    lead = in_errors(by_quarter(days, [a - b for a, b in zip(result, holding, strict=True)]))
    counts = {coin: len(run["trades"]) for coin, run in runs.items()}
    mean_trade = _mean([t["result"] for t in trades])
    checks = {
        "enough_trades": len(trades) >= MIN_TRADES[part] and min(counts.values()) >= MIN_TRADES_PER_COIN,
        "average_quarter": quarters["errors"] >= ERRORS,
        "average_trade": mean_trade > 0,
        "not_just_the_rise": lead["errors"] >= ERRORS if part == "test" else lead["mean"] > 0,
    }
    return {
        "part": part, "days": len(days), "quarters": quarters, "lead": lead, "exposure": exposure,
        "trades": counts, "mean_trade": mean_trade, "winners": sum(t["result"] > 0 for t in trades),
        "a_year": 4 * quarters["mean"], "checks": checks, "passed": all(checks.values()),
        "shown": {
            "coins_a_year": {c: 4 * in_errors(by_quarter(days, run["daily"]))["mean"] for c, run in runs.items()},
            "longs": _side(trades, 1), "shorts": _side(trades, -1),
            "at_2x": {"mean_trade": _mean([t["at_2x"] for t in trades]), "all_lost": sum(t["at_2x"] <= -1 for t in trades)},
            "worst_trade": min((t["result"] for t in trades), default=0.0),
            "by_quarter": by_quarter(days, result),
        },
    }


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _side(trades: list[dict[str, Any]], side: int) -> dict[str, float]:
    results = [t["result"] for t in trades if t["side"] == side]
    return {"n": len(results), "mean_trade": _mean(results), "sum": sum(results)}
