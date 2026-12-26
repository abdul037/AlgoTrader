"""What to hold in place of SPY alone (roadmap stage 3, candidates 10 and 11) -- RESEARCH ONLY.

Fixed in OPS_LOG on 2026-12-26 before any price was fetched, and implemented exactly:

* ``PERMANENT`` (10): Harry Browne's permanent portfolio, a quarter each in SPY, TLT, GLD and SHY.
  At each month's last close the shares are read; when one is below ``BAND_LOW`` or above
  ``BAND_HIGH`` all four are set back to a quarter at the next session's close;
* ``LOW_VOLATILITY`` (11): USMV, bought once and held;
* both start with ``START_VALUE`` at the first month-end at which every fund has a close and buy
  at the next session's close; each trade costs ``FEE_USD`` plus ``COST_BPS`` of its value; SPY is
  bought beside them the same day at the same costs and held;
* shown beside, with no mark: 10 without gold (its quarter in SHY too), and SHY held (11);
* complete months only; the months from ``HELD_BACK_FROM`` on are held back;
* pass mark, in both periods: candidate 2's three parts (``fund_trend._period``, the same code)
  and a fourth: the return above short Treasuries (SHY, month by month, no costs) per unit of its
  own risk is above SPY's. The three alone count interest as skill.

It decides nothing, touches no database and is read by no gate, verdict or trading rule.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any

import pandas as pd

from app.research import fund_trend, vol_managed
from app.research.fund_trend import COST_BPS, FEE_USD, HELD_BACK_FROM, START_VALUE
from app.research.sector_rotation import check_no_closed_days
from app.utils import market_calendar

BENCHMARK = "SPY"
CASH_FUND = "SHY"
BAND_LOW, BAND_HIGH = 0.15, 0.35
PERMANENT = {"SPY": 0.25, "TLT": 0.25, "GLD": 0.25, "SHY": 0.25}
WITHOUT_GOLD = {"SPY": 0.25, "TLT": 0.25, "SHY": 0.50}
LOW_VOLATILITY = {"USMV": 1.0}
SHORT_TREASURIES = {"SHY": 1.0}
CANDIDATES: dict[str, dict[str, Any]] = {
    "10_permanent_portfolio": {"mix": PERMANENT, "shown": WITHOUT_GOLD, "banded": True},
    "11_low_volatility": {"mix": LOW_VOLATILITY, "shown": SHORT_TREASURIES, "banded": False},
}
FUNDS = ("SPY", "TLT", "GLD", "SHY", "USMV")
RATE = COST_BPS / 10_000.0
CLOSE_TOLERANCE = 0.001  # a close this far outside its day's low and high is refused (candidate 9's)
UNDONE_JUMP = 0.08  # counted and shown: a one-day move this large mostly undone the next day


def check_closes(fund: str, frame: pd.DataFrame) -> dict[str, int]:
    """Candidate 9's checks on the closes, the only prices used here: refuse two bars on one day
    and a close outside its own day's low and high; count repeated closes (normal for SHY) and
    one-day jumps undone the next day."""

    stamps = pd.to_datetime(frame["timestamp"], utc=True).dt.tz_convert(market_calendar.NEW_YORK).dt.date
    if stamps.duplicated().any():
        raise ValueError(f"{fund}: two bars on one day: {stamps[stamps.duplicated()].iloc[0]}")
    close = frame["close"].astype(float)
    outside = (close < frame["low"].astype(float) * (1.0 - CLOSE_TOLERANCE)) | (
        close > frame["high"].astype(float) * (1.0 + CLOSE_TOLERANCE)
    )
    if outside.any():
        raise ValueError(f"{fund}: a close outside its day's range on {int(outside.sum())} days: {stamps[outside].iloc[0]}")
    move, nxt = close / close.shift(1) - 1.0, close.shift(-1) / close - 1.0
    undone = (move.abs() > UNDONE_JUMP) & (nxt.abs() > move.abs() / 2.0) & (move * nxt < 0)
    return {"repeated_closes": int((close == close.shift(1)).sum()), "jumps_undone": int(undone.sum())}


def funds_of(candidate: str) -> tuple[str, ...]:
    """The funds a candidate needs: its own, SPY beside it and SHY for the fourth part."""

    entry = CANDIDATES[candidate]
    return tuple(fund for fund in FUNDS if fund in {*entry["mix"], *entry["shown"], BENCHMARK, CASH_FUND})


def out_of_band(worth: dict[str, float], weights: dict[str, float]) -> bool:
    """Whether a part has left the band. Browne's 15% and 35% are a quarter less and plus a tenth:
    the version without gold keeps that distance around its half in SHY."""

    total = sum(worth.values())
    low, high = 0.25 - BAND_LOW, BAND_HIGH - 0.25
    return any(
        worth[fund] / total < weight - low or worth[fund] / total > weight + high for fund, weight in weights.items()
    )


def set_to_weights(worth: dict[str, float], weights: dict[str, float], cash: float) -> tuple[dict[str, float], list[tuple[str, str, float, float]]]:
    """The value of each part after setting them to ``weights`` of what is left once the trades'
    own costs are paid, and the trades (fund, side, value, cost)."""

    total = cash + sum(worth.values())
    left = total
    for _ in range(200):  # the costs depend on the trades and the trades on the costs
        moves = {fund: weight * left - worth[fund] for fund, weight in weights.items()}
        costs = {fund: FEE_USD + abs(move) * RATE if abs(move) > 1e-9 else 0.0 for fund, move in moves.items()}
        after = total - sum(costs.values())
        if abs(after - left) < 1e-10:
            break
        left = after
    trades = [(fund, "buy" if moves[fund] > 0 else "sell", abs(moves[fund]), costs[fund]) for fund in weights if costs[fund] > 0]
    return {fund: weight * left for fund, weight in weights.items()}, trades


def hold(table: pd.DataFrame, ends: list[pd.Timestamp], weights: dict[str, float], *, banded: bool) -> dict[str, Any]:
    """The value at every month-end of ``weights`` bought the session after ``ends[0]``, and set
    back after a month-end that finds a part out of its band (``banded``)."""

    days = list(table.index)
    after = {end: days[days.index(end) + 1] for end in ends[:-1]}
    values, trades = [START_VALUE], []

    def trade(day: pd.Timestamp, worth: dict[str, float], cash: float) -> dict[str, float]:
        parts, made = set_to_weights(worth, weights, cash)
        trades.extend((day, fund, side, value, cost) for fund, side, value, cost in made)
        return {fund: parts[fund] / float(table.at[day, fund]) for fund in weights}

    units = trade(after[ends[0]], dict.fromkeys(weights, 0.0), START_VALUE)
    for place, end in enumerate(ends[1:], start=1):
        worth = {fund: units[fund] * float(table.at[end, fund]) for fund in weights}
        values.append(sum(worth.values()))
        if banded and place < len(ends) - 1 and out_of_band(worth, weights):
            day = after[end]
            units = trade(day, {fund: units[fund] * float(table.at[day, fund]) for fund in weights}, 0.0)
    return {"values": values, "trades": trades}


def simulate(table: pd.DataFrame, now: datetime, candidate: str) -> dict[str, Any]:
    entry = CANDIDATES[candidate]
    month_ends = fund_trend._month_ends(table, now)
    if len(month_ends) < 2:
        raise ValueError("history too short: fewer than two month-ends")
    ends = list(month_ends.index)
    vol_managed.check_sessions(table, ends[-1])
    check_no_closed_days(table, ends[-1])
    ours = hold(table, ends, entry["mix"], banded=entry["banded"])
    spy = hold(table, ends, {BENCHMARK: 1.0}, banded=False)
    shown = hold(table, ends, entry["shown"], banded=entry["banded"])
    return {
        "ends": ends,
        "strategy": ours["values"],
        "benchmark": spy["values"],
        "basket": shown["values"],  # shown only
        "cash_fund": [float(table.at[end, CASH_FUND]) for end in ends],
        "trades": ours["trades"],
        "held": {end: list(entry["mix"]) for end in ends},
        "basket_is_cash": entry["shown"] == SHORT_TREASURIES,
    }


def excess_per_risk(values: list[float], cash: list[float]) -> float | None:
    """The mean monthly return above ``cash``'s over its own spread; None with no spread."""

    gaps = [values[i] / values[i - 1] - cash[i] / cash[i - 1] for i in range(1, len(values))]
    if len(gaps) < 2:
        return None
    mean = sum(gaps) / len(gaps)
    spread = math.sqrt(sum((gap - mean) ** 2 for gap in gaps) / (len(gaps) - 1))
    return mean / spread if spread > 1e-12 else None


