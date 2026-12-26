"""Large stocks after a sharp fall against the others over a week (roadmap stage 3, candidate 12).

RESEARCH ONLY. Fixed in OPS_LOG on 2026-12-26 before any price was fetched, and implemented exactly:

* stocks: candidate 5's list outside the bot's own (``wide_universe.outside_stocks``), read and
  screened by its loader; a stock can be picked once it has ``MIN_BARS`` bars;
* at the last close of each week, the ``PICKS`` stocks with the lowest return over the last
  ``LOOKBACK`` sessions; each bought at the next session's open and sold at the open after the
  next week's last close (so from one week's first open to the next week's first open);
* costs: ``FEE_USD`` plus ``COST_BPS`` on each buy and each sale, ``TRADE_USD`` a trade;
* ``HAIRCUT`` off every trade, for the companies that are not on a list made in 2026;
* beside it (a) the plain average of every stock that could be picked, over the same opens, no
  costs, and (b) SPY bought once at the same costs and held;
* test: weeks bought from ``TEST_FROM`` whose sale is before ``HELD_BACK_FROM``; held back: weeks
  bought from then on whose sale is before ``HELD_BACK_END``. The test is read from bars before
  ``HELD_BACK_FROM`` alone;
* pass mark (``_mark``), after costs and the haircut, in both periods.

What a stock is ranked on is known at the ranking close. An order for a stock with no open on
the buying day is not filled (its fifth stays in cash); one with no open on the selling day is
sold at its next open. Both are counted. It decides nothing, touches no database and is read by
no gate, verdict or trading rule.
"""

from __future__ import annotations

import math
from datetime import date, datetime
from typing import Any

import numpy as np
import pandas as pd

from app.research import vol_managed
from app.research.sector_rotation import check_no_closed_days
from app.research.wide_universe import Unreadable, bars_from_chart

BENCHMARK = "SPY"
PICKS = 5
LOOKBACK = 5
MIN_BARS = 250
FEE_USD = 1.0
COST_BPS = 5.0
RATE = COST_BPS / 10_000.0
START_VALUE = 10_000.0
TRADE_USD = START_VALUE / PICKS
HAIRCUT = 0.0025
MIN_ERRORS = 2.0
TEST_FROM = date(2006, 1, 1)
HELD_BACK_FROM = date(2023, 12, 1)
HELD_BACK_END = date(2026, 12, 1)
MIN_STOCKS = 100  # fewer readable stocks than this and the list is not the one written down


def read(payloads: dict[str, dict[str, Any]], *, today: date, until: date) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, Any]]:
    """The opens and closes by session (SPY's sessions) and stock, from the bars before
    ``until`` alone, and what was left out. A stock's bar on a day SPY has none is refused."""

    opens, closes, left_out, counts = {}, {}, {}, {}
    for symbol, payload in payloads.items():
        try:
            frame, count = bars_from_chart(payload, today=today, until=until)
        except Unreadable as exc:
            if symbol == BENCHMARK:
                raise
            left_out[symbol] = str(exc)
            continue
        index = pd.DatetimeIndex(pd.to_datetime(frame["date"]))
        opens[symbol], closes[symbol] = pd.Series(frame["open"].to_numpy(), index), pd.Series(frame["close"].to_numpy(), index)
        counts[symbol] = count
    sessions = closes[BENCHMARK].index
    vol_managed.check_sessions(closes[BENCHMARK].to_frame(), sessions[-1])
    check_no_closed_days(closes[BENCHMARK].to_frame(), sessions[-1])
    for symbol, series in closes.items():
        extra = series.index.difference(sessions)
        if len(extra):
            left_out[symbol] = f"{len(extra)} bars on days with no session, first {extra[0].date()}"
    kept = [symbol for symbol in closes if symbol not in left_out]
    table = {name: pd.DataFrame({s: part[s] for s in kept}).reindex(sessions) for name, part in (("o", opens), ("c", closes))}
    notes = {
        "stocks": len(kept) - 1, "left_out": left_out,
        "widened": int(sum(counts[s]["widened"] for s in kept)), "bad_prints": int(sum(counts[s]["bad_prints"] for s in kept)),
        "large_moves": _large_moves(table["c"]),
    }
    return table["o"], table["c"], notes


def _large_moves(closes: pd.DataFrame) -> list[str]:
    """Stock and day of every one-day move past 45%, to be checked by hand: a split or a
    spin-off left in the prices looks like one. Never a price."""

    moves = closes.pct_change(fill_method=None).abs()
    return [f"{symbol} {day.date()}" for symbol in moves for day in moves.index[moves[symbol] > 0.45]]


