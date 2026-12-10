"""Run backtests across a universe of symbols and aggregate summaries.

Historically this class lived inside ``app/screener/service.py`` as
``BatchBacktestService``. The 1,500-line screener module no longer has any
business owning a backtest runner, and the brief's file-size ceiling (600
lines) requires it to shrink. The class now lives here and is re-exported
from ``app.screener.service`` for backward compatibility with existing
callers.

Behaviour change from the pre-audit version: this runner now executes each
strategy through walk-forward folds (when enabled) and aggregates the
out-of-sample metrics instead of returning a single in-sample pass. Callers
that still want an in-sample pass can set ``walk_forward=False``.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from dataclasses import replace
from math import isfinite
from typing import Any

import pandas as pd

from app.backtesting.cost_model import with_etoro_trade_fees
from app.backtesting.engine import BacktestEngine, EngineConfig
from app.backtesting.intraday_plan import (
    history_bars_for,
    intraday_variants,
    is_intraday,
    is_minute_bar,
    splitter_for,
)
from app.backtesting.intraday_short_research import (
    RESEARCH_NAME_SUFFIX,
    RESEARCH_OOS_SUFFIX,
    research_strategies,
)
from app.backtesting.metrics import bars_per_year_for, leakage_tripwire_triggered
from app.backtesting.strategy_selection import strategy_kwargs_for, strategy_specs_for
from app.backtesting.venue_costs import (
    COST_PROFILES_FIELD,
    RecordedSignals,
    profile_metrics,
    venue_cost_models,
)
from app.backtesting.walk_forward import WalkForwardSplitter, aggregate_out_of_sample
from app.models.screener import BatchBacktestSummary
from app.runtime_settings import AppSettings
from app.strategies import get_strategy
from app.universe import resolve_universe
from app.utils.ids import generate_id
from app.utils.time import utc_now

logger = logging.getLogger(__name__)

# Timeframes whose folds give a strategy more warm-up than the train window when it needs it
# (2026-11-07). A 180-day daily train window holds ~124 bars, below the 210 that
# connors_rsi2_reversion and overnight_drift require (their 200-EMA trend filter): both
# returned None on every bar of every fold and the gate recorded 0 OOS trades for them, while
# the live scan (400 daily bars) does emit them. Every other daily strategy needs at most 120
# bars, which the train window covers, so it keeps exactly the train window and its results
# do not move. 1h, 1w and the minute bars are left as they were: some of their strategies have
# the same shortfall, but a deeper warm-up there would change evidence the gate already reads.
DEEP_WARMUP_TIMEFRAMES = frozenset({"1d"})
# Strategies kept on the train-window warm-up although they need more: a strategy whose
# evidence would describe a different trade from the one paper (and the eToro copy after it)
# makes. overnight_drift was held back on 2026-11-07 until paper honoured its one-bar hold
# (metadata max_hold_bars=1); paper does since app/automation/max_hold_exit.py, so it is released.
DEEP_WARMUP_HELD_BACK: frozenset[str] = frozenset()


def _with_warmup(window: Any, history: pd.DataFrame | None = None, required_bars: int = 0) -> pd.DataFrame:
    """Train bars + test bars, so the strategy has indicator context in the test window.

    The engine is told (via ``trade_window_start``) to evaluate only from the
    test start, so the train bars never contribute signals, trades or equity
    points — they are context, exactly as the live scanner sees history before
    today's bar. Without this every fold was ~10 daily bars and no strategy
    could ever warm up, so the gate recorded 0 trades in 1.2M runs.

    With ``history`` and a ``required_bars`` the train window does not hold, the warm-up is
    every bar of ``history`` before the train window's end instead (never an embargo or test
    bar, so nothing from the test window or after it leaks in). Otherwise it is the train
    window, as before.
    """

    train_df = getattr(window, "train_df", None)
    test_df = window.test_df
    if history is not None and required_bars > (0 if train_df is None else len(train_df)):
        train_df = _bars_before(history, window.train_end)
    if train_df is None or len(train_df) == 0:
        return test_df
    return pd.concat([train_df, test_df], ignore_index=True)


def _bars_before(history: pd.DataFrame, end: Any) -> pd.DataFrame:
    """The bars of ``history`` strictly before ``end``, with UTC timestamps, as the splitter
    gives its train and test frames."""

    stamps = pd.to_datetime(history["timestamp"], utc=True)
    frame = history.assign(timestamp=stamps).sort_values("timestamp")
    return frame.loc[frame["timestamp"] < pd.Timestamp(end)]


def _pnl_sumsq(trades: list[dict]) -> float:
    """The sum of the squared per-trade results in $ (a trade without a readable one adds 0)."""

    total = 0.0
    for trade in trades:
        try:
            value = float(trade.get("pnl_usd", 0.0) or 0.0)
        except (AttributeError, TypeError, ValueError):
            continue
        if isfinite(value):
            total += value * value
    return round(total, 4)


def _deep_warmup_bars(timeframe: str, strategy: Any) -> int:
    """The bars a fold's warm-up must hold for ``strategy`` on ``timeframe`` (0: the train
    window as it is, on every timeframe outside ``DEEP_WARMUP_TIMEFRAMES``)."""

    if str(timeframe or "").lower() not in DEEP_WARMUP_TIMEFRAMES:
        return 0
    if str(getattr(strategy, "name", "") or "") in DEEP_WARMUP_HELD_BACK:
        return 0
    try:
        return max(int(getattr(strategy, "required_bars", 0) or 0), 0)
    except (TypeError, ValueError):
        return 0


class BatchBacktestService:
    """Run backtests across a universe and aggregate summary statistics."""

    def __init__(
        self,
        *,
        settings: AppSettings,
        market_data_engine: Any,
        backtest_repository: Any,
        run_log_repository: Any,
    ):
        self.settings = settings
        self.market_data = market_data_engine
        self.backtests = backtest_repository
        self.logs = run_log_repository
        # Per thread: API routes call run() too, and only the scheduled job's own pass
        # (same thread) may bound the short-research budget that follows it.
        self._pass_started = threading.local()

    def run(
        self,
        *,
        symbols: list[str] | None = None,
        timeframes: list[str] | None = None,
        strategy_names: list[str] | None = None,
        provider: str | None = None,
        initial_cash: float = 10000.0,
        limit: int | None = None,
        force_refresh: bool = False,
        walk_forward: bool = True,
        deadline_seconds: float | None = None,
        start_offset: int = 0,
        start_unit: int = 0,
    ) -> BatchBacktestSummary:
        from app.broker.crypto import is_crypto_symbol

        universe = [symbol.upper() for symbol in (symbols or resolve_universe(self.settings, limit=limit))]
        # Rotate the start so successive scheduled runs sweep the whole universe
        # rather than always re-backtesting the same leading symbols. The runner
        # bounds each pass to ``deadline_seconds`` (a full walk-forward pass over
        # the universe overruns the scheduler's hard job cap and would be killed).
        if start_offset and universe:
            offset = start_offset % len(universe)
            universe = universe[offset:] + universe[:offset]
        scan_timeframes = [timeframe.lower() for timeframe in (timeframes or ["1d"])]
        requested = set(strategy_names or [])
        errors: list[str] = []
        results: list[dict[str, Any]] = []
        tripwires: list[str] = []
        run_count = 0
        started_at = time.monotonic()
        self._pass_started.value = started_at
        symbols_covered = 0
        truncated = False
        # Resume inside the first symbol: one symbol's intraday sweep (strategies x
        # variants) can exceed a pass's deadline, and advancing by whole symbols
        # would then never reach its later strategies.
        skip_units = max(int(start_unit or 0), 0)
        resume_unit = 0
        stopped_mid_symbol = False
        # Research only (app/backtesting/intraday_short_research.py); None while it is off.
        short_tally: dict[str, float] | None = None

        for symbol in universe:
            if (
                deadline_seconds is not None
                and deadline_seconds > 0
                and (time.monotonic() - started_at) >= deadline_seconds
            ):
                truncated = True
                errors.append("backtest_deadline_exceeded")
                break
            # Count the symbol as covered as soon as it is attempted so the
            # rotation cursor always advances past a slow or failing symbol.
            symbols_covered += 1
            unit = 0
            for timeframe in scan_timeframes:
                specs = list(strategy_specs_for(self.settings, timeframe=timeframe, requested=requested))
                if unit + len(specs) <= skip_units:
                    unit += len(specs)
                    continue
                minute_bars = is_minute_bar(timeframe)
                if (
                    minute_bars
                    and deadline_seconds is not None
                    and deadline_seconds > 0
                    and (time.monotonic() - started_at) >= deadline_seconds
                ):
                    # Stop before the long minute-bar fetch, not after it: no spec could use it.
                    resume_unit, stopped_mid_symbol = max(unit, skip_units), True
                    truncated = True
                    errors.append("backtest_deadline_exceeded")
                    break
                fetch = {
                    "timeframe": timeframe,
                    "bars": history_bars_for(timeframe, self.settings),
                    "provider": provider,
                    "force_refresh": force_refresh,
                }
                if minute_bars:
                    # The whole window, refetched every pass and cached nowhere
                    # (MarketDataEngine.get_history): the cache serves any fresh frame of 20+
                    # bars, so a live scan's ~320 bars left these runs 0 folds (2026-10-20).
                    fetch["backtest"] = True
                try:
                    history = self.market_data.get_history(symbol, **fetch)
                except Exception as exc:
                    errors.append(f"{symbol} {timeframe}: {exc}")
                    continue

                engine_config = EngineConfig(
                    initial_cash=initial_cash,
                    risk_per_trade_pct=float(getattr(self.settings, "max_risk_per_trade_pct", 1.0)),
                    bars_per_year=bars_per_year_for(timeframe),
                    # Mirror live: intraday positions are closed before the bell,
                    # and any live stop-width floor applies in the backtest too.
                    flatten_at_session_end=is_intraday(timeframe)
                    and float(getattr(self.settings, "intraday_flatten_minutes_before_close", 0) or 0) > 0,
                    min_stop_session_atr_multiple=float(
                        getattr(self.settings, "min_stop_session_atr_multiple", 0.0) or 0.0
                    ),
                    entry_delay_bars=self._entry_delay_bars() if minute_bars else 0,
                )
                # eToro's own trade fees ($1 a side on a US stock, ~1% a side on crypto) on
                # every row this runner writes, the evidence rows included.
                crypto = is_crypto_symbol(symbol)
                engine_config = replace(
                    engine_config,
                    cost_model=with_etoro_trade_fees(engine_config.cost_model, crypto=crypto),
                )
                engine = BacktestEngine(self.backtests, config=engine_config)
                # Minute-bar paper evidence must also clear Alpaca costs (app/backtesting/venue_costs.py).
                cost_profiles = (
                    {name: replace(engine_config, cost_model=model) for name, model in venue_cost_models().items()}
                    if minute_bars and walk_forward and not crypto
                    else None
                )
                short_research = research_strategies(self.settings, timeframe) if cost_profiles else frozenset()
                if short_research and short_tally is None:
                    short_tally = {"units": 0, "failed": 0, "skipped_deadline": 0, "seconds": 0.0}

                for spec in specs:
                    unit += 1
                    if unit <= skip_units:
                        continue
                    if (
                        deadline_seconds is not None
                        and deadline_seconds > 0
                        and (time.monotonic() - started_at) >= deadline_seconds
                    ):
                        resume_unit, stopped_mid_symbol = unit - 1, True
                        # A single symbol's full strategy sweep can itself exceed
                        # the scheduler's hard job cap, so the top-of-symbol check
                        # alone is not enough — it would be killed mid-symbol and
                        # never advance the cursor. Bail here so the run returns
                        # cleanly; the symbol is already counted and the cursor
                        # moves past it next cycle.
                        truncated = True
                        errors.append("backtest_deadline_exceeded")
                        break
                    run_count += 1
                    strategy = get_strategy(spec.name, **strategy_kwargs_for(self.settings, spec))
                    # Pairs/stat-arb needs its second leg; give it a hedge provider
                    # bound to this engine + timeframe so it can be backtested.
                    if hasattr(strategy, "set_hedge_provider"):
                        strategy.set_hedge_provider(
                            lambda sym, bars, _tf=timeframe, _prov=provider: self.market_data.get_history(
                                sym, timeframe=_tf, bars=bars, provider=_prov
                            )
                        )
                    if cost_profiles:
                        strategy = RecordedSignals(strategy)
                    try:
                        summary = self._run_strategy(
                            engine=engine,
                            symbol=symbol,
                            strategy=strategy,
                            history=history.copy(),
                            timeframe=timeframe,
                            provider=provider,
                            walk_forward=walk_forward,
                            cost_profiles=cost_profiles,
                        )
                    except Exception as exc:
                        errors.append(f"{symbol} {timeframe} {spec.name}: {exc}")
                        continue
                    results.append(summary)
                    if walk_forward and is_intraday(timeframe):
                        self._run_variants(engine_config, symbol, strategy, history, timeframe, provider, summary)
                    triggered, reason = leakage_tripwire_triggered(summary)
                    if triggered:
                        tripwires.append(
                            f"{symbol} {timeframe} {spec.name}: {reason}"
                        )
                    if spec.name in short_research and short_tally is not None:
                        self._run_intraday_short_research(
                            engine_config, cost_profiles, symbol, strategy, history, timeframe, provider,
                            tally=short_tally,
                            late=deadline_seconds is not None
                            and deadline_seconds > 0
                            and (time.monotonic() - started_at) >= deadline_seconds,
                        )
                if truncated:
                    break
            skip_units = 0
            if truncated:
                break

        aggregate = self._aggregate_metrics(results)
        summary = BatchBacktestSummary(
            generated_at=utc_now().isoformat(),
            symbols_evaluated=symbols_covered,
            strategy_runs=run_count,
            timeframe=",".join(scan_timeframes),
            provider=provider or self.settings.primary_market_data_provider,
            results=sorted(results, key=lambda item: item.get("annualized_return_pct", 0.0), reverse=True),
            aggregate_metrics=aggregate,
            audit_rankings=self._audit_rankings(results, errors + tripwires),
            errors=errors + tripwires,
            resume_unit=resume_unit,
            stopped_mid_symbol=stopped_mid_symbol,
        )
        run_log: dict[str, Any] = {}
        if short_tally is not None:
            short_tally["seconds"] = round(short_tally["seconds"], 2)
            run_log["intraday_short_research"] = short_tally
            logger.info(
                "intraday_short_research units=%d failed=%d skipped_deadline=%d seconds=%.2f pass_seconds=%.1f",
                short_tally["units"], short_tally["failed"], short_tally["skipped_deadline"],
                short_tally["seconds"], time.monotonic() - started_at,
            )
        self.logs.log(
            "batch_backtest_run",
            {
                "universe": len(universe),
                "symbols_covered": symbols_covered,
                "start_offset": start_offset,
                "start_unit": start_unit,
                "resume_unit": resume_unit,
                "stopped_mid_symbol": stopped_mid_symbol,
                "truncated": truncated,
                "timeframes": scan_timeframes,
                "strategy_runs": run_count,
                "results": len(results),
                "errors": len(errors),
                "tripwires": len(tripwires),
                "walk_forward": walk_forward,
                **run_log,
            },
        )
        return summary

    def run_short_research(self, runtime_state: Any) -> dict[str, Any] | None:
        """Research only: one bounded short walk-forward pass (app/backtesting/short_research.py).

        The scheduled backtest job calls this after its long pass and cursor save, on the
        same thread, so the budget counts from that pass's start. Never raises: short
        research must never fail, delay or replace the long evidence job.
        """

        started = getattr(self._pass_started, "value", None)
        self._pass_started.value = None
        try:
            from app.backtesting.short_research import run_short_pass

            return run_short_pass(self, runtime_state, pass_started=started)
        except Exception as exc:  # noqa: BLE001 - research never breaks the long job
            with contextlib.suppress(Exception):
                self.logs.log("backtest_short_research_failed", {"error": f"{type(exc).__name__}: {exc}"[:300]})
            return None

    def _run_strategy(
        self,
        *,
        engine: BacktestEngine,
        symbol: str,
        strategy: Any,
        history: Any,
        timeframe: str,
        provider: str | None,
        walk_forward: bool,
        persist: bool = True,
        oos_suffix: str = ":walk_forward_oos",
        row_name: str | None = None,
        cost_profiles: dict[str, EngineConfig] | None = None,
    ) -> dict[str, Any]:
        """Run a single strategy either in-sample or via walk-forward folds.

        ``oos_suffix`` / ``row_name`` relabel the persisted OOS row; only short research
        sets them, so its rows never match a long evidence lookup. ``cost_profiles`` re-runs
        the same folds and holdout under each config and keeps their pooled numbers in the
        row's ``COST_PROFILES_FIELD``; every other metric stays the eToro-priced run's.
        """

        file_path = f"{provider or self.settings.primary_market_data_provider}:{timeframe}:{symbol}"

        if not walk_forward:
            result = engine.run(
                symbol=symbol,
                strategy=strategy,
                data=history,
                file_path=file_path,
            )
            return {
                "symbol": result.symbol,
                "strategy_name": result.strategy_name,
                "timeframe": timeframe,
                "provider": provider or self.settings.primary_market_data_provider,
                "out_of_sample": False,
                **result.metrics,
            }

        splitter = splitter_for(timeframe, self.settings)
        per_fold_trades: list[list[dict]] = []
        per_fold_metrics: list[dict] = []
        # Folds run through a repo-less engine, like the holdout: each fold used
        # to be persisted as its own row (~37 per run, every 30 min), which grew
        # the table to 1.4M rows, slowed every lookup, and made the
        # expectancy baseline average ~10-bar fold slices instead of the real
        # OOS aggregate. Only the aggregate walk_forward_oos row is persisted.
        fold_engine = BacktestEngine(config=engine.config)
        warmup_bars = _deep_warmup_bars(timeframe, strategy)
        for window in splitter.split(history):
            # Feed the train bars as indicator warm-up but evaluate only the
            # test window: a 14-day fold alone (~10 daily bars) is below every
            # strategy's warm-up, which is why 1.2M fold runs produced 0 trades.
            # A daily strategy needing more bars than the train window gets the earlier ones too.
            fold_result = fold_engine.run(
                symbol=symbol,
                strategy=strategy,
                data=_with_warmup(window, history, warmup_bars),
                file_path=f"{file_path}:fold:{window.test_start.isoformat()}",
                trade_window_start=window.test_start,
            )
            per_fold_trades.append(fold_result.trades)
            per_fold_metrics.append(fold_result.metrics)

        # Return and drawdown are aggregated over the concatenated OOS window
        # (compounded fold equity curve), not per fold -- see
        # aggregate_out_of_sample. This makes max_drawdown_pct reflect a
        # multi-fold drawdown that a per-fold maximum would hide.
        aggregated = aggregate_out_of_sample(
            per_fold_trades,
            per_fold_metrics,
            test_days=splitter.test_days,
        )
        metrics = aggregated["metrics"]
        metrics["out_of_sample"] = True
        metrics["fold_count"] = int(metrics.get("fold_count", 0) or 0)
        # Display only (2026-12-07, app/performance/strategy_review.py): with the count and the
        # mean above, the sum of the squared trade results gives the pooled standard error of
        # a key's expectancy. No gate, verdict or score reads it.
        metrics["pnl_sumsq_usd"] = _pnl_sumsq(aggregated["merged_trades"])

        # Surface cost drag: the per-fold metrics carry cost_drag_pct/total_cost_usd
        # from the engine, but aggregate_out_of_sample rebuilds metrics from trades
        # and drops them. Average them back in so the gate sees friction.
        fold_cost_drags = [float(m.get("cost_drag_pct", 0.0) or 0.0) for m in per_fold_metrics]
        if fold_cost_drags:
            metrics["cost_drag_pct"] = round(sum(fold_cost_drags) / len(fold_cost_drags), 6)
            metrics["total_cost_usd"] = round(
                sum(float(m.get("total_cost_usd", 0.0) or 0.0) for m in per_fold_metrics), 4
            )

        # Evaluate the sealed holdout (the permanent last-N-days window that no
        # fold ever trained or tested on). This is the honest final check the
        # brief mandates; its result gates promotion in _promotion_hint.
        metrics.update(
            self._evaluate_holdout(engine, symbol, strategy, history, splitter, file_path, warmup_bars=warmup_bars)
        )
        skip = _minute_row_skip(timeframe, history, metrics["fold_count"]) if persist else None
        if cost_profiles and metrics["fold_count"] and not skip:
            try:
                metrics[COST_PROFILES_FIELD] = {
                    name: profile_metrics(
                        self._run_strategy(
                            engine=BacktestEngine(config=config),
                            symbol=symbol,
                            strategy=strategy,
                            history=history.copy(),
                            timeframe=timeframe,
                            provider=provider,
                            walk_forward=True,
                            persist=False,
                        )
                    )
                    for name, config in cost_profiles.items()
                }
            except Exception as exc:  # noqa: BLE001 - the eToro row stands; paper then fails closed
                if self.logs is not None:
                    self.logs.log(
                        "backtest_cost_profiles_failed",
                        {"symbol": symbol.upper(), "strategy_name": row_name or strategy.name,
                         "timeframe": timeframe, "error": f"{type(exc).__name__}: {exc}"[:300]},
                    )

        completed_at = utc_now().isoformat()
        if skip:
            if self.logs is not None:
                self.logs.log(
                    "backtest_oos_row_skipped",
                    {
                        "symbol": symbol.upper(),
                        "strategy_name": row_name or strategy.name,
                        "timeframe": timeframe,
                        "bars": len(history),
                        "folds": metrics["fold_count"],
                        "reason": skip,
                    },
                )
        elif persist and self.backtests is not None:
            self.backtests.create(
                backtest_id=generate_id("bt"),
                symbol=symbol.upper(),
                strategy_name=row_name or strategy.name,
                file_path=f"{file_path}{oos_suffix}",
                started_at=completed_at,
                completed_at=completed_at,
                metrics=metrics,
                trades=aggregated["merged_trades"],
            )
        return {
            "symbol": symbol.upper(),
            "strategy_name": row_name or strategy.name,
            "timeframe": timeframe,
            "provider": provider or self.settings.primary_market_data_provider,
            "out_of_sample": True,
            "fold_count": aggregated["metrics"].get("fold_count", 0),
            **metrics,
        }

    def _run_intraday_short_research(
        self,
        base_config: EngineConfig,
        cost_profiles: dict[str, EngineConfig],
        symbol: str,
        strategy: Any,
        history: Any,
        timeframe: str,
        provider: str | None,
        *,
        tally: dict[str, float],
        late: bool,
    ) -> None:
        """Research only (app/backtesting/intraday_short_research.py): the long unit's folds,
        holdout, flatten and costs once more with shorts opened instead of longs. One relabelled
        row that no gate, verdict or lookup matches. Never raises, and never starts once the
        pass's deadline has passed (``late``): its row then waits for the next rotation."""

        if late:
            tally["skipped_deadline"] += 1
            return
        began = time.monotonic()
        try:
            self._run_strategy(
                engine=BacktestEngine(config=replace(base_config, short_entries=True)),
                symbol=symbol,
                strategy=strategy,
                history=history.copy(),
                timeframe=timeframe,
                provider=provider,
                walk_forward=True,
                oos_suffix=RESEARCH_OOS_SUFFIX,
                row_name=f"{strategy.name}{RESEARCH_NAME_SUFFIX}",
                cost_profiles={
                    name: replace(config, short_entries=True) for name, config in cost_profiles.items()
                },
            )
            tally["units"] += 1
        except Exception as exc:  # noqa: BLE001 - research never breaks the gate refresh
            tally["failed"] += 1
            with contextlib.suppress(Exception):
                self.logs.log(
                    "backtest_intraday_short_research_failed",
                    {"symbol": symbol.upper(), "strategy_name": strategy.name, "timeframe": timeframe,
                     "error": f"{type(exc).__name__}: {exc}"[:300]},
                )
        tally["seconds"] += time.monotonic() - began

    def _run_variants(
        self,
        base_config: EngineConfig,
        symbol: str,
        strategy: Any,
        history: Any,
        timeframe: str,
        provider: str | None,
        baseline: dict[str, Any],
    ) -> None:
        """Score intraday variants (overnight holds, stop-width floors) on the same
        folds. Logged to run_logs only: a persisted OOS row would be picked up by
        get_latest_summary as the strategy's backtest and could gate live trading."""

        for name, overrides in intraday_variants(self.settings):
            try:
                variant = self._run_strategy(
                    engine=BacktestEngine(config=replace(base_config, **overrides)),
                    symbol=symbol,
                    strategy=strategy,
                    history=history.copy(),
                    timeframe=timeframe,
                    provider=provider,
                    walk_forward=True,
                    persist=False,
                )
            except Exception as exc:  # noqa: BLE001 - a variant failure never breaks the gate refresh
                self.logs.log("backtest_variant_failed", {"symbol": symbol, "variant": name, "error": str(exc)})
                continue
            keys = ("number_of_trades", "win_rate", "profit_factor", "expectancy_usd", "total_return_pct",
                    "max_drawdown_pct", "fold_count", "holdout_trades", "holdout_expectancy_usd")
            self.logs.log(
                "backtest_variant_result",
                {
                    "symbol": symbol.upper(),
                    "strategy_name": strategy.name,
                    "timeframe": timeframe,
                    "variant": name,
                    "variant_metrics": {key: variant.get(key) for key in keys},
                    "baseline_metrics": {key: baseline.get(key) for key in keys},
                },
            )

    @staticmethod
    def _fold_frame_with_warmup(window: Any) -> Any:
        return _with_warmup(window)

    def _entry_delay_bars(self) -> int:
        return max(int(getattr(self.settings, "walk_forward_intraday_entry_delay_bars", 1) or 0), 0)

    def _evaluate_holdout(
        self,
        engine: BacktestEngine,
        symbol: str,
        strategy: Any,
        history: Any,
        splitter: WalkForwardSplitter,
        file_path: str,
        *,
        warmup_bars: int = 0,
    ) -> dict[str, Any]:
        """Score the sealed holdout window. Runs through a repo-less engine so the
        holdout result is surfaced in the OOS metrics but never persisted as its
        own backtest row (which could pollute the gate's latest-summary lookup).
        ``warmup_bars`` deepens its warm-up as the folds' (``_with_warmup``)."""

        try:
            window = splitter.holdout_window(history)
        except Exception:
            window = None
        if window is None:
            return {"holdout_evaluated": False}
        try:
            holdout_engine = BacktestEngine(config=engine.config)
            result = holdout_engine.run(
                symbol=symbol,
                strategy=strategy,
                data=_with_warmup(window, history, warmup_bars),
                file_path=f"{file_path}:holdout",
                trade_window_start=window.test_start,
            )
        except Exception:
            return {"holdout_evaluated": False}
        m = result.metrics
        return {
            "holdout_evaluated": True,
            "holdout_return_pct": round(float(m.get("total_return_pct", 0.0) or 0.0), 4),
            "holdout_max_drawdown_pct": round(float(m.get("max_drawdown_pct", 0.0) or 0.0), 4),
            "holdout_trades": int(m.get("number_of_trades", 0) or 0),
            "holdout_expectancy_usd": round(float(m.get("expectancy_usd", 0.0) or 0.0), 4),
        }

    @staticmethod
    def _aggregate_metrics(results: list[dict[str, Any]]) -> dict[str, float]:
        if not results:
            return {}
        total = len(results)
        profitable = [item for item in results if float(item.get("total_return_pct", 0.0) or 0.0) > 0]
        avg = lambda key: round(sum(float(item.get(key, 0.0) or 0.0) for item in results) / total, 4)
        return {
            "profitable_run_pct": round((len(profitable) / total) * 100.0, 2),
            "average_total_return_pct": avg("total_return_pct"),
            "average_annualized_return_pct": avg("annualized_return_pct"),
            "average_profit_factor": avg("profit_factor"),
            "average_win_rate": avg("win_rate"),
            "average_max_drawdown_pct": avg("max_drawdown_pct"),
        }

    @staticmethod
    def _audit_rankings(results: list[dict[str, Any]], errors: list[str]) -> list[dict[str, Any]]:
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for item in results:
            key = (str(item.get("strategy_name") or ""), str(item.get("timeframe") or ""))
            grouped.setdefault(key, []).append(item)

        rankings: list[dict[str, Any]] = []
        for (strategy_name, timeframe), items in grouped.items():
            if not strategy_name:
                continue
            total_trades = sum(int(item.get("number_of_trades", 0) or 0) for item in items)
            leakage_warnings = [
                error
                for error in errors
                if strategy_name in error and ("leakage" in error.lower() or "tripwire" in error.lower())
            ]
            avg_expectancy = _avg(items, "expectancy_usd")
            avg_profit_factor = _avg(items, "profit_factor", cap=99.0)
            avg_sharpe = _avg(items, "sharpe_like")
            avg_drawdown = _avg(items, "max_drawdown_pct")
            avg_cost_drag = _avg(items, "cost_drag_pct")
            profitable_run_pct = _profitable_run_pct(items)
            holdout_items = [item for item in items if item.get("holdout_evaluated")]
            holdout_evaluated = bool(holdout_items)
            avg_holdout_return = _avg(holdout_items, "holdout_return_pct") if holdout_items else 0.0
            score = (
                (avg_sharpe * 25.0)
                + (avg_profit_factor * 10.0)
                + (avg_expectancy * 0.1)
                + (profitable_run_pct * 0.15)
                + (min(total_trades, 200) * 0.05)
                - (avg_drawdown * 1.5)
                - (avg_cost_drag * 2.0)
                - (len(leakage_warnings) * 25.0)
            )
            rankings.append(
                {
                    "strategy_name": strategy_name,
                    "timeframe": timeframe,
                    "runs": len(items),
                    "total_trades": total_trades,
                    "average_expectancy_usd": round(avg_expectancy, 4),
                    "average_profit_factor": round(avg_profit_factor, 4),
                    "average_sharpe_like": round(avg_sharpe, 4),
                    "average_max_drawdown_pct": round(avg_drawdown, 4),
                    "average_cost_drag_pct": round(avg_cost_drag, 6),
                    "profitable_run_pct": round(profitable_run_pct, 2),
                    "holdout_evaluated": holdout_evaluated,
                    "average_holdout_return_pct": round(avg_holdout_return, 4),
                    "leakage_warning_count": len(leakage_warnings),
                    "risk_adjusted_rank_score": round(score, 4),
                    "promotion_hint": _promotion_hint(
                        total_trades=total_trades,
                        expectancy=avg_expectancy,
                        profit_factor=avg_profit_factor,
                        drawdown=avg_drawdown,
                        leakage_warning_count=len(leakage_warnings),
                        holdout_evaluated=holdout_evaluated,
                        holdout_return_pct=avg_holdout_return,
                    ),
                }
            )
        return sorted(rankings, key=lambda item: item["risk_adjusted_rank_score"], reverse=True)


