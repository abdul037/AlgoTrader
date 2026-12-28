"""Dollar/yen on Japan's payment days, short from 09:55 to 10:20 Tokyo (roadmap stage 3, candidate 15) -- RESEARCH ONLY.

Fixed in OPS_LOG on 2026-12-28 before any past dollar/yen price was fetched. One rule, one try:

* payment days: the 5th, 10th, 15th, 20th and 25th and the month's last bank day. One on a weekend, a Japanese
  public holiday or 31 December to 3 January moves back to the bank day before; two on one day count once;
  25 December is left out, not moved;
* orders at 00:55 and 01:20 UTC, filled at the opening price of the next minute: sell the dollar at 00:56, buy it
  back at 01:21. Always in, no price stop;
* cost: ``COST_BPS`` of the position there and back;
* a day needs both fill minutes and at least ``LEAST_MINUTES`` of the 27 from 00:55 to 01:21. A bar that cannot be
  right, a minute given twice and a fill price over ``JUMP`` away from both sides count as missing. Over
  ``MOST_SKIPPED`` of a period's payment days without prices: no test, and no trade is worked out;
* the files' clock is read from their times alone (``clock_of``): the week starts Sunday 17:00 and ends Friday
  17:00 New York. For each year and season ``CLOCK_SHARE`` of the weeks must give the same whole number of hours,
  otherwise its days count as without prices;
* mark, after the cost. Both periods: the average trade at least ``MIN_ERRORS`` errors above zero, better than at
  least ``BEATS`` of ``DRAWS`` random draws of the same trade on Tokyo's other bank days (as many in each year as there
  were payment days), worst fall at most ``WORST_FALL`` of the position. Test years: 2010 to 2018 alone above zero.
  Held-back years: the last two alone above zero.

Left open by the written rule, and how it is read here:

1. The gain is in yen and comes back into dollars at the closing price: entry / exit - 1.
2. The position is the same in dollars at every trade, so falls are added up, not compounded.
3. The error is the plain standard error of the mean trade: no two trades overlap.
4. "Both sides" of a fill price: the last close before it in the window, and its own minute's close. For 00:56 with
   no 00:55 bar only its own.
5. A period is counted by the day in Tokyo, which at both times is also the day in UTC.
6. The random days come from the usable ones; the draws use a fixed seed.
7. The prices are bids. The buy back pays the ask, which is what the spread in the cost stands for.

It decides nothing, touches no database and is read by no gate, verdict or trading rule.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

SYMBOL = "USDJPY"
MONTH_DAYS = (5, 10, 15, 20, 25)
COST_BPS = 0.75
SHOWN_COSTS_BPS = (0.375, 0.5, 1.125, 1.5)  # half, as read on 2026-12-28, 1.5 times, twice
MINUTES = 27  # 00:55 to 01:21 UTC, by the minute each bar starts
FIRST_MINUTE = 55  # after midnight UTC
FILL_IN, FILL_OUT = 1, 26
LEAST_MINUTES, MOST_SKIPPED, JUMP = 25, 0.05, 0.005
MIN_ERRORS, WORST_FALL = 2.0, 0.02
BEATS, DRAWS, SEED = 0.95, 10_000, 15
CLOCK_SHARE, WEEKEND_GAP_HOURS, CLOCK_LEEWAY = 0.75, 40, 30
AGAINST = 0.01  # a minute this far over the entry is counted (shown, no mark)
TEST, HELD_BACK = "test", "held_back"
PERIODS = {TEST: (date(2010, 1, 1), date(2021, 1, 1)), HELD_BACK: (date(2021, 1, 1), date(2026, 12, 1))}
ALONE = {TEST: (date(2010, 1, 1), date(2019, 1, 1)), HELD_BACK: (date(2024, 12, 1), date(2026, 12, 1))}
NEW_YORK, LONDON = ZoneInfo("America/New_York"), ZoneInfo("Europe/London")

# Weekdays only, from the Japanese Cabinet Office's list (syukujitsu.csv, SHA-256 cec37a74...fe964a).
_HOLIDAYS = {
    2009: "0101 0112 0211 0320 0429 0504 0505 0506 0720 0921 0922 0923 1012 1103 1123 1223",
    2010: "0101 0111 0211 0322 0429 0503 0504 0505 0719 0920 0923 1011 1103 1123 1223",
    2011: "0110 0211 0321 0429 0503 0504 0505 0718 0919 0923 1010 1103 1123 1223",
    2012: "0102 0109 0320 0430 0503 0504 0716 0917 1008 1123 1224",
    2013: "0101 0114 0211 0320 0429 0503 0506 0715 0916 0923 1014 1104 1223",
    2014: "0101 0113 0211 0321 0429 0505 0506 0721 0915 0923 1013 1103 1124 1223",
    2015: "0101 0112 0211 0429 0504 0505 0506 0720 0921 0922 0923 1012 1103 1123 1223",
    2016: "0101 0111 0211 0321 0429 0503 0504 0505 0718 0811 0919 0922 1010 1103 1123 1223",
    2017: "0102 0109 0320 0503 0504 0505 0717 0811 0918 1009 1103 1123",
    2018: "0101 0108 0212 0321 0430 0503 0504 0716 0917 0924 1008 1123 1224",
    2019: "0101 0114 0211 0321 0429 0430 0501 0502 0503 0506 0715 0812 0916 0923 1014 1022 1104",
    2020: "0101 0113 0211 0224 0320 0429 0504 0505 0506 0723 0724 0810 0921 0922 1103 1123",
    2021: "0101 0111 0211 0223 0429 0503 0504 0505 0722 0723 0809 0920 0923 1103 1123",
    2022: "0110 0211 0223 0321 0429 0503 0504 0505 0718 0811 0919 0923 1010 1103 1123",
    2023: "0102 0109 0223 0321 0503 0504 0505 0717 0811 0918 1009 1103 1123",
    2024: "0101 0108 0212 0223 0320 0429 0503 0506 0715 0812 0916 0923 1014 1104",
    2025: "0101 0113 0211 0224 0320 0429 0505 0506 0721 0811 0915 0923 1013 1103 1124",
    2026: "0101 0112 0211 0223 0320 0429 0504 0505 0506 0720 0811 0921 0922 0923 1012 1103 1123",
    2027: "0101 0111 0211 0223 0322 0429 0503 0504 0505 0719 0811 0920 0923 1011 1103 1123",
}
HOLIDAYS = frozenset(date(year, int(day[:2]), int(day[2:])) for year, days in _HOLIDAYS.items() for day in days.split())
_BANKS_SHUT = {(12, 31), (1, 1), (1, 2), (1, 3)}


@dataclass
class Day:
    """One bank day in Tokyo: its bars' use and, if it can be traded, its prices."""

    day: date
    label: str  # which payment day it is; "" on the other days
    state: str = ""  # usable, no_clock, gaps
    entry: float = math.nan
    exit: float = math.nan
    at_the_fix: float = math.nan  # 00:55's opening price (shown, no mark)
    highest: float = math.nan  # while the position is open