def weeks_of(sessions: pd.DatetimeIndex) -> list[tuple[int, int, int]]:
    """For each week with a full one after it: the places of its last session, of the next
    week's first (the buy) and of the first of the week after that (the sale)."""

    year_week = [tuple(day.isocalendar())[:2] for day in sessions]
    firsts = [0] + [i for i in range(1, len(sessions)) if year_week[i] != year_week[i - 1]]
    return [(buy - 1, buy, sale) for buy, sale in zip(firsts[1:], firsts[2:], strict=False)]


def ranked(closes: np.ndarray, bars: np.ndarray, at: int) -> list[int]:
    """The columns that can be picked at the close ``at``, lowest return first (a tie keeps the
    list's order). ``bars`` counts each column's bars up to and including each session."""

    if at < LOOKBACK:
        return []
    now, before = closes[at], closes[at - LOOKBACK]
    able = [i for i in range(closes.shape[1]) if bars[at, i] >= MIN_BARS and np.isfinite(now[i]) and np.isfinite(before[i])]
    return sorted(able, key=lambda i: now[i] / before[i])


def _gross(prices: np.ndarray, column: int, buy: int, sale: int) -> tuple[float, bool] | None:
    """Price sold at over price bought at, and whether the sale had to wait; None: not bought."""

    first = prices[buy, column]
    if not np.isfinite(first):
        return None
    later = prices[sale:, column]
    found = np.flatnonzero(np.isfinite(later))
    if not len(found):  # no price again: sold at nothing is the only honest reading
        return 0.0, True
    return float(later[found[0]] / first), bool(found[0])


def net(gross: float, spent: float) -> float:
    """What a trade of ``spent`` dollars, costs in it, returns after both costs."""

    units = (spent - FEE_USD) / (1.0 + RATE)
    return (units * gross * (1.0 - RATE) - FEE_USD) / spent - 1.0


def run(opens: pd.DataFrame, closes: pd.DataFrame, first: date, end: date) -> dict[str, Any]:
    """The weeks bought from ``first`` whose sale is before ``end``."""

    sessions = closes.index
    stocks = [symbol for symbol in closes if symbol != BENCHMARK]
    close, open_ = closes[stocks].to_numpy(), opens[stocks].to_numpy()
    bars = np.isfinite(close).cumsum(axis=0)
    spy = opens[BENCHMARK].to_numpy()
    weeks = [w for w in weeks_of(sessions) if sessions[w[1]].date() >= first and sessions[w[2]].date() < end]
    trades, by_week = [], []
    values = {"with_haircut": START_VALUE, "without": START_VALUE}
    not_filled = waited = 0
    for at, buy, sale in weeks:
        able = ranked(close, bars, at)
        if len(able) < PICKS:
            raise ValueError(f"fewer than {PICKS} stocks to pick from on {sessions[at].date()}")
        everyone = [result[0] - 1.0 for result in (_gross(open_, i, buy, sale) for i in able) if result]
        average = sum(everyone) / len(everyone)
        week = []
        for i in able[:PICKS]:
            result = _gross(open_, i, buy, sale)
            if result is None:
                not_filled += 1
                continue
            waited += result[1]
            at_close = _gross(close, i, buy, sale)
            week.append({
                "stock": stocks[i], "bought": sessions[buy].date().isoformat(), "sold": sessions[sale].date().isoformat(),
                "gross": result[0] - 1.0, "net": net(result[0], TRADE_USD) - HAIRCUT, "average": average,
                "gross_at_closes": None if at_close is None else at_close[0] - 1.0,
            })
        for name, cut in (("with_haircut", HAIRCUT), ("without", 0.0)):
            part = values[name] / PICKS
            values[name] += sum(part * (net(trade["gross"] + 1.0, part) - cut) for trade in week)
        trades.extend(week)
        if week:
            by_week.append({
                "bought": week[0]["bought"], "lead": sum(t["net"] - average for t in week) / len(week), "able": len(able),
            })
    start, last = weeks[0][1], weeks[-1][2]
    return {
        "trades": trades, "weeks": by_week, "values": values, "not_filled": not_filled, "waited": waited,
        "spy_end": (START_VALUE - FEE_USD) / (1.0 + RATE) * float(spy[last] / spy[start]),
        "from": sessions[start].date().isoformat(), "to": sessions[last].date().isoformat(),
    }