__all__ = ["BatchBacktestService"]

# One 7-day fold is a single week, not a walk-forward; the full minute-bar window fits ~14.
MIN_MINUTE_BAR_FOLDS = 2


def _minute_row_skip(timeframe: str, history: Any, folds: int) -> str | None:
    """Why a 1m/5m/10m/15m OOS row must not be written (None: write it). The row replaces the
    symbol's last one in the pooled verdict, so it must stand for the full plan: a frame from a
    fallback provider (yfinance serves 30-60 days) would be saved under the requested
    provider's path, and fewer than ``MIN_MINUTE_BAR_FOLDS`` folds is a data gap, not evidence."""

    if not is_minute_bar(timeframe):
        return None
    if bool((getattr(history, "attrs", None) or {}).get("used_fallback")):
        return "fallback_provider"
    if folds < MIN_MINUTE_BAR_FOLDS:
        return "too_few_folds"
    return None


def _avg(items: list[dict[str, Any]], key: str, *, cap: float | None = None) -> float:
    if not items:
        return 0.0
    values = []
    for item in items:
        try:
            value = float(item.get(key, 0.0) or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        if not isfinite(value):
            value = cap if cap is not None else 0.0
        if cap is not None:
            value = min(value, cap)
        values.append(value)
    return sum(values) / len(values)


def _profitable_run_pct(items: list[dict[str, Any]]) -> float:
    if not items:
        return 0.0
    profitable = [item for item in items if float(item.get("total_return_pct", 0.0) or 0.0) > 0.0]
    return (len(profitable) / len(items)) * 100.0


def _promotion_hint(
    *,
    total_trades: int,
    expectancy: float,
    profit_factor: float,
    drawdown: float,
    leakage_warning_count: int,
    holdout_evaluated: bool = False,
    holdout_return_pct: float = 0.0,
) -> str:
    if leakage_warning_count:
        return "blocked_leakage_warning"
    # The sealed holdout is the final honest test: a strategy that lost money on
    # the window nothing ever trained or tested on is not a paper candidate,
    # however good its walk-forward folds looked.
    if holdout_evaluated and holdout_return_pct < 0.0:
        return "blocked_holdout_negative"
    if total_trades >= 100 and expectancy > 0.0 and profit_factor >= 1.15 and drawdown <= 12.0:
        return "paper_candidate"
    return "research_only"
