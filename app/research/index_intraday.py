"""The S&P 500 and the Nasdaq-100 within the day, both ways, with leverage (roadmap stage 3, candidate 14)
-- RESEARCH ONLY.

Fixed in OPS_LOG on 2026-12-27 before any minute price was fetched; the free index prices it named first had too
many gaps for a test (that code: commit ad62405), so it now reads SPY and QQQ, one-minute, every exchange, as
traded, 2016-01 to 2026-11 ("Candidate 14, other prices", the same day). Source: Zarattini, Aziz and Barbon (2024),
"Beat the Market", sections 2 and 3 (its last version: current band and average price as the stop, and the
size by volatility). Implemented exactly:

* the lines at a half hour: the average over the last ``LOOKBACK`` sessions of how far the price stood from
  that day's open at that time, up or down. Upper: the higher of today's open and yesterday's close raised by
  it; lower: the lower of the two lowered by it;
* only at each full and half hour from 10:00 to 15:30: above the upper line buy, below the lower line sell
  short; a long is closed when the price is below the higher of the upper line and the day's average price, a
  short the other way round; it may turn round at once; everything is closed at 16:00;
* the day's average price is the volume-weighted one: each minute's (high + low + close) / 3 times its volume,
  summed since 09:30, over the volume (``average_price``);
* four tries, all judged: SPY and QQQ, each at size A (1x) and B (``TARGET`` over the daily volatility of the last
  ``LOOKBACK`` sessions, at most ``MOST``), of the account at the day's start, over the day's open;
* costs: ``COST_BPS`` of the whole position there and back, once a position; nothing overnight;
* early-close days are left out; a day with more than ``MOST_MISSING`` of its minutes missing (the minutes of the
  market-wide ``HALTS`` do not count as missing), or a missing trading time, is skipped and counted; over ``MOST_SKIPPED`` of a period's days skipped: no test;
* mark, after costs. Test years: the average day at least ``MIN_ERRORS`` errors above zero and a worst fall of at
  most ``WORST_FALL``. Held-back years: above zero, at least ``RISK_KEPT`` of the test years' return per unit of
  risk, and the same limit on the worst fall. ``MIN_ERRORS`` was 3; it was set to 2 in OPS_LOG on 2026-12-27, before
  any price was read ("The mark is changed").

Left open by the written rule, and how it is read here until the team says otherwise:

1. Which price is "the price" at 10:00: the close of the bar that starts at 09:59, the last one known.
2. "The next minute's price": the open of the bar that starts at 10:01, a minute after the decision. The open
   of the 10:00 bar would be a fill with no delay at all.
3. A price above the upper line but under the day's average: the rule says buy and, at the same time, close.
   Not bought here (``_wanted``). The other way round for shorts.
4. 16:00 is the close of the 15:59 bar. A price exactly on a line neither opens nor closes.
5. The 14 sessions of the lines are the last 14 that are neither early closes nor skipped. The 14 daily returns
   are close to close over every session with a close (13:00 on an early-close day).
6. Yesterday's close is the exchange session before's, early closes too. A day whose session before has none
   (no price in its last ``MOST_MISSING`` minutes) is skipped and counted.
7. The trading times that must be there: 09:30, the two bars of each decision (price and fill) and 15:59.
8. A bar that cannot be right (open or close outside its low and high, zero, no volume) and a minute given twice
   with different figures count as missing. A price far from the minutes beside it is counted and named
   with its time, not removed (``far_prices``: open, high, low and close, the first and the last minute too). Known limit: two bad minutes
   in a row are not seen.
9. Whether a day is skipped is known only at its end: live, some of them would have been traded.
10. "2 errors": the mean day over its plain standard error. Days without a trade count, as zero.
11. The 5% of skipped days is read per fund: one can have a test without the other.
12. SPY and QQQ held are shown from the same prices, so without their dividends.
13. The paper names its average price without a formula (its footnote points to an earlier paper). The one above
    is the team's; the average price each bar comes with is not used.
14. Prices are as traded, so on the four mornings a year a fund goes without its dividend, that fall counts as an
    overnight gap in the lines and as a loss in the daily volatility. Not corrected.
15. The market-wide halts of March 2020 (9, 12, 16 and 18) took 15 minutes each. Those days count: the minutes
    wholly inside a halt are not missing, on those dates only. Settled in OPS_LOG on 2026-12-27 before any price was
    read: a decision inside a halt (13:00 on 18 March alone) reads the close of the last bar before it, for the
    lines' averages too, and fills, in and out, at the open of the first bar after it, as a live order would. On
    those dates a missing 09:30 bar (16 March had one second of trading) makes the first bar's open the day's.
16. The 09:30 open and the 15:59 close are the first and last trades of those minutes, not the exchange's opening
    and closing auctions.
17. A morning more than ``OVERNIGHT`` away from the close before is a split or a fault: named, and no test until
    someone has looked.

It decides nothing, touches no database and is read by no gate, verdict or trading rule.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import numpy as np
import pandas as pd

from app.research.vol_managed import CLOSED_AT_SHORT_NOTICE
from app.utils import market_calendar

MARKETS = {"spy": "SPY", "qqq": "QQQ"}
SIZES = ("1x", "by_volatility")
TRIES = tuple(f"{market}_{size}" for market in MARKETS for size in SIZES)
LOOKBACK = 14
TARGET, MOST = 0.02, 4.0
COST_BPS = 2.5
SHOWN_COSTS_BPS = (0.4, 1.5, 4.0, 7.0)
MIN_ERRORS, WORST_FALL, RISK_KEPT = 2.0, 0.25, 0.5
MOST_MISSING, MOST_SKIPPED = 10, 0.05
MINUTES = 390  # 09:30 to 15:59, by the minute each bar starts
DECISIONS = tuple(range(30, 361, 30))  # minutes after 09:30: 10:00 to 15:30
DELAY = 1
TEST, HELD_BACK = "test", "held_back"
HELD_BACK_FROM, HELD_BACK_END = date(2023, 12, 1), date(2026, 12, 1)
FIGURES = ("open", "high", "low", "close", "volume")
YEAR = 252
JUMP = 0.01  # a price this far from the closes of both minutes beside it, the same way, is counted and named
OVERNIGHT = 0.25
# The first and last minute wholly inside each market-wide halt (09:34:13 to 09:49:13, 09:35:44 to 09:50:44, 09:30:01 to
# 09:45:01, 12:56:17 to 13:11:17: Report of the Market-Wide Circuit Breaker Working Group, nyse.com).
HALTS = {
    date(2020, 3, 9): ("09:35", "09:48"), date(2020, 3, 12): ("09:36", "09:49"),
    date(2020, 3, 16): ("09:31", "09:44"), date(2020, 3, 18): ("12:57", "13:10"),
}


@dataclass
class Session:
    """One exchange session: its minutes (NaN where there is none) and what became of it."""

    day: date
    opens: np.ndarray
    closes: np.ndarray
    highs: np.ndarray
    lows: np.ndarray
    volumes: np.ndarray
    paid: np.ndarray  # each minute's (high + low + close) / 3 times its volume
    length: int
    kind: str = ""  # traded, warm_up, early_close, gaps, no_close_before
    open: float | None = None
    seen: list[int] = field(default_factory=list)  # the bar each decision reads, by its minute
    fills: list[int] = field(default_factory=list)  # and the bar it fills on
    close: float | None = None
    before: float | None = None
    moves: np.ndarray | None = None  # the average move at each decision, over the sessions before
    volatility: float | None = None
    decisions: list[int] = field(default_factory=list)  # the side held after each decision
    trades: list[dict[str, Any]] = field(default_factory=list)


def clock(minute: int) -> str:
    return f"{(570 + minute) // 60:02d}:{(570 + minute) % 60:02d}"


def in_halt(day: date) -> np.ndarray:
    """Which of the day's minutes were wholly inside a market-wide halt."""

    first, last = HALTS.get(day, ("", ""))
    return np.array([first <= clock(at) <= last for at in range(MINUTES)])


