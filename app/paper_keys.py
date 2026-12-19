"""Strategy keys the operator chose for the paper lanes, as plain data (no imports).

Keys are ``<strategy>:<timeframe>``; a short ``<strategy>:short:<timeframe>``, as the
leaderboard and the review key them. ``app/runtime_settings.py`` takes its defaults from here.
"""

from __future__ import annotations

# The practice (exploration) lane's focus (operator 2026-11-22: "Focus practice on intraday";
# app/workflow/exploration.py). vwap_reclaim's 5m and 10m shorts left it on 2026-12-19 (below).
PRACTICE_FOCUS_KEYS: tuple[str, ...] = (
    "gap_continuation_fade:15m",
    "vwap_reclaim:short:15m",
    "intraday_vwap_trend:short:15m",  # that strategy's one timeframe
)

# Keys that place no paper entry, in either lane (operator 2026-12-19, "Stop losing
# strategies"): the keys the stage 2 review of 2026-12-18 read as clearly losing, the whole 95%
# range below zero over at least 40 out-of-sample trades (OPS_LOG 2026-12-18). The evidence gate
# refuses them (``strategy_key_stopped``) whatever their evidence; they are still scanned,
# backtested and reviewed, so a recovery shows. Open positions keep their exits. The keys the
# reading called unclear keep trading.
STOPPED_STRATEGY_KEYS: tuple[str, ...] = (
    # Daily.
    "overnight_drift:1d",
    "pullback_trend:1d",
    # Minute-bar longs.
    "anchored_vwap_pullback_continuation:5m",
    "anchored_vwap_pullback_continuation:15m",
    "confluence_recovery_breakout:15m",
    "early_breakout_pullback_continuation:15m",
    "ema_trend_stack:5m",
    "ema_trend_stack:10m",
    "ema_trend_stack:15m",
    "failed_breakdown_reversal:15m",
    "inside_bar_narrow_range_breakout:15m",
    "intraday_vwap_trend:15m",
    "liquidity_expansion_continuation:5m",
    "liquidity_expansion_continuation:15m",
    "momentum_breakout:15m",
    "opening_range_breakout_retest:5m",
    "opening_range_breakout_retest:15m",
    "relative_volume_reclaim_continuation:5m",
    "relative_volume_reclaim_continuation:15m",
    "rsi_reversal:5m",
    "rsi_reversal:10m",
    "rsi_reversal:15m",
    "rsi_vwap_ema_confluence:5m",
    "vwap_reclaim:5m",
    "vwap_reclaim:10m",
    "vwap_reclaim:15m",
    # Intraday shorts (the short research).
    "vwap_reclaim:short:5m",
    "vwap_reclaim:short:10m",
)
