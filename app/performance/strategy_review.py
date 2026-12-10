"""Strategy review: how sure each key's pooled out-of-sample expectancy is (2026-12-07).

Roadmap stage 2 (ROADMAP.md, "The plan from 2026-12-06"). On 12-06 no ``strategy:timeframe`` key
passed the evidence gate and the daily ones moved from one side of zero to the other from day to
day (OPS_LOG 12-03: each symbol's walk-forward fold grid starts at its oldest bar, so it slides a
bar a day and every re-run draws a different trade set). A pooled mean without an error range
cannot tell a strategy that loses from one that is merely unproven. This module adds the two
readings the review needs, from what the gate refresh already has in hand:

* ``keys``: for every key the pooled expectancy in R, its trade count, the standard error of
  that mean and the 95% range (mean -/+ 1.96 standard errors). The pool is exactly the evidence
  gate's (``compute_verdicts``: the newest walk-forward OOS row per symbol, the same rows passed
  on, already parsed). A row written from 2026-12-07 carries the sum of its squared trade
  results (``pnl_sumsq_usd``, app/backtesting/batch.py), which with its count and mean gives the
  exact pooled variance; an older row is estimated from its win rate, average win and average
  loss, which leaves out the spread among the winners and among the losers and so reads too
  narrow. ``exact`` is the share of the pool's trades that come from exact rows.
* ``days``: each key's reading on each market day (the last refresh of that New York date), up
  to ``HISTORY_DAYS``. One day's reading is one fold grid, so their spread shows how much a key
  depends on where the folds happen to fall. A weekend or a holiday adds no bar and no reading.

What the numbers are not. The standard error treats trades as independent. Trades of one
strategy on the same days in different symbols move together, so the true range is wider than
the one shown: a range that straddles zero is unproven for certain, one that clears zero is
weaker evidence than it looks. The days overlap almost entirely (the same bars, a shifted
grid), so they are not thirty samples.

``short_research`` (2026-12-10) is the same reading for the intraday short research rows
(app/backtesting/intraday_short_research.py), under the practice lane's names for the keys
(``"<strategy>:short:<timeframe>"``): its own query, its own ``keys`` and ``days``, plus each
key's symbols, sealed-holdout mean and its mean under the Alpaca and stress cost profiles. It
is there only while ``backtest_intraday_short_research_enabled`` is set (a section already
stored is carried over unchanged when it is off or its query fails). Its query runs on the
maintenance tick, so it is made at most every ``SHORT_RESEARCH_REFRESH_MINUTES``: the rows
change by about a symbol a backtest pass. ``r``, the range and ``label`` are the eToro-priced
run's, like every long key's; ``alpaca_r`` and ``stress_r`` are bare pooled means with their
own trade counts (a row keeps no sum of squares for a cost profile), and the practice lane
trades on Alpaca.

DISPLAY ONLY. It is stored under its own key (``REVIEW_KEY``), never in the verdicts payload,
and nothing reads it but the read-only route ``GET /scorecard/review``: no gate, verdict, streak,
eToro rule or paper rule. ``refresh_review`` never raises, and it runs after the verdicts are
written, so it cannot fail or delay the refresh the gates depend on. ``label`` is a reading aid
for the review (``negative``: the whole 95% range is below zero; ``positive``: all of it above;
``unclear``; ``few``: under the gate's minimum trade count), not a decision: which keys stop
placing paper trades is the operator's.
"""

from __future__ import annotations

import contextlib
import json
import math
from datetime import datetime
from typing import Any

from app.utils import market_calendar

REVIEW_KEY = "strategy_evidence:review"
SHORT_RESEARCH_FIELD = "short_research"
SHORT_RESEARCH_REFRESH_MINUTES = 120
SUMSQ_FIELD = "pnl_sumsq_usd"  # a row's sum of squared per-trade results, in $
HISTORY_DAYS = 30
Z95 = 1.96


def _number(value: Any) -> float:
    try:
        number = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _row_sums(metrics: dict[str, Any]) -> tuple[int, float, float, bool]:
    """A row's (trades, sum of results, sum of squared results, whether that last is exact)."""

    trades = int(_number(metrics.get("number_of_trades")))
    if trades <= 0:
        return 0, 0.0, 0.0, True
    mean = _number(metrics.get("expectancy_usd"))
    total = mean * trades
    raw = metrics.get(SUMSQ_FIELD)
    numeric = isinstance(raw, int | float) and not isinstance(raw, bool)
    if numeric and math.isfinite(raw) and raw >= 0:
        return trades, total, float(raw), True
    # An older row: winners at their average, losers at theirs. Never below the mean's own
    # square, so a pool is never given a negative variance by its estimate.
    share = min(max(_number(metrics.get("win_rate")) / 100.0, 0.0), 1.0)
    win, loss = _number(metrics.get("average_win")), _number(metrics.get("average_loss"))
    estimate = trades * (share * win * win + (1.0 - share) * loss * loss)
    return trades, total, max(estimate, trades * mean * mean), False