def lacking(session: Session) -> np.ndarray:
    """Which of the day's minutes have no bar and should have one."""

    return ~np.isfinite(session.closes) & ~in_halt(session.day)


def set_times(session: Session) -> None:
    """The day's open and the bars its decisions read and fill on: the minute before and the one after, but around
    a halt and on its date as reading 15 says."""

    there, halted = np.flatnonzero(np.isfinite(session.closes)), np.flatnonzero(in_halt(session.day))
    first = there[0] if len(halted) and len(there) else 0
    session.open = float(session.opens[first]) if np.isfinite(session.opens[first]) else None
    session.seen, session.fills = [at - 1 for at in DECISIONS], [at + DELAY for at in DECISIONS]
    for place, at in enumerate(DECISIONS):
        if at in halted:
            before, after = there[there < halted[0]], there[there > halted[-1]]
            if len(before) and len(after):
                session.seen[place], session.fills[place] = int(before[-1]), int(after[0])


def lacking_times(session: Session) -> list[int]:
    """The trading times with no bar: the open, each decision's two, and the last minute."""

    needed = {MINUTES - 1, *session.seen, *session.fills}
    return [*([] if session.open is not None else [0]), *(at for at in sorted(needed) if not np.isfinite(session.closes[at]))]


def tidy(bars: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, int]]:
    """The bars that can be right, one a minute, and how many were not (reading 8)."""

    prices = bars[list(FIGURES)].astype("float64")
    fine = np.isfinite(prices).all(axis=1) & (prices > 0).all(axis=1)
    for name in ("open", "close"):
        fine &= (prices[name] <= prices["high"]) & (prices[name] >= prices["low"])
    kept = bars.loc[fine].drop_duplicates(["stamp", *FIGURES])
    twice = kept["stamp"].duplicated(keep=False)
    return kept.loc[~twice], {"impossible": int((~fine).sum()), "given_twice": int(twice.sum())}