def is_bank_day(day: date) -> bool:
    if day.year not in _HOLIDAYS:
        raise ValueError(f"no list of Japanese holidays for {day.year}")
    return day.weekday() < 5 and day not in HOLIDAYS and (day.month, day.day) not in _BANKS_SHUT


def _bank_day_at_or_before(day: date) -> date:
    while not is_bank_day(day):
        day -= timedelta(days=1)
    return day


def payment_days(first: date, end: date) -> dict[date, str]:
    """The payment days from ``first`` to the day before ``end``, each with the dates it stands for."""

    labels: dict[date, list[str]] = {}
    year, month = first.year, first.month
    while date(year, month, 1) <= end + timedelta(days=10):  # one just after ``end`` can move back into it
        following = date(year + month // 12, month % 12 + 1, 1)
        for number in MONTH_DAYS:
            labels.setdefault(_bank_day_at_or_before(date(year, month, number)), []).append(str(number))
        labels.setdefault(_bank_day_at_or_before(following - timedelta(days=1)), []).append("month end")
        year, month = following.year, following.month
    return {day: "+".join(names) for day, names in sorted(labels.items()) if first <= day < end and (day.month, day.day) != (12, 25)}


def bank_days(first: date, end: date) -> list[Day]:
    """Every bank day of a period but 25 December, the payment days with their label."""

    paid = payment_days(first, end)
    listed = [first + timedelta(days=step) for step in range((end - first).days)]
    return [Day(day, paid.get(day, "")) for day in listed if is_bank_day(day) and (day.month, day.day) != (12, 25)]


def season_of(sunday: date) -> str:
    evening = datetime(sunday.year, sunday.month, sunday.day, 17, tzinfo=NEW_YORK)
    new_york, london = bool(evening.dst()), bool(evening.astimezone(LONDON).dst())
    return {(True, True): "summer", (False, False): "winter", (True, False): "New York alone"}.get((new_york, london), "London alone")


def _sunday_of(day: date) -> date:
    """The Sunday whose evening in New York starts the week that 00:55 UTC of ``day`` is in."""

    evening = day - timedelta(days=1)
    return evening - timedelta(days=(evening.weekday() + 1) % 7)


def _hours_of_week(first: pd.Timestamp, last: pd.Timestamp) -> tuple[date | None, int | None]:
    """The Sunday a week starts on, and the hours to add to the files' times to get UTC, if with them it starts on
    Sunday 17:00 and ends on Friday 17:00 New York, both within ``CLOCK_LEEWAY`` minutes. Its own start and end: a
    clock changes at a weekend, so the end of the week before can be on another."""

    sunday = None
    for hours in range(-3, 13):
        start = (first + pd.Timedelta(hours, "h")).tz_localize("UTC").tz_convert(NEW_YORK)
        if start.dayofweek != 6:
            continue
        sunday = start.date()
        end = (last + pd.Timedelta(hours, "h")).tz_localize("UTC").tz_convert(NEW_YORK)
        starts = 0 <= start.hour * 60 + start.minute - 17 * 60 < CLOCK_LEEWAY
        if starts and end.dayofweek == 4 and 0 < 17 * 60 - (end.hour * 60 + end.minute) <= CLOCK_LEEWAY:
            return sunday, hours
    return sunday, None


def clock_of(stamps: pd.Series) -> dict[tuple[int, str], dict[str, Any]]:
    """For each year and season: how many weeks were seen, what each number of hours got, and the hours to add to
    the files' times (None without enough agreement). From the times alone."""

    times = pd.Series(np.sort(stamps.unique()))
    gap = times.diff() >= pd.Timedelta(WEEKEND_GAP_HOURS, "h")
    found: dict[tuple[int, str], dict[str, Any]] = {}
    starts = [0, *np.flatnonzero(gap.to_numpy()).tolist()] if len(times) else []
    for start, following in zip(starts, [*starts[1:], len(times)], strict=True):
        sunday, hours = _hours_of_week(times[start], times[following - 1])
        if sunday is None:
            continue
        group = found.setdefault((sunday.year, season_of(sunday)), {"weeks": 0, "votes": {}, "hours": None})
        group["weeks"] += 1
        if hours is not None:
            group["votes"][hours] = group["votes"].get(hours, 0) + 1
    for group in found.values():
        if group["votes"]:
            hours, votes = max(group["votes"].items(), key=lambda item: item[1])
            group["hours"] = hours if votes >= CLOCK_SHARE * group["weeks"] else None
    return found


def tidy(bars: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, int]]:
    """The bars that can be right, one a minute, and how many were not."""

    prices = bars[["open", "high", "low", "close"]].astype("float64")
    fine = np.isfinite(prices).all(axis=1) & (prices > 0).all(axis=1)
    for name in ("open", "close"):
        fine &= (prices[name] <= prices["high"]) & (prices[name] >= prices["low"])
    kept = bars.loc[fine].drop_duplicates(["stamp", "open", "high", "low", "close"])
    twice = kept["stamp"].duplicated(keep=False)
    return kept.loc[~twice], {"impossible": int((~fine).sum()), "given_twice": int(twice.sum())}