def figures(result: dict[str, Any]) -> dict[str, Any]:
    """The period's figures, in percent, without the mark."""

    trades, leads = result["trades"], [week["lead"] for week in result["weeks"]]
    count, weeks = len(trades), len(leads)

    def mean(name: str) -> float:
        return sum(trade[name] for trade in trades) / count

    lead = sum(leads) / weeks
    error = math.sqrt(sum((x - lead) ** 2 for x in leads) / (weeks - 1) / weeks)
    years = (pd.Timestamp(result["to"]) - pd.Timestamp(result["from"])).days / 365.25
    at_closes = [t["gross_at_closes"] - t["average"] for t in trades if t["gross_at_closes"] is not None]
    by_year: dict[str, list[float]] = {}
    for week in result["weeks"]:
        by_year.setdefault(week["bought"][:4], []).append(week["lead"])
    return {
        "from": result["from"], "to": result["to"], "trades": count, "weeks": weeks,
        "trades_a_month": round(count / (years * 12), 1),
        "not_filled": result["not_filled"], "sale_waited": result["waited"],
        "stocks_to_pick_from": [min(w["able"] for w in result["weeks"]), max(w["able"] for w in result["weeks"])],
        "mean_trade_pct": round(100 * mean("net"), 4), "mean_lead_pct": round(100 * lead, 4),
        "lead_error_pct": round(100 * error, 4), "lead_in_errors": round(lead / error, 2),
        "won_pct": round(100 * sum(t["net"] > 0 for t in trades) / count, 1),
        "end_value": round(result["values"]["with_haircut"], 2), "spy_end_value": round(result["spy_end"], 2),
        "shown_no_mark": {
            "mean_trade_pct_before_haircut": round(100 * (mean("net") + HAIRCUT), 4),
            "mean_lead_pct_before_haircut": round(100 * (lead + HAIRCUT), 4),
            "mean_trade_pct_before_costs": round(100 * mean("gross"), 4),
            "mean_average_stock_pct": round(100 * mean("average"), 4),
            "end_value_before_haircut": round(result["values"]["without"], 2),
            "mean_lead_pct_before_costs_filled_at_closes": round(100 * sum(at_closes) / len(at_closes), 4) if at_closes else None,
            "lead_by_year_pct": {year: round(100 * sum(x) / len(x), 3) for year, x in sorted(by_year.items())},
            "largest": sorted(f"{t['stock']} {t['bought']} {100 * t['gross']:+.0f}%" for t in trades if abs(t["gross"]) > 0.40),
        },
    }


def _mark(shown: dict[str, Any], *, test: bool) -> dict[str, bool]:
    parts = {
        "mean_trade_above_zero": shown["mean_trade_pct"] > 0,
        "lead_over_the_average_stock": shown["mean_lead_pct"] > 0 and (not test or shown["lead_in_errors"] >= MIN_ERRORS),
        "ends_above_spy_held": shown["end_value"] > shown["spy_end_value"],
    }
    return {**parts, "passed": all(parts.values())}


def study(payloads: dict[str, dict[str, Any]], *, now: datetime, include_held_back: bool = False) -> dict[str, Any]:
    """The test period, from its own bars alone; the held-back one only with ``include_held_back``."""

    def period(until: date, first: date, end: date, *, test: bool) -> dict[str, Any]:
        opens, closes, notes = read(payloads, today=now.date(), until=until)
        if notes["stocks"] < MIN_STOCKS:
            raise ValueError(f"only {notes['stocks']} readable stocks")
        shown = figures(run(opens, closes, first, end))
        return {**shown, "data": notes, "mark": _mark(shown, test=test)}

    out: dict[str, Any] = {
        "computed_at": now.isoformat(), "research_only": True,
        "rule": {
            "picks": PICKS, "lookback": LOOKBACK, "min_bars": MIN_BARS, "fee_usd": FEE_USD, "cost_bps": COST_BPS,
            "trade_usd": TRADE_USD, "haircut_pct": 100 * HAIRCUT, "held_back_from": HELD_BACK_FROM.isoformat(),
        },
        "test": period(HELD_BACK_FROM, TEST_FROM, HELD_BACK_FROM, test=True),
        "held_back": {"hidden": True},
    }
    if include_held_back:
        out["held_back"] = period(HELD_BACK_END, HELD_BACK_FROM, HELD_BACK_END, test=False)
        out["passed"] = bool(out["test"]["mark"]["passed"] and out["held_back"]["mark"]["passed"])
    return out


__all__ = ["figures", "net", "ranked", "read", "run", "study", "weeks_of"]