def sessions_of(bars: pd.DataFrame, until: date) -> tuple[list[Session], dict[str, int]]:
    """Every exchange session from the first bar's day to the day before ``until``, with or without bars,
    from the bars before ``until`` alone. ``stamp`` is New York's own time."""

    good, counts = tidy(bars)
    minute = (good["stamp"].dt.hour * 60 + good["stamp"].dt.minute - 570).to_numpy()
    days = good["stamp"].dt.date.to_numpy()
    if len(days) == 0:
        raise ValueError("no bars")
    first = min(days)
    inside = (minute >= 0) & (minute < MINUTES) & (days < until)
    minute, days, good = minute[inside], days[inside], good.loc[inside]
    listed = [first + timedelta(days=step) for step in range((until - first).days)]
    listed = [day for day in listed if market_calendar.is_session_day(day) and day not in CLOSED_AT_SHORT_NOTICE]
    place = {day: at for at, day in enumerate(listed)}
    row = np.array([place.get(day, -1) for day in days], dtype=int)
    counts["on_a_day_off"] = int((row < 0).sum())
    columns = {
        "opens": good["open"], "closes": good["close"], "highs": good["high"], "lows": good["low"], "volumes": good["volume"],
        "paid": (good["high"] + good["low"] + good["close"]) / 3.0 * good["volume"],
    }
    table = {name: np.full((len(listed), MINUTES), np.nan) for name in columns}
    for name, values in columns.items():
        table[name][row[row >= 0], minute[row >= 0]] = values.to_numpy("float64")[row >= 0]
    out = []
    for at, day in enumerate(listed):
        length = MINUTES - int(market_calendar.early_close_shift(day).total_seconds() // 60)
        out.append(Session(day, **{name: values[at] for name, values in table.items()}, length=length))
    return out, counts


def average_price(session: Session, minutes: int) -> float:
    """The volume-weighted average price of the session's first ``minutes`` minutes."""

    return float(np.nansum(session.paid[:minutes]) / np.nansum(session.volumes[:minutes]))


def _wanted(side: int, price: float, upper: float, lower: float, average: float) -> int:
    """The side to hold after a decision: 1 long, -1 short, 0 none."""

    long_stop, short_stop = max(upper, average), min(lower, average)
    if (side == 1 and price < long_stop) or (side == -1 and price > short_stop):
        side = 0
    if side == 0 and price > upper and price >= long_stop:
        return 1
    if side == 0 and price < lower and price <= short_stop:
        return -1
    return side


def trade_day(session: Session) -> None:
    """The decisions and trades of one day, from its own minutes up to each one, and what came before it."""

    opens, closes = session.opens, session.closes
    top, bottom = max(session.open, session.before), min(session.open, session.before)
    side, entry = 0, None

    def close_at(minute: int, price: float) -> None:
        session.trades.append(
            {"day": session.day.isoformat(), "side": side, "in": clock(entry[0]), "out": clock(minute), "entry": entry[1], "exit": float(price)}
        )

    for seen, fill, move in zip(session.seen, session.fills, session.moves, strict=True):
        wanted = _wanted(side, closes[seen], top * (1.0 + move), bottom * (1.0 - move), average_price(session, seen + 1))
        if wanted != side:
            if side:
                close_at(fill, opens[fill])
            entry = (fill, float(opens[fill])) if wanted else None
        side = wanted
        session.decisions.append(side)
    if side:
        close_at(MINUTES, closes[MINUTES - 1])


def prepare(bars: pd.DataFrame, until: date, *, trade: bool = True) -> tuple[list[Session], dict[str, int]]:
    """The sessions before ``until``, each with what became of it, and the trades of those traded (without
    ``trade`` none is worked out: for the counts)."""

    listed, counts = sessions_of(bars, until)
    moves: list[np.ndarray] = []  # of the sessions with whole minutes, oldest first
    closes: list[float] = []  # of every session with a close
    previous: Session | None = None
    for session in listed:
        tail = session.closes[session.length - MOST_MISSING : session.length]
        found = tail[np.isfinite(tail)]
        session.close = float(found[-1]) if len(found) else None
        session.before = previous.close if previous is not None else None
        set_times(session)
        whole = session.length == MINUTES and int(lacking(session).sum()) <= MOST_MISSING and not lacking_times(session)
        if session.length != MINUTES:
            session.kind = "early_close"
        elif not whole:
            session.kind = "gaps"
        elif previous is None or len(moves) < LOOKBACK or len(closes) < LOOKBACK + 1:
            session.kind = "warm_up"
        elif session.before is None:
            session.kind = "no_close_before"
        else:
            session.kind = "traded"
            session.moves = np.mean(moves[-LOOKBACK:], axis=0)
            last = np.array(closes[-(LOOKBACK + 1) :])
            session.volatility = float(np.std(last[1:] / last[:-1] - 1.0, ddof=1))
            if trade:
                trade_day(session)
        if whole:
            moves.append(np.abs(session.closes[session.seen] / session.open - 1.0))
        if session.close is not None:
            closes.append(session.close)
        previous = session
    return listed, counts


def in_period(listed: list[Session], period: str) -> list[Session]:
    if period == TEST:
        return [session for session in listed if session.day < HELD_BACK_FROM]
    return [session for session in listed if HELD_BACK_FROM <= session.day < HELD_BACK_END]


def coverage(listed: list[Session]) -> dict[str, Any]:
    """Counts and dates only: what became of each session, and whether there can be a test."""

    kinds = {kind: sum(session.kind == kind for session in listed) for kind in ("traded", "warm_up", "early_close", "gaps", "no_close_before")}
    full = len(listed) - kinds["early_close"]
    skipped = kinds["gaps"] + kinds["no_close_before"]
    share = skipped / full if full else 1.0
    return {
        "from": str(listed[0].day) if listed else None, "to": str(listed[-1].day) if listed else None,
        "sessions": len(listed), **kinds, "skipped_pct": round(share * 100.0, 2), "enough_days": bool(full and share <= MOST_SKIPPED),
    }


def skipped(listed: list[Session]) -> dict[str, str]:
    """The skipped days, each with its reason: never a price."""

    out = {}
    for session in listed:
        if session.kind == "no_close_before":
            out[session.day.isoformat()] = "no close the session before"
        elif session.kind == "gaps":
            times = [clock(at) for at in lacking_times(session)]
            named = f", {times[0]} among them" if len(times) == 1 else f", {len(times)} trading times among them" if times else ""
            out[session.day.isoformat()] = f"{int(lacking(session).sum())} minutes missing{named}"
    return out


def far_mornings(listed: list[Session]) -> list[str]:
    """The days that open more than ``OVERNIGHT`` away from the close before (reading 17)."""

    return [
        session.day.isoformat() for session in listed
        if session.before is not None and session.open is not None and abs(session.open / session.before - 1.0) > OVERNIGHT
    ]


def size_of(session: Session, size: str) -> float:
    if size == "1x":
        return 1.0
    return min(MOST, TARGET / session.volatility) if session.volatility else MOST


def day_return(session: Session, size: str, cost_bps: float, side: int | None = None) -> float:
    """The day's change of the account: units bought with ``size`` times the account at the day's open, each
    position paying ``cost_bps`` of its whole value once (``side``: that side's trades alone)."""

    gained = sum(
        trade["side"] * (trade["exit"] - trade["entry"]) - cost_bps / 10_000.0 * trade["entry"]
        for trade in session.trades if side in (None, trade["side"])
    )
    return size_of(session, size) * gained / session.open


def worst_fall(returns: list[float]) -> float:
    value, top, worst = 1.0, 1.0, 0.0
    for change in returns:
        value = max(0.0, value * (1.0 + change))
        top = max(top, value)
        worst = max(worst, 1.0 - value / top)
    return worst


def exact(returns: list[float]) -> dict[str, float | None]:
    """The figures the mark is read on, not rounded."""

    count = len(returns)
    mean = sum(returns) / count if count else 0.0
    spread = math.sqrt(sum((change - mean) ** 2 for change in returns) / (count - 1)) if count > 1 else 0.0
    return {
        "mean": mean, "error": spread / math.sqrt(count) if spread else None,
        "per_risk": mean / spread if spread else None, "worst_fall": worst_fall(returns),
    }


def shown(returns: list[float]) -> dict[str, Any]:
    figures, value = exact(returns), 1.0
    for change in returns:
        value = max(0.0, value * (1.0 + change))
    error, per_risk = figures["error"], figures["per_risk"]
    return {
        "days": len(returns), "mean_day_bps": round(figures["mean"] * 1e4, 3),
        "error_bps": None if error is None else round(error * 1e4, 3),
        "errors_above_zero": None if error is None else round(figures["mean"] / error, 2),
        "yearly_return_pct": round((value ** (YEAR / len(returns)) - 1.0) * 100.0, 2) if returns else None,
        "per_risk_a_year": None if per_risk is None else round(per_risk * math.sqrt(YEAR), 3),
        "worst_fall_pct": round(figures["worst_fall"] * 100.0, 2), "total_pct": round((value - 1.0) * 100.0, 2),
    }


def mark(returns: list[float], period: str, enough_days: bool, test_per_risk: float | None = None) -> dict[str, Any]:
    """The pass mark fixed in OPS_LOG before any price. No test, and so no pass, without enough days."""

    figures = exact(returns)
    fall = figures["worst_fall"] <= WORST_FALL
    if period == TEST:
        parts = {"enough_errors_above_zero": bool(figures["error"] and figures["mean"] >= MIN_ERRORS * figures["error"]), "worst_fall_in_limit": fall}
    else:
        half = figures["per_risk"] is not None and test_per_risk is not None and figures["per_risk"] >= RISK_KEPT * test_per_risk
        parts = {"above_zero": figures["mean"] > 0, "half_the_test_years_per_risk": bool(half), "worst_fall_in_limit": fall}
    return {"enough_days": enough_days, **parts, "passed": bool(enough_days and all(parts.values()))}


def _side(days: list[Session], size: str, side: int) -> dict[str, Any]:
    trades = [trade for session in days for trade in session.trades if trade["side"] == side]
    gross = [side * (trade["exit"] / trade["entry"] - 1.0) * 1e4 for trade in trades]
    count = len(trades)
    return {
        "trades": count,
        "mean_trade_before_costs_bps": round(sum(gross) / count, 3) if count else None,
        "mean_trade_after_costs_bps": round(sum(gross) / count - COST_BPS, 3) if count else None,
        "share_gaining_pct": round(100.0 * sum(gain > COST_BPS for gain in gross) / count, 1) if count else None,
        **{name: value for name, value in shown([day_return(session, size, COST_BPS, side) for session in days]).items() if name in ("mean_day_bps", "error_bps", "yearly_return_pct")},
    }


def far_prices(listed: list[Session]) -> dict[str, list[str]]:
    """The prices more than ``JUMP`` from the closes of both minutes beside theirs, the same way: day, time and which
    of the four, never the price. The first and the last minute have one side only: there the two nearest minutes
    are read, so a real move of that size is named too. Two bad minutes in a row are not seen."""

    out = {}
    for session in listed:
        there = np.flatnonzero(np.isfinite(session.closes[: session.length]))
        if len(there) < 3:
            continue
        place = np.arange(len(there))
        one, other = place - 1, place + 1
        one[0], other[-1] = 2, len(there) - 3
        beside = session.closes[there]
        low, high = np.minimum(beside[one], beside[other]), np.maximum(beside[one], beside[other])
        named: dict[int, list[str]] = {}
        for name, prices in (("open", session.opens), ("high", session.highs), ("low", session.lows), ("close", session.closes)):
            mine = prices[there]
            for at in there[(mine > high * (1.0 + JUMP)) | (mine < low * (1.0 - JUMP))]:
                named.setdefault(int(at), []).append(name)
        if named:
            out[session.day.isoformat()] = [f"{clock(at)} {', '.join(names)}" for at, names in sorted(named.items())]
    return out


def held(listed: list[Session], first: date) -> dict[str, Any]:
    """The fund itself, held from the session before ``first``: without dividends (reading 12)."""

    before = [session.close for session in listed if session.day < first and session.close is not None][-1:]
    closes = before + [session.close for session in listed if session.day >= first and session.close is not None]
    return shown([now / then - 1.0 for then, now in zip(closes, closes[1:], strict=False)])


def market_report(bars: pd.DataFrame, market: str, period: str, *, test_per_risk: dict[str, float | None] | None = None) -> dict[str, Any]:
    """One fund in one period: its days, its two tries with their mark, and what is shown beside them. With too
    many days skipped there is no test: then its days alone, and no trade is worked out."""

    listed, counts = prepare(bars, HELD_BACK_FROM if period == TEST else HELD_BACK_END, trade=False)
    judged = in_period(listed, period)
    covered, days = coverage(judged), [session for session in judged if session.kind == "traded"]
    if not days:
        raise ValueError(f"{market}: no day to trade in the period")
    if far := far_mornings(listed):
        raise ValueError(f"{market}: a split or a fault on {', '.join(far)}")
    if not covered["enough_days"]:
        return {"no_test": True, "days": covered, "bars_left_out": counts, "tries": {}}
    for session in days:
        trade_day(session)
    tries = {}
    for size in SIZES:
        name = f"{market}_{size}"
        returns = [day_return(session, size, COST_BPS) for session in days]
        years = sorted({session.day.year for session in days})
        tries[name] = {
            **shown(returns),
            "mark": mark(returns, period, covered["enough_days"], (test_per_risk or {}).get(name)),
            "per_risk_exact": exact(returns)["per_risk"],
            "mean_size": round(sum(size_of(session, size) for session in days) / len(days), 3),
            "longs": _side(days, size, 1), "shorts": _side(days, size, -1),
            "years": {
                str(year): shown([day_return(session, size, COST_BPS) for session in days if session.day.year == year]) for year in years
            },
            "other_costs_no_mark": {str(cost): shown([day_return(session, size, cost) for session in days]) for cost in SHOWN_COSTS_BPS},
        }
    trades = [trade for session in days for trade in session.trades]
    return {
        "no_test": False, "days": covered, "bars_left_out": counts, "far_prices": far_prices(judged),
        "trades": len(trades), "trades_a_day": round(len(trades) / len(days), 2), "tries": tries,
        "held_no_dividends": held(listed, days[0].day),
        "every_trade": [
            {"day": t["day"], "side": t["side"], "in": t["in"], "out": t["out"], "before_costs_bps": round(t["side"] * (t["exit"] / t["entry"] - 1.0) * 1e4, 3)}
            for t in trades
        ],
    }


def study(bars: dict[str, pd.DataFrame], period: str, *, test_per_risk: dict[str, float | None] | None = None) -> dict[str, Any]:
    """Both funds in one period. The held-back years need the test years' return per unit of risk."""

    if period == HELD_BACK and test_per_risk is None:
        raise ValueError("the held-back years are judged against the test years' figures")
    if period == TEST and any((frame["stamp"] >= pd.Timestamp(HELD_BACK_FROM)).any() for frame in bars.values()):
        raise ValueError("the test years were given bars of the held-back ones")
    markets = {market: market_report(bars[market], market, period, test_per_risk=test_per_risk) for market in MARKETS}
    return {
        "research_only": True, "period": period,
        "rule": {
            "average_price": "volume-weighted, (high + low + close) / 3", "lookback": LOOKBACK, "decisions": [clock(at) for at in DECISIONS], "fill_after_minutes": DELAY, "target_volatility": TARGET, "most": MOST,
            "cost_bps": COST_BPS, "min_errors": MIN_ERRORS, "worst_fall": WORST_FALL, "risk_kept": RISK_KEPT, "held_back_from": str(HELD_BACK_FROM),
        },
        "passed": {
            f"{market}_{size}": not report["no_test"] and report["tries"][f"{market}_{size}"]["mark"]["passed"]
            for market, report in markets.items() for size in SIZES
        },
        "markets": markets,
    }


__all__ = ["DECISIONS", "MARKETS", "TRIES", "average_price", "coverage", "day_return", "far_mornings", "far_prices", "mark", "prepare", "size_of", "skipped", "study", "tidy", "trade_day"]