def _jumps(opens: np.ndarray, closes: np.ndarray, at: int) -> bool:
    """Whether the fill price at ``at`` is over ``JUMP`` from the last close before it and from its own close, the
    same way."""

    before = closes[:at][np.isfinite(closes[:at])]
    away = [opens[at] / side - 1.0 for side in (*before[-1:], closes[at])]
    return min(away) > JUMP or max(away) < -JUMP


def prepare(bars: pd.DataFrame, period: str) -> tuple[list[Day], dict[str, Any]]:
    """The bank days of a period with their state and prices, from the bars before its end."""

    listed = bank_days(*PERIODS[period])
    clock = clock_of(bars["stamp"])
    good, counts = tidy(bars)
    table = good.set_index("stamp")[["open", "high", "close"]]
    hours = [clock.get((sunday.year, season_of(sunday)), {}).get("hours") for sunday in (_sunday_of(day.day) for day in listed)]
    starts = [
        pd.Timestamp(day.day) + pd.Timedelta(FIRST_MINUTE, "min") - pd.Timedelta(shift or 0, "h")
        for day, shift in zip(listed, hours, strict=True)
    ]
    wanted = np.array(starts, dtype="datetime64[ns]")[:, None] + np.arange(MINUTES) * np.timedelta64(60, "s")
    prices = table.reindex(pd.DatetimeIndex(wanted.ravel())).to_numpy("float64").reshape(len(listed), MINUTES, 3)
    for day, shift, window in zip(listed, hours, prices, strict=True):
        opens, highs, closes = window.T
        there = np.isfinite(opens)
        if shift is None:
            day.state = "no_clock"
        elif not (there[FILL_IN] and there[FILL_OUT]) or int(there.sum()) < LEAST_MINUTES or any(_jumps(opens, closes, at) for at in (FILL_IN, FILL_OUT)):
            day.state = "gaps"
        else:
            day.state = "usable"
            day.entry, day.exit, day.at_the_fix = float(opens[FILL_IN]), float(opens[FILL_OUT]), float(opens[0])
            day.highest = float(np.nanmax(highs[FILL_IN:FILL_OUT]))
    return listed, {"bars_left_out": counts, "clock": {f"{year} {season}": group for (year, season), group in sorted(clock.items())}}


