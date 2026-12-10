"""Intraday short research (2026-12-10, roadmap stage 3) -- RESEARCH ONLY, never trades.

The practice lane's focus trades four intraday short keys (``paper_exploration_lane_focus``:
``vwap_reclaim`` short on 5m, 10m and 15m, ``intraday_vwap_trend`` short on 15m). On 12-09 they
had no backtest at all: the short research of app/backtesting/short_research.py is daily only,
and the minute-bar pass backtests these two strategies as longs, where their bracketed
``entry_short`` SELLs only ever close a long. The lane's own record is 4 closed trades.

This adds the missing test and nothing else. When the scheduled minute-bar pass has just run
one of these strategies on one of its timeframes, it runs the same walk-forward once more with
``EngineConfig(short_entries=True)``: the same fetched bars, folds, sealed holdout, session-end
flatten, bar-late fill, $10,000 account, risk per trade, eToro fees and Alpaca / stress cost
profiles as the long row beside it, so the two read in the same R. The long unit's recorded
signals are replayed (``RecordedSignals``: the engine asks for a signal on every evaluated bar
whatever its position), so the strategy is not evaluated a second time.

What the test is not. The practice lane takes a short only when its own rules also allow it
(the market-direction check among them); this scores every bracketed short signal the strategy
emits, so it covers trades the lane would refuse.

Kept away from everything that decides anything:

* rows are named ``"<strategy>:short_research"`` and end ``":walk_forward_research_short"``.
  The evidence gate and the decay baseline match the suffix ``":walk_forward_oos"``, the daily
  short verdicts (which the paper short lane reads) ``":walk_forward_oos_short"``, and the
  screener, live ranker and signal validation look up an exact strategy name, a mirrored short's
  being ``"<strategy>:short"``. None of them matches a row written here;
* the engine is repo-less, so only ``_run_strategy``'s one relabelled row is persisted, and the
  result is never added to the batch's results, rankings or tripwires;
* the only reader is the strategy review (app/performance/strategy_review.py), display only.

Switch: ``backtest_intraday_short_research_enabled`` (on by default like the daily short
research; ``false`` turns it off, and the test defaults keep it off). With it off the pass runs
exactly as before. With it on every long row a pass writes is still the same row (tests pin
both), but the research takes its time out of the pass's own deadline, so a pass reaches
slightly fewer long units and the minute-bar rotation, which the minute-bar verdicts pool over
7 days, gets that much slower: 3.6% measured on 2026-12-10 (5.9 s on a 166 s symbol sweep
of 29 long units, before the four row inserts). A unit never starts once the deadline has
passed; it is counted as skipped and its row waits for the next rotation, since the cursor
moves on with its long unit. Each pass logs what it ran and how long it took
(``intraday_short_research`` in the ``batch_backtest_run`` run log and on the logger).

Two limits of the comparison with the long row. The engine's stop floor
(``min_stop_session_atr_multiple``, 0 = off, the default) is long-only, so with a floor set the
long row would have it and the short row not. And like the long rows, any walk-forward
minute-bar run writes these while the flag is on, an operator's API run included.
"""

from __future__ import annotations

from typing import Any

RESEARCH_NAME_SUFFIX = ":short_research"
RESEARCH_OOS_SUFFIX = ":walk_forward_research_short"
RESEARCH_OOS_PATTERN = "%:walk_forward_research_short"
# The lane's four intraday short keys, by strategy.
RESEARCH_TIMEFRAMES: dict[str, tuple[str, ...]] = {
    "vwap_reclaim": ("5m", "10m", "15m"),
    "intraday_vwap_trend": ("15m",),
}


def enabled(settings: Any) -> bool:
    return bool(getattr(settings, "backtest_intraday_short_research_enabled", False))


def research_strategies(settings: Any, timeframe: str) -> frozenset[str]:
    """The strategies whose short side is researched on ``timeframe`` (none while it is off)."""

    if not enabled(settings):
        return frozenset()
    tf = str(timeframe or "").lower()
    return frozenset(name for name, timeframes in RESEARCH_TIMEFRAMES.items() if tf in timeframes)


def lane_key(row_key: str) -> str:
    """``"vwap_reclaim:short_research:5m"`` (row name and timeframe) as the lane names the key:
    ``"vwap_reclaim:short:5m"``."""

    return str(row_key).replace(f"{RESEARCH_NAME_SUFFIX}:", ":short:", 1)


__all__ = [
    "RESEARCH_NAME_SUFFIX",
    "RESEARCH_OOS_PATTERN",
    "RESEARCH_OOS_SUFFIX",
    "RESEARCH_TIMEFRAMES",
    "enabled",
    "lane_key",
    "research_strategies",
]