def pool_stats(
    rows: list[tuple[str, dict[str, Any]]], *, min_trades: int, risk_usd: float
) -> dict[str, dict[str, Any]]:
    """Per key: the pooled mean in R, its standard error and 95% range (``rows``: the evidence
    gate's ``(key, metrics)`` pairs, one per symbol)."""

    pools: dict[str, dict[str, float]] = {}
    for key, metrics in rows:
        trades, total, sumsq, exact = _row_sums(metrics if isinstance(metrics, dict) else {})
        pool = pools.setdefault(str(key), {"n": 0.0, "sum": 0.0, "sumsq": 0.0, "exact_n": 0.0})
        pool["n"] += trades
        pool["sum"] += total
        pool["sumsq"] += sumsq
        pool["exact_n"] += trades if exact else 0

    stats: dict[str, dict[str, Any]] = {}
    for key, pool in pools.items():
        count = int(pool["n"])
        entry: dict[str, Any] = {"n": count, "r": None, "se": None, "lo": None, "hi": None}
        entry["exact"] = round(pool["exact_n"] / count, 3) if count else None
        if count:
            mean = pool["sum"] / count
            entry["r"] = round(mean / risk_usd, 4)
        if count > 1:
            variance = max(pool["sumsq"] - pool["sum"] ** 2 / count, 0.0) / (count - 1)
            error = math.sqrt(variance / count) / risk_usd
            entry["se"] = round(error, 4)
            entry["lo"] = round(mean / risk_usd - Z95 * error, 4)
            entry["hi"] = round(mean / risk_usd + Z95 * error, 4)
        entry["label"] = _label(entry, min_trades)
        stats[key] = entry
    return stats


def _label(entry: dict[str, Any], min_trades: int) -> str:
    if entry["n"] < min_trades or entry["se"] is None:
        return "few"
    if entry["hi"] < 0:
        return "negative"
    if entry["lo"] > 0:
        return "positive"
    return "unclear"


def with_today(
    days: Any, stats: dict[str, dict[str, Any]], now: datetime
) -> dict[str, list[list[Any]]]:
    """``days`` with each key's reading of ``now``'s New York date put in (it replaces an
    earlier one of that date), at most ``HISTORY_DAYS`` a key; a key last read more than
    ``HISTORY_DAYS`` readings ago is dropped with its last entry. On a day without a session
    nothing is added."""

    today = now.astimezone(market_calendar.NEW_YORK).date()
    kept: dict[str, list[list[Any]]] = {}
    for key, entries in (days if isinstance(days, dict) else {}).items():
        good = [
            list(entry[:3])
            for entry in (entries if isinstance(entries, list) else [])
            if isinstance(entry, list) and len(entry) >= 3 and isinstance(entry[0], str)
        ]
        if good:
            kept[str(key)] = good
    if market_calendar.is_session_day(today):
        stamp = today.isoformat()
        for key, entry in stats.items():
            if entry["r"] is None:
                continue
            entries = [item for item in kept.get(key, []) if item[0] != stamp]
            entries.append([stamp, entry["r"], entry["n"]])
            kept[key] = entries
    # Oldest dates out: every key keeps its newest HISTORY_DAYS readings, and a key with no
    # reading among the newest HISTORY_DAYS dates of all goes.
    dates = sorted({item[0] for entries in kept.values() for item in entries})[-HISTORY_DAYS:]
    oldest = dates[0] if dates else ""
    trimmed: dict[str, list[list[Any]]] = {}
    for key, entries in kept.items():
        recent = sorted((item for item in entries if item[0] >= oldest), key=lambda item: item[0])
        if recent:
            trimmed[key] = recent[-HISTORY_DAYS:]
    return trimmed


def build_review(
    rows: list[tuple[str, dict[str, Any]]],
    previous: Any,
    now: datetime,
    *,
    min_trades: int,
    risk_usd: float,
) -> dict[str, Any]:
    stats = pool_stats(rows, min_trades=min_trades, risk_usd=risk_usd)
    days = previous.get("days") if isinstance(previous, dict) else None
    return {
        "computed_at": now.isoformat(),
        "z": Z95,
        "min_trades": int(min_trades),
        "keys": stats,
        "days": with_today(days, stats, now),
    }