def coverage(listed: list[Day]) -> dict[str, Any]:
    """Counts and dates only: what became of the payment days, and whether there can be a test."""

    paid = [day for day in listed if day.label]
    skipped = [day for day in paid if day.state != "usable"]
    share = len(skipped) / len(paid) if paid else 1.0
    return {
        "payment_days": len(paid), "usable": len(paid) - len(skipped),
        "no_clock": sum(day.state == "no_clock" for day in paid), "gaps": sum(day.state == "gaps" for day in paid),
        "skipped_pct": round(share * 100.0, 2), "enough_days": share <= MOST_SKIPPED,
        "skipped_days": [day.day.isoformat() for day in skipped],
        "other_days": len(listed) - len(paid), "other_days_usable": sum(not day.label and day.state == "usable" for day in listed),
    }


def gain(day: Day, cost_bps: float = COST_BPS, *, at_the_fix: bool = False) -> float:
    """The trade's result as a share of the position, after costs."""

    return (day.at_the_fix if at_the_fix else day.entry) / day.exit - 1.0 - cost_bps / 10_000.0


def worst_fall(gains: list[float]) -> float:
    total, top, worst = 0.0, 0.0, 0.0
    for change in gains:
        total += change
        top = max(top, total)
        worst = max(worst, top - total)
    return worst


def exact(gains: list[float]) -> dict[str, float | None]:
    """The figures the mark is read on, not rounded."""

    count = len(gains)
    mean = sum(gains) / count if count else 0.0
    spread = math.sqrt(sum((change - mean) ** 2 for change in gains) / (count - 1)) if count > 1 else 0.0
    return {"mean": mean, "error": spread / math.sqrt(count) if spread else None, "worst_fall": worst_fall(gains)}


def shown(gains: list[float]) -> dict[str, Any]:
    figures = exact(gains)
    error = figures["error"]
    return {
        "trades": len(gains), "mean_bps": round(figures["mean"] * 1e4, 3), "error_bps": None if error is None else round(error * 1e4, 3),
        "errors_above_zero": None if error is None else round(figures["mean"] / error, 2),
        "share_gaining_pct": round(100.0 * sum(change > 0 for change in gains) / len(gains), 1) if gains else None,
        "total_pct_of_position": round(sum(gains) * 100.0, 3), "worst_fall_pct_of_position": round(figures["worst_fall"] * 100.0, 3),
    }