def _period(run: dict[str, Any], first: int, last: int) -> dict[str, Any]:
    """Candidate 2's figures and three parts, and the fourth."""

    period = fund_trend._period(run, first, last)
    period.pop("funds_held_mean")
    period["shown_no_mark"] = period.pop("basket")
    cash = run["cash_fund"][first : last + 1]
    ratios = {name: excess_per_risk(run[name][first : last + 1], cash) for name in ("strategy", "benchmark", "basket")}
    ours, theirs = ratios["strategy"], ratios["benchmark"]
    mark = period["mark"]
    mark["excess_per_risk_above_benchmark"] = bool(ours is not None and theirs is not None and ours > theirs)
    mark["passed"] = all(value for name, value in mark.items() if name != "passed")
    for name, key in (("strategy", "strategy"), ("benchmark", "benchmark"), ("basket", "shown_no_mark")):
        period[key]["excess_per_risk"] = None if ratios[name] is None else round(ratios[name], 4)
    start, end = run["ends"][first], run["ends"][last]
    if run["basket_is_cash"]:  # its own first cost and day only: not a figure of the fund
        period["shown_no_mark"]["excess_per_risk"] = None
    period["earned_more_than_cash_fund"] = bool(ours is not None and ours > 0)  # shown, no mark
    period["costs_usd"] = round(sum(trade[4] for trade in run["trades"] if start < trade[0] <= end), 2)
    period["trade_days"] = len({trade[0] for trade in run["trades"] if start < trade[0] <= end})
    return period