def short_research_section(
    db: Any, settings: Any, previous: Any, now: datetime, *, min_trades: int, risk_usd: float
) -> dict[str, Any]:
    """The intraday short research rows pooled like the long ones, under the lane's key names
    (their own query: no long row is in it, and no long reading has one of these)."""

    from app.backtesting.intraday_short_research import RESEARCH_OOS_PATTERN, lane_key
    from app.performance.strategy_evidence import compute_verdicts

    rows: list[tuple[str, dict[str, Any]]] = []
    pooled = compute_verdicts(db, settings, now=now, pattern=RESEARCH_OOS_PATTERN, rows_out=rows)
    stats = pool_stats(
        [(lane_key(key), metrics) for key, metrics in rows], min_trades=min_trades, risk_usd=risk_usd
    )
    for key, numbers in pooled.items():
        entry = stats.get(lane_key(key))
        if entry is None:
            continue
        entry["symbols"] = int(numbers.get("symbols") or 0)
        entry["holdout_n"] = int(numbers.get("holdout_trades") or 0)
        entry["holdout_r"] = _r(numbers.get("holdout_expectancy_usd"), entry["holdout_n"], risk_usd)
        profiles = numbers.get("cost_profiles")
        for name, profile in (profiles if isinstance(profiles, dict) else {}).items():
            entry[f"{name}_n"] = int(_number(profile.get("oos_trades")))
            entry[f"{name}_r"] = _r(profile.get("oos_expectancy_usd"), entry[f"{name}_n"], risk_usd)
    days = previous.get("days") if isinstance(previous, dict) else None
    return {"computed_at": now.isoformat(), "keys": stats, "days": with_today(days, stats, now)}


def _r(expectancy_usd: Any, trades: Any, risk_usd: float) -> float | None:
    return round(_number(expectancy_usd) / risk_usd, 4) if int(_number(trades)) > 0 else None


def _section_due(section: Any, now: datetime) -> bool:
    """False while the stored section is younger than ``SHORT_RESEARCH_REFRESH_MINUTES``."""

    try:
        age = now - datetime.fromisoformat(str(section["computed_at"]))
    except (KeyError, TypeError, ValueError):
        return True
    return not 0 <= age.total_seconds() < SHORT_RESEARCH_REFRESH_MINUTES * 60


def refresh_review(
    rows: list[tuple[str, dict[str, Any]]], settings: Any, runtime_state: Any, now: datetime
) -> bool:
    """Store the review for the rows the verdicts were just computed from and, while its flag is
    on, the short research section (read through ``runtime_state.db``, so the verdict refresh
    that calls this is not changed for it). Display only; never raises (False: nothing stored)."""

    try:
        from app.backtesting.intraday_short_research import enabled
        from app.performance.strategy_evidence import BACKTEST_RISK_USD

        try:
            previous = json.loads(runtime_state.get(REVIEW_KEY) or "{}")
        except (TypeError, ValueError):
            previous = {}
        bars = {
            "min_trades": int(getattr(settings, "strategy_evidence_min_trades", 40) or 40),
            "risk_usd": BACKTEST_RISK_USD,
        }
        review = build_review(rows, previous, now, **bars)
        section = previous.get(SHORT_RESEARCH_FIELD) if isinstance(previous, dict) else None
        db = getattr(runtime_state, "db", None)
        if db is not None and enabled(settings) and _section_due(section, now):
            # A failure leaves the long review standing and the last section as it was.
            with contextlib.suppress(Exception):
                section = short_research_section(db, settings, section, now, **bars)
        if isinstance(section, dict):
            review[SHORT_RESEARCH_FIELD] = section
        runtime_state.set(REVIEW_KEY, json.dumps(review, allow_nan=False))
        return True
    except Exception:  # noqa: BLE001 - display only: never fails the verdict refresh
        return False


def read_review(runtime_state: Any) -> dict[str, Any]:
    """The stored review with each key's day readings summed up (``day_stats``: how many, the
    lowest, the highest, the mean and how many were above zero); {} when there is none."""

    try:
        review = json.loads(runtime_state.get(REVIEW_KEY) or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(review, dict) or not isinstance(review.get("keys"), dict):
        return {}
    review["day_stats"] = _day_stats(review.get("days"))
    section = review.get(SHORT_RESEARCH_FIELD)
    if isinstance(section, dict):
        section["day_stats"] = _day_stats(section.get("days"))
    return review


def _day_stats(days: Any) -> dict[str, dict[str, Any]]:
    summary: dict[str, dict[str, Any]] = {}
    for key, entries in (days if isinstance(days, dict) else {}).items():
        values = [
            float(item[1])
            for item in (entries if isinstance(entries, list) else [])
            if isinstance(item, list) and len(item) >= 2 and isinstance(item[1], int | float)
        ]
        if values:
            summary[key] = {
                "days": len(values),
                "min": round(min(values), 4),
                "max": round(max(values), 4),
                "mean": round(sum(values) / len(values), 4),
                "above_zero": sum(1 for value in values if value > 0),
            }
    return summary


__all__ = [
    "HISTORY_DAYS",
    "REVIEW_KEY",
    "SHORT_RESEARCH_FIELD",
    "SUMSQ_FIELD",
    "build_review",
    "pool_stats",
    "read_review",
    "refresh_review",
    "short_research_section",
    "with_today",
]