def share_beaten(listed: list[Day]) -> float:
    """How many of the random draws of other days, as many in each year as payment days traded, did worse."""

    generator = np.random.default_rng(SEED)
    totals, count, actual = np.zeros(DRAWS), 0, 0.0
    for year in sorted({day.day.year for day in listed}):
        usable = [day for day in listed if day.day.year == year and day.state == "usable"]
        paid = [gain(day) for day in usable if day.label]
        others = np.array([gain(day) for day in usable if not day.label])
        if len(others) < len(paid):
            raise ValueError(f"{year}: fewer other days than payment days")
        order = generator.random((DRAWS, len(others))).argsort(axis=1)[:, : len(paid)]
        totals += others[order].sum(axis=1)
        count, actual = count + len(paid), actual + sum(paid)
    return float(np.mean(totals / count < actual / count))


def mark(gains: list[float], alone: list[float], beaten: float, enough_days: bool, period: str) -> dict[str, Any]:
    """The pass mark fixed in OPS_LOG before any price. ``alone``: the trades of 2010 to 2018, or of the last two years."""

    figures = exact(gains)
    parts = {
        "two_errors_above_zero": bool(figures["error"] and figures["mean"] >= MIN_ERRORS * figures["error"]),
        ("2010_to_2018" if period == TEST else "last_two_years") + "_above_zero": bool(alone) and sum(alone) > 0,
        "better_than_other_days": beaten >= BEATS,
        "worst_fall_in_limit": figures["worst_fall"] <= WORST_FALL,
    }
    return {"enough_days": enough_days, **parts, "passed": bool(enough_days and all(parts.values()))}


def study(bars: pd.DataFrame, period: str) -> dict[str, Any]:
    """One period: its days, the one try with its mark, and what is shown beside it. With too many payment days without
    prices there is no test: then the counts alone."""

    if period == TEST and (bars["stamp"] >= pd.Timestamp(PERIODS[TEST][1])).any():
        raise ValueError("the test years were given bars of the held-back ones")
    listed, source = prepare(bars, period)
    covered = coverage(listed)
    head = {
        "research_only": True, "period": period, "days": covered, **source,
        "rule": {
            "sell": "00:56 UTC", "buy_back": "01:21 UTC", "cost_bps": COST_BPS, "min_errors": MIN_ERRORS, "worst_fall": WORST_FALL,
            "beats": BEATS, "draws": DRAWS, "seed": SEED, "from": str(PERIODS[period][0]), "end": str(PERIODS[period][1]),
        },
    }
    if not covered["enough_days"]:
        return {**head, "no_test": True, "passed": False}
    trades = [day for day in listed if day.label and day.state == "usable"]
    gains = [gain(day) for day in trades]
    first, end = ALONE[period]
    alone = [gain(day) for day in trades if first <= day.day < end]
    beaten = share_beaten(listed)
    judged = mark(gains, alone, beaten, covered["enough_days"], period)
    worst = min(trades, key=gain)
    return {
        **head, "no_test": False, "passed": judged["passed"], "mark": judged, "result": shown(gains),
        "alone": {"from": str(first), "end": str(end), **shown(alone)}, "share_of_draws_beaten": round(beaten, 4),
        "no_mark": {
            "other_costs": {str(cost): shown([gain(day, cost) for day in trades]) for cost in SHOWN_COSTS_BPS},
            "filled_at_00_55": shown([gain(day, at_the_fix=True) for day in trades if math.isfinite(day.at_the_fix)]),
            "years": {str(year): shown([gain(day) for day in trades if day.day.year == year]) for year in sorted({day.day.year for day in trades})},
            "kinds": {label: shown([gain(day) for day in trades if day.label == label]) for label in sorted({day.label for day in trades})},
            "other_days": shown([gain(day) for day in listed if not day.label and day.state == "usable"]),
            "worst_trade": {"day": worst.day.isoformat(), "after_costs_bps": round(gain(worst) * 1e4, 3)},
            "over_1_pct_against": [day.day.isoformat() for day in trades if day.highest / day.entry - 1.0 > AGAINST],
        },
        "every_trade": [{"day": day.day.isoformat(), "kind": day.label, "before_costs_bps": round(gain(day, 0.0) * 1e4, 3)} for day in trades],
    }


__all__ = ["bank_days", "clock_of", "coverage", "gain", "is_bank_day", "mark", "payment_days", "prepare", "share_beaten", "study", "tidy"]