def study(daily: dict[str, pd.DataFrame], *, now: datetime, include_held_back: bool = False) -> dict[str, Any]:
    """Both candidates. The held-back figures are returned only with ``include_held_back``."""

    out: dict[str, Any] = {
        "computed_at": now.isoformat(), "research_only": True, "benchmark": BENCHMARK, "cash_fund": CASH_FUND,
        "rule": {
            "mixes": {name: entry["mix"] for name, entry in CANDIDATES.items()}, "band": [BAND_LOW, BAND_HIGH],
            "start_value": START_VALUE, "fee_usd": FEE_USD, "cost_bps": COST_BPS,
            "held_back_from": f"{HELD_BACK_FROM[0]}-{HELD_BACK_FROM[1]:02d}",
        },
        "candidates": {},
    }
    for name in CANDIDATES:
        funds = funds_of(name)
        table = fund_trend.closes_table(daily, funds)
        filled = {fund: count for fund, count in table.attrs["filled"].items() if count}
        if filled:
            raise ValueError(f"closes filled in, so a fund has no bar on a session: {filled}")
        fund_trend.check_current(daily, table, now, funds)
        closes = {fund: check_closes(fund, daily[fund]) for fund in funds}
        run = simulate(table, now, name)
        last = len(run["ends"]) - 1
        before = [place for place, end in enumerate(run["ends"]) if (end.year, end.month) < HELD_BACK_FROM]
        split = before[-1] if before else 0
        if split < 36 or last <= split:
            raise ValueError("history too short for a test period and a held-back one")
        entry: dict[str, Any] = {
            "funds": list(funds), "first_session": str(table.index[0].date()),
            "sessions": len(table), "closes": closes, "test": _period(run, 0, split),
        }
        held_back = _period(run, split, last)
        if include_held_back:
            entry["held_back"] = held_back
            entry["passed"] = bool(entry["test"]["mark"]["passed"] and held_back["mark"]["passed"])
        else:
            entry["held_back"] = {"hidden": True, "from": held_back["from"], "to": held_back["to"]}
        out["candidates"][name] = entry
    return out


__all__ = ["CANDIDATES", "FUNDS", "check_closes", "excess_per_risk", "funds_of", "hold", "out_of_band", "set_to_weights", "simulate", "study"]
