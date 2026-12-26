"""Paper-only unattended approval and execution policy."""

from __future__ import annotations

from collections import Counter
from contextlib import suppress
from typing import Any

from app.automation.reliability import (
    AUTO_TIER_STRATEGY_QUALIFIED,
    auto_approval_tier_blockers,
    proposal_quality_label,
)
from app.broker import crypto as crypto_symbols
from app.models.approval import ApprovalDecisionRequest
from app.models.execution import ExecutionStatus
from app.screener.profiles import effective_auto_execution_min_score
from app.universe import resolve_universe
from app.utils.time import utc_now

AUTO_TRADING_ANNOUNCED_KEY = "paper_auto:auto_trading_started_at"


class PaperAutoTradingService:
    """Auto-approve and execute only fully validated Alpaca paper candidates."""

    def __init__(
        self,
        *,
        settings: Any,
        proposal_service: Any,
        execution_coordinator: Any,
        automation: Any,
        reconciliation: Any,
        safety_state: Any,
        executions: Any,
        run_logs: Any,
        notifier: Any,
        alpaca_client: Any | None,
        strategy_governance: Any | None = None,
        institutional_governance: Any | None = None,
        paper_trading_service: Any | None = None,
        runtime_state: Any | None = None,
    ):
        self.settings = settings
        self.runtime_state = runtime_state
        self.proposals = proposal_service
        self.execution = execution_coordinator
        self.automation = automation
        self.reconciliation = reconciliation
        self.safety = safety_state
        self.executions = executions
        self.logs = run_logs
        self.notifier = notifier
        self.alpaca = alpaca_client
        self.strategy_governance = strategy_governance
        self.institutional_governance = institutional_governance
        self.paper_trading = paper_trading_service

    def candidate_blockers(self, candidate: Any) -> list[str]:
        blockers = list(self.automation.execution_blockers())
        metadata = dict(getattr(candidate, "metadata", {}) or {})
        from app.risk.short_side import is_short_candidate, paper_shorts_enabled

        symbol = str(getattr(candidate, "symbol", "") or "").upper()
        strategy = str(getattr(candidate, "strategy_name", "") or "")
        shorts = paper_shorts_enabled(self.settings)  # paper shorts (2026-11-16)
        quality = proposal_quality_label(candidate, allow_short=shorts)
        paper_exploration = self._paper_exploration_strategy_approved(strategy)
        paper_near_miss = (
            paper_exploration
            and bool(getattr(self.settings, "paper_near_miss_promotion_enabled", False))
            and str(metadata.get("signal_classification") or "").lower() == "paper_near_miss"
            and str(metadata.get("source") or "").lower() == "paper_near_miss"
        )
        if self.settings.execution_mode != "paper" or bool(self.settings.enable_real_trading):
            blockers.append("paper_only_policy")
        if not str(getattr(self.settings, "alpaca_expected_account_number", "") or "").strip():
            blockers.append("alpaca_expected_account_not_configured")
        if not bool(getattr(self.settings, "paper_auto_approve_proposals", False)):
            blockers.append("paper_auto_approve_disabled")
        if not bool(getattr(self.settings, "auto_execution_worker_enabled", False)):
            blockers.append("auto_execution_worker_disabled")
        operation_mode = str(getattr(self.settings, "paper_auto_operation_mode", "shadow"))
        if operation_mode != "unattended":
            blockers.append(f"paper_auto_operation_mode_{operation_mode}")
        if (
            operation_mode == "unattended"
            and self.institutional_governance is not None
            and not self.institutional_governance.readiness()["ready"]
            and not paper_exploration
        ):
            blockers.append("institutional_rollout_not_ready")
        if not self.reconciliation.account_verified():
            blockers.append("alpaca_account_not_verified")
        regular_hours_required = bool(getattr(self.settings, "auto_execution_regular_hours_only", True))
        if paper_exploration:
            regular_hours_required = bool(getattr(self.settings, "paper_exploration_require_regular_hours", True))
        # Crypto trades 24/7, so it is exempt from the regular-hours gate (and
        # only that gate). Every other hard gate still applies to crypto.
        is_crypto = (
            bool(getattr(self.settings, "crypto_trading_enabled", False))
            and bool(getattr(self.settings, "crypto_regular_hours_exempt", True))
            and crypto_symbols.is_crypto_symbol(symbol)
        )
        if regular_hours_required and not is_crypto and (
            self.alpaca is None or not self.alpaca.is_regular_market_open()
        ):
            blockers.append("outside_regular_market_hours")
        if not bool(getattr(candidate, "execution_ready", False)):
            blockers.append("candidate_not_execution_ready")
        if not bool(metadata.get("alert_eligible", False)):
            blockers.append("candidate_not_alert_eligible")
        backtest_required = True
        if paper_exploration:
            backtest_required = bool(getattr(self.settings, "paper_exploration_require_backtest_validated", False))
        if backtest_required and not bool(metadata.get("backtest_validated", False)):
            blockers.append("candidate_not_backtest_validated")
        minimum_score = effective_auto_execution_min_score(self.settings)
        if paper_near_miss:
            minimum_score -= float(getattr(self.settings, "paper_near_miss_max_score_gap", 5.0) or 0.0)
        if float(getattr(candidate, "score", 0.0) or 0.0) < minimum_score:
            blockers.append("candidate_score_below_auto_threshold")
        if symbol not in resolve_universe(self.settings):
            blockers.append("symbol_not_in_execution_universe")
        if self.alpaca is None or not hasattr(self.alpaca, "is_supported_equity"):
            blockers.append("alpaca_asset_check_unavailable")
        else:
            try:
                if not self.alpaca.is_supported_equity(symbol):
                    blockers.append("symbol_not_supported_by_alpaca")
            except Exception:
                blockers.append("alpaca_asset_check_failed")
        if self.safety.is_blacklisted(symbol):
            blockers.append("symbol_blacklisted")
        if strategy and not self.safety.strategy_active(strategy):
            blockers.append("strategy_inactive")
        if (
            strategy
            and self.strategy_governance is not None
            and not self.strategy_governance.strategy_production_approved(strategy)
            and not paper_exploration
        ):
            blockers.append("strategy_not_production_approved")
        if is_short_candidate(candidate) and not shorts:
            blockers.append("short_entries_disabled")
        if is_short_candidate(candidate) and crypto_symbols.is_crypto_symbol(symbol):
            blockers.append("short_equities_only")
        if getattr(candidate, "stop_loss", None) is None or getattr(candidate, "take_profit", None) is None:
            blockers.append("bracket_prices_missing")
        blockers.extend(
            auto_approval_tier_blockers(
                settings=self.settings,
                candidate=candidate,
                lifecycles=self._paper_lifecycles(),
            )
        )
        if (
            str(getattr(self.settings, "paper_auto_approval_tier", "") or "").lower()
            == AUTO_TIER_STRATEGY_QUALIFIED
            and strategy
            and self.strategy_governance is not None
            and not self.strategy_governance.strategy_production_approved(strategy)
        ):
            blockers.append("strategy_not_qualified_for_tier3_auto")
        if quality == "not_tradeable":
            blockers.append("proposal_quality_not_tradeable")
        return sorted(set(blockers))

    def candidate_proposal_blockers(self, candidate: Any, *, paper_only: Any = None) -> list[str]:
        """Return persistent safety blocks that apply before proposal creation.

        ``paper_only`` is the auto-propose pass's ``PaperOnlyPass`` (app/workflow/paper_only.py:
        the verdicts and its guards' records read once a pass); without one, a fresh one."""

        symbol = str(getattr(candidate, "symbol", "") or "").upper()
        strategy = str(getattr(candidate, "strategy_name", "") or "")
        blockers: list[str] = []
        if self.safety.is_blacklisted(symbol):
            blockers.append("symbol_blacklisted")
        if strategy and not self.safety.strategy_active(strategy):
            blockers.append("strategy_inactive")
        if (
            strategy
            and self.strategy_governance is not None
            and not self.strategy_governance.strategy_production_approved(strategy)
            and not self._paper_exploration_strategy_approved(strategy)
        ):
            blockers.append("strategy_not_production_approved")
        # Phase 2: only strategies with pooled out-of-sample evidence create
        # proposals (when enabled); the rest stay scanned/tracked as shadow signals.
        # In paper, a minute-bar strategy must also clear Alpaca and stress costs (2026-10-20);
        # that only tightens: fee-band trades never run on this account. Crypto rows carry no
        # venue profiles, so crypto keeps the fee-inclusive verdict alone. Option B (2026-10-21):
        # paper also admits pooled OOS evidence whose holdout fails, as a paper-only entry.
        from app.performance.strategy_evidence import evidence_blocker
        from app.workflow.paper_only import PaperOnlyPass

        paper_only = PaperOnlyPass(self) if paper_only is None else paper_only
        paper = (
            str(getattr(self.settings, "execution_mode", "")) == "paper"
            and not bool(getattr(self.settings, "enable_real_trading", False))
            and not crypto_symbols.is_crypto_symbol(symbol)
        )
        shorts = getattr(paper_only, "shorts", None)  # paper shorts (2026-11-16): own verdict
        short = shorts is not None and shorts.applies(candidate)
        if short:
            evidence = shorts.evidence(candidate)
        else:
            evidence = evidence_blocker(
                self.settings,
                paper_only.state,  # the verdicts as the pass read them
                strategy=strategy,
                timeframe=getattr(candidate, "timeframe", None),
                paper=paper,
            )
        if (strategy or short) and evidence:  # a short without a verdict is refused, named or not
            blockers.append(evidence)
        elif strategy and not blockers:  # option B (2026-10-21): paper-only stands aside for eToro
            blockers.extend(paper_only.blockers(candidate))
        # Phase 1 (2026-11-10): refused only for its evidence, it may be a paper-only exploration
        # entry on the lane's own rules (app/workflow/exploration.py); None: the lane does not apply.
        lane = getattr(paper_only, "exploration_blockers", None)
        try:
            verdict = lane(candidate, blockers) if strategy and evidence and lane else None
        except Exception:  # noqa: BLE001 - the lane fails closed: the gate's own refusal stands
            verdict = None
        return blockers if verdict is None else verdict

    def _paper_exploration_strategy_approved(self, strategy: str) -> bool:
        if not strategy or self.strategy_governance is None:
            return False
        if not bool(getattr(self.settings, "paper_scanner_exploration_enabled", False)):
            return False
        if not bool(getattr(self.settings, "paper_scanner_bypass_production_approval", False)):
            return False
        if self.settings.execution_mode != "paper" or bool(self.settings.enable_real_trading):
            return False
        if not self._paper_exploration_strategy_allowed(strategy):
            return False
        checker = getattr(self.strategy_governance, "strategy_paper_exploration_approved", None)
        if checker is None:
            return False
        return bool(checker(strategy))

    def _paper_exploration_strategy_allowed(self, strategy: str) -> bool:
        allowed = {
            str(item).strip().lower()
            for item in (getattr(self.settings, "paper_scanner_allowed_strategies", []) or [])
            if str(item).strip()
        }
        return "all" in allowed or strategy.strip().lower() in allowed

    def approve_enqueue_execute(
        self, proposal: Any, candidate: Any, *, funnel: Counter[str] | None = None
    ) -> Any | None:
        from app.performance.paper_only import is_exploration, is_paper_only
        from app.risk.short_side import metadata_is_short

        blockers = self.candidate_blockers(candidate)
        metadata = getattr(getattr(proposal, "order", None), "metadata", None)
        # An exploration entry (either side) was admitted past the lane's EXECUTION_BYPASS; a verdict
        # paper short past the long-only SHORT_EXECUTION_BYPASS (app/workflow/paper_shorts.py).
        if is_exploration(metadata):
            from app.workflow.exploration import EXECUTION_BYPASS  # what the lane admitted it past

            blockers = [blocker for blocker in blockers if blocker not in EXECUTION_BYPASS]
        elif is_paper_only(metadata) and metadata_is_short(metadata):
            from app.workflow.paper_shorts import SHORT_EXECUTION_BYPASS

            blockers = [blocker for blocker in blockers if blocker not in SHORT_EXECUTION_BYPASS]
        if blockers:
            self.logs.log(
                "paper_auto_candidate_blocked",
                {"proposal_id": proposal.id, "symbol": proposal.order.symbol, "blockers": blockers},
            )
            if funnel is not None:
                funnel["exec_blocked_candidates"] += 1
                funnel.update(f"exec_blocked:{blocker}" for blocker in blockers)
            return None
        if funnel is not None:
            funnel["executed"] += 1
        from app.performance.paper_only import AUTO_REVIEWER  # "paper_auto"

        approved = self.proposals.approve_proposal(
            proposal.id,
            ApprovalDecisionRequest(reviewer=AUTO_REVIEWER, notes="Paper-only auto-approved by safety policy"),
        )
        queued = self.execution.enqueue_approved_proposal(approved.id)
        processed = self.execution.process_queue_item(queued.id)
        self.logs.log(
            "paper_auto_execution_processed",
            {
                "proposal_id": approved.id,
                "queue_id": processed.id,
                "symbol": processed.symbol,
                "status": processed.status,
                "reason": processed.validation_reason,
            },
        )
        self._announce_auto_trading_started(processed)
        from app.broker.etoro_live_trial import paper_only_note
        from app.performance.paper_only import is_paper_only

        paper_only = is_paper_only(getattr(getattr(approved, "order", None), "metadata", None))
        self.notifier.send_text(
            "\n".join(
                [
                    "Paper auto execution",
                    *([f"Paper-only ({paper_only_note(self.settings)})"] if paper_only else []),
                    f"Symbol: {processed.symbol}",
                    f"Proposal: {approved.id}",
                    f"Queue: {processed.id}",
                    f"Status: {processed.status}",
                    f"Reason: {processed.validation_reason or 'ready'}",
                ]
            )
        )
        return processed

    def _announce_auto_trading_started(self, processed: Any) -> bool:
        """Send a distinct one-time alert the first time an unattended auto order
        is placed, so the operator knows exactly when hands-off trading begins.

        Persisted via runtime_state so it fires once, not on every order or
        restart. Returns True if the announcement was sent.
        """

        if self.runtime_state is None:
            return False
        if str(getattr(self.settings, "paper_auto_operation_mode", "shadow")) != "unattended":
            return False
        try:
            if self.runtime_state.get(AUTO_TRADING_ANNOUNCED_KEY):
                return False
            self.runtime_state.set(AUTO_TRADING_ANNOUNCED_KEY, utc_now().isoformat())
        except Exception:  # noqa: BLE001 - a state hiccup must not break execution
            return False
        self.logs.log("paper_auto_trading_started", {"symbol": processed.symbol, "queue_id": processed.id})
        self.notifier.send_text(
            "\n".join(
                [
                    "\U0001f7e2 Unattended auto-trading is now ACTIVE",
                    "The bot just placed its first automatic order on Alpaca paper.",
                    f"Symbol: {processed.symbol}",
                    f"Queue: {processed.id}",
                    f"Status: {processed.status}",
                ]
            )
        )
        return True

    def _paper_lifecycles(self) -> list[Any] | None:
        if self.paper_trading is None:
            return None
        try:
            return list(self.paper_trading.lifecycles(limit=1000))
        except Exception as exc:  # noqa: BLE001 - lack of evidence must block auto, not crash scans
            if self.logs is not None:
                with suppress(Exception):
                    self.logs.log("paper_lifecycle_evidence_unavailable", {"error": str(exc)[:300]})
            return None

    def process_ready_queue(self) -> list[Any]:
        if not bool(getattr(self.settings, "auto_execution_worker_enabled", False)):
            return []
        if self.automation.execution_blockers():
            return []
        return self.execution.process_ready_queue()

    def refresh_strategy_health(self) -> list[dict[str, Any]]:
        if not bool(getattr(self.settings, "strategy_health_enabled", True)):
            return []
        from app.performance.paper_only import request_is_paper_only

        groups: dict[str, list[float]] = {}
        for execution in self.executions.list(limit=2000):
            strategy = str((execution.request_payload or {}).get("strategy_name") or "")
            if not strategy or strategy == "manual_smoke":
                continue
            # Paper-only trades (option B, 2026-10-21) are left out: health is keyed by strategy
            # name across timeframes, so they must not switch off eToro-copyable entries.
            if request_is_paper_only(execution.request_payload):
                continue
            if not self._is_reconciled_closed_execution(execution):
                continue
            groups.setdefault(strategy, []).append(float(execution.realized_pnl_usd or 0.0))
        results: list[dict[str, Any]] = []
        minimum = max(int(getattr(self.settings, "strategy_health_min_closed_trades", 20)), 1)
        rolling = max(int(getattr(self.settings, "strategy_health_rolling_trades", 30)), minimum)
        for strategy, all_pnls in groups.items():
            pnls = all_pnls[:rolling]
            wins = sum(value for value in pnls if value > 0)
            losses = abs(sum(value for value in pnls if value < 0))
            expectancy = sum(pnls) / len(pnls) if pnls else 0.0
            profit_factor = wins / losses if losses > 0 else wins
            active = len(pnls) < minimum or not (expectancy < 0 and profit_factor < 1.0)
            reason = "" if active else "negative rolling expectancy and profit factor"
            self.safety.upsert_strategy_health(
                strategy_name=strategy,
                active=active,
                closed_trades=len(pnls),
                expectancy_usd=expectancy,
                profit_factor=profit_factor,
                reason=reason,
            )
            results.append(
                {
                    "strategy_name": strategy,
                    "active": active,
                    "closed_trades": len(pnls),
                    "expectancy_usd": expectancy,
                    "profit_factor": profit_factor,
                }
            )
        return results

    @staticmethod
    def _is_reconciled_closed_execution(execution: Any) -> bool:
        if execution.status not in {
            ExecutionStatus.FILLED,
            ExecutionStatus.CANCELED,
            "filled",
            "canceled",
        }:
            return False
        broker_execution = dict((execution.response_payload or {}).get("broker_execution") or {})
        return any(
            str(leg.get("status") or "").lower() == "filled"
            for leg in list(broker_execution.get("legs") or [])
        )
