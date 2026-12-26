"""Alpaca paper account reconciliation and safety checks."""

from __future__ import annotations

import json
import threading
import time
import zlib
from typing import Any

from app.models.execution import ExecutionStatus
from app.models.institutional import (
    BrokerAccountIdentity,
    BrokerCapability,
    BrokerReconciliationResult,
)
from app.risk.short_side import closing_side, partial_leg_exit, signed_pnl
from app.utils.time import utc_now

_LIVE_LEG_STATUSES = {
    "new",
    "accepted",
    "held",
    "pending_new",
    "partially_filled",
    "accepted_for_bidding",
    "calculated",
}


def _leg_is_live(leg: dict[str, Any]) -> bool:
    return str(leg.get("status") or "").lower() in _LIVE_LEG_STATUSES


# Alpaca rejects a close while the shares are already committed to a working
# order ("insufficient qty available for order", code 40310000). That means the
# position is *not* bare: a stop, a limit or an earlier close is live on it.
_QTY_HELD_MARKERS = ("insufficient qty available", "40310000", "held_for_orders")
# The position is already gone (e.g. a concurrent sweep or the old container closed it):
# already flat, not a missing-bracket breaker trip (review 2026-10-05).
_ALREADY_FLAT_MARKERS = ("position not found", "40410000")

# The sweep re-reads every order (up to 500, plus legs) every minute. Writing each one
# back to Postgres unconditionally took ~140 s per run (2026-10-05) and pushed maintenance
# past its 240 s limit. Rows are now written only when the broker state changed, with a
# full rewrite every FULL_WRITE_REFRESH_SECONDS (and after every restart) as a safety net.
# 2026-10-06: that full rewrite itself took ~150 s; after hours maintenance runs every
# ~16 min, so EVERY run did it and timed out (23 times overnight). Now a rolling refresh
# re-writes 1/REFRESH_SLICES of the rows per sweep, and rows in an unknown state (after a
# restart or a refresh eviction) share UNKNOWN_WRITE_BUDGET writes per sweep; a row known
# to have changed is always written.
REFRESH_SLICES = 12
UNKNOWN_WRITE_BUDGET = 150


def _fingerprint(*parts: Any) -> str:
    return json.dumps(parts, sort_keys=True, default=str)


def _closing_side(position: Any) -> str:
    """The order side that reduces ``position`` (sell for a long, buy for a short)."""

    quantity = float(getattr(position, "quantity", 0.0) or 0.0)
    return "buy" if quantity < 0 else "sell"


READ_ERROR_PREFIX = "reconciliation_error:"
"""An issue meaning the broker could not be read at all (every retry raised), not drift seen."""


class AlpacaReconciliationService:
    """Synchronize Alpaca order state and trip the circuit breaker on unsafe drift."""

    FAILURE_COUNT_KEY = "reconciliation:consecutive_failures"
    LAST_RUN_KEY = "reconciliation:last_run_at"
    LAST_STATUS_KEY = "reconciliation:last_status"
    LAST_ISSUES_KEY = "reconciliation:last_issues"
    LAST_ALERT_SIGNATURE_KEY = "reconciliation:last_alert_signature"

    def __init__(
        self,
        *,
        settings: Any,
        alpaca_client: Any | None,
        executions: Any,
        broker_orders: Any,
        broker_positions: Any,
        safety_state: Any,
        runtime_state: Any,
        run_logs: Any,
        automation: Any,
        broker_governance: Any | None = None,
        learning_service: Any | None = None,
        notifier: Any | None = None,
    ):
        self.settings = settings
        self.alpaca = alpaca_client
        self.executions = executions
        self.broker_orders = broker_orders
        self.broker_positions = broker_positions
        self.safety = safety_state
        self.state = runtime_state
        self.logs = run_logs
        self.automation = automation
        self.broker_governance = broker_governance
        self.learning = learning_service
        self.notifier = notifier
        self._written: dict[str, str] = {}  # row key -> fingerprint of what was last written
        self._sweep_no = 0
        self._unknown_budget = UNKNOWN_WRITE_BUDGET
        self._sweep_lock = threading.Lock()  # one sweep at a time (routes, Telegram, recover)

    def reconcile(self) -> dict[str, Any]:
        if self.alpaca is None or not bool(getattr(self.settings, "alpaca_reconciliation_enabled", True)):
            return {"status": "disabled", "issues": []}
        if not self._sweep_lock.acquire(blocking=False):
            return {"status": "skipped", "issues": [], "reason": "sweep_already_running"}
        try:
            return self._reconcile_once()
        finally:
            self._sweep_lock.release()

    def _reconcile_once(self) -> dict[str, Any]:
        result: dict[str, Any] | None = None
        last_error: Exception | None = None
        attempts = max(int(getattr(self.settings, "alpaca_reconciliation_max_attempts", 3) or 3), 1)
        backoff = max(float(getattr(self.settings, "alpaca_reconciliation_retry_backoff_seconds", 1.0) or 0.0), 0.0)
        for attempt in range(1, attempts + 1):
            try:
                result = self._reconcile()
                last_error = None
                break
            except Exception as exc:  # noqa: BLE001 - broker SDK raises transport-specific exceptions
                last_error = exc
                self.logs.log(
                    "alpaca_reconciliation_attempt_failed",
                    {
                        "attempt": attempt,
                        "max_attempts": attempts,
                        "error": str(exc),
                    },
                )
                if attempt < attempts and backoff > 0:
                    time.sleep(backoff)
        if result is None:
            return self._record_failure([f"{READ_ERROR_PREFIX}{last_error}"])

        issues = list(result["issues"])
        if issues:
            return self._record_failure(issues, result=result)
        self.state.set(self.FAILURE_COUNT_KEY, "0")
        self.state.set(self.LAST_RUN_KEY, utc_now().isoformat())
        self.state.set(self.LAST_STATUS_KEY, "ok")
        self.state.set(self.LAST_ISSUES_KEY, "")
        self.safety.record_reconciliation(
            status="ok",
            account_number=result["account"]["account_number"],
            orders_seen=result["orders_seen"],
            positions_seen=result["positions_seen"],
            issues=[],
            account=result["account"],
        )
        self._record_governance_reconciliation(status="ok", issues=[], result=result)
        self.logs.log("alpaca_reconciliation_ok", result)
        return {"status": "ok", **result}

    def ingest_order_update(self, broker_order_id: str) -> dict[str, Any]:
        """Ingest one order's current broker state on demand.

        Used by the real-time trade-update stream so a fill or bracket exit is
        recorded immediately, rather than waiting for the next reconciliation
        sweep. It reuses the exact same fill-ingestion path (``get_order`` ->
        ``_update_execution`` -> order snapshot upsert) as ``reconcile``, so the
        stream and the periodic sweep can never diverge; the sweep remains the
        backstop for anything the stream drops.
        """

        if self.alpaca is None:
            return {"status": "disabled"}
        order_id = str(broker_order_id or "").strip()
        if not order_id:
            return {"status": "skipped", "reason": "no_order_id"}
        execution = self.executions.get_by_broker_order_id(order_id)
        if execution is None:
            # The stream fans out every account order; ignore ones we didn't place.
            return {"status": "unknown_order", "broker_order_id": order_id}
        order = self.alpaca.get_order(order_id)
        if order is None:
            return {"status": "not_found", "broker_order_id": order_id}
        payload = dict(getattr(order, "response_payload", None) or {})
        self._update_execution(execution, payload)
        legs = list(payload.get("legs") or [])
        self._upsert_order(payload, execution_id=execution.id, parent_order_id=None)
        for leg in legs:
            self._upsert_order(leg, execution_id=execution.id, parent_order_id=order_id)
        # The stream writes without standalone exits; make the next sweep rewrite these rows
        # instead of skipping them as unchanged (review 2026-10-05).
        for key in [f"execution:{execution.id}", f"order:{order_id}"] + [
            f"order:{leg.get('broker_order_id')}" for leg in legs
        ]:
            self._written.pop(key, None)
        self.state.set("trade_stream:last_update_at", utc_now().isoformat())
        self.logs.log(
            "alpaca_trade_stream_ingested",
            {"broker_order_id": order_id, "status": payload.get("status")},
        )
        return {"status": "updated", "broker_order_id": order_id, "execution_id": execution.id}

    def account_verified(self) -> bool:
        expected = str(
            getattr(
                self.settings,
                "alpaca_effective_expected_account_number",
                getattr(self.settings, "alpaca_expected_account_number", ""),
            )
            or ""
        ).strip()
        if not expected:
            return True
        return bool(self.automation.status().account_verified)

    def _reconcile(self) -> dict[str, Any]:
        self._sweep_no += 1  # rolling refresh bounds any drift from other writers
        slot = self._sweep_no % REFRESH_SLICES
        for key in [k for k in self._written if zlib.crc32(k.encode()) % REFRESH_SLICES == slot]:
            del self._written[key]
        self._unknown_budget = UNKNOWN_WRITE_BUDGET
        account = self.alpaca.get_account_identity()
        expected = str(
            getattr(
                self.settings,
                "alpaca_effective_expected_account_number",
                getattr(self.settings, "alpaca_expected_account_number", ""),
            )
            or ""
        ).strip()
        actual = str(account.get("account_number") or "")
        account_verified = not expected or actual == expected
        self.automation.set_account_verified(account_verified)
        if self.broker_governance is not None:
            self.broker_governance.upsert_identity(
                BrokerAccountIdentity(
                    broker="alpaca",
                    account_mode="paper" if getattr(self.alpaca, "paper", True) else "live",
                    account_id=str(account.get("id") or ""),
                    account_number=actual,
                    expected_account_number=expected,
                    verified=account_verified,
                    status=str(account.get("status") or "unknown"),
                    details={
                        "trading_blocked": bool(account.get("trading_blocked")),
                        "equity": float(account.get("equity") or 0.0),
                    },
                )
            )
            capabilities = (
                self.alpaca.get_capabilities()
                if hasattr(self.alpaca, "get_capabilities")
                else {}
            )
            self.broker_governance.upsert_capability(
                BrokerCapability(
                    broker="alpaca",
                    account_mode="paper" if getattr(self.alpaca, "paper", True) else "live",
                    supports_equities=bool(capabilities.get("supports_equities", True)),
                    supports_native_protection=bool(
                        capabilities.get("supports_native_protection", True)
                    ),
                    supports_client_idempotency=bool(
                        capabilities.get("supports_client_idempotency", True)
                    ),
                    supports_shorting=bool(capabilities.get("supports_shorting", False)),
                    supports_borrow_checks=bool(
                        capabilities.get("supports_borrow_checks", False)
                    ),
                    supports_financing_costs=bool(
                        capabilities.get("supports_financing_costs", False)
                    ),
                    verified=account_verified,
                    details=capabilities,
                )
            )
        issues: list[str] = []
        if not account_verified:
            issues.append(f"account_mismatch:expected={expected}:actual={actual}")
        if account.get("trading_blocked"):
            issues.append("alpaca_trading_blocked")

        orders = self.alpaca.get_all_orders()
        positions = self.alpaca.get_portfolio().positions
        self.broker_positions.replace_active(account_number=actual, positions=positions)
        executions_by_order = {
            item.broker_order_id: item
            for item in self.executions.list(limit=2000)
            if item.broker_order_id
        }
        # Filled standalone closes (reconciliation flattens, manual closes) that
        # close an execution whose bracket legs never filled. Without them the
        # loss never reaches realized_pnl_usd, so the daily-loss cap and the
        # loss-streak cooldown can't see it (QA review 2026-09-27). Both sides
        # (paper shorts, 2026-11-16: a short is closed by a BUY); each entry
        # takes only its own closing side (_standalone_exit).
        standalone_exits: dict[str, list[dict[str, Any]]] = {}
        for order in orders:
            exit_payload = dict(order.response_payload or {})
            if (
                str(order.broker_order_id or "") not in executions_by_order
                and str(exit_payload.get("side") or "").lower() in {"buy", "sell"}
                and str(exit_payload.get("status") or "").lower() == "filled"
                and not exit_payload.get("legs")
                and exit_payload.get("filled_at")
            ):
                standalone_exits.setdefault(str(exit_payload.get("symbol") or "").upper(), []).append(exit_payload)
        owned_symbols: set[str] = set()
        protected_symbols: set[str] = set()
        # symbol -> sides with a live *market* reducing order (an in-flight
        # close). Shares committed to such an order are not bare: on 2026-09-10 a
        # pre-market flatten was still pending when the next sweep tried to
        # flatten again, Alpaca rejected it (qty held) and the breaker tripped.
        live_close_sides: dict[str, set[str]] = {}
        # symbol -> sides with a live protective (stop / stop_limit / limit)
        # reducing order. Crypto has no native bracket, so its stop-limit sell is
        # what protects the position; a live one means "protected".
        live_protective_sides: dict[str, set[str]] = {}
        # symbol -> the live non-stop legs (a take-profit limit) of its owned brackets: they hold
        # the shares, so while the stop is gone Alpaca refuses the flatten ("insufficient qty")
        # until they are cancelled (review 2026-11-16: such a position was deferred forever).
        live_unprotecting_legs: dict[str, list[dict[str, Any]]] = {}

        for order in orders:
            payload = dict(order.response_payload or {})
            broker_order_id = str(order.broker_order_id or "")
            execution = executions_by_order.get(broker_order_id)
            execution_id = execution.id if execution is not None else None
            symbol = str(payload.get("symbol") or "").upper()
            if execution is not None:
                owned_symbols.add(symbol)
                exits = standalone_exits.get(symbol)
                key, fingerprint = f"execution:{execution.id}", _fingerprint(payload, exits)
                if self._changed(key, fingerprint):
                    self._update_execution(execution, payload, exits)
                    self._written[key] = fingerprint
            legs = list(payload.get("legs") or [])
            # A bracket only protects while at least one protective leg is still
            # working at the broker. Counting legs by existence alone reported
            # GOOGL as protected on 2026-09-09 after its TP had expired and its
            # stop had been cancelled at the close.
            # Only a live *stop* leg caps the loss: a bracket whose take-profit is
            # still working but whose stop was cancelled is not protected.
            live_legs = [leg for leg in legs if _leg_is_live(leg) and "stop" in str(leg.get("type") or "").lower()]
            if execution is not None and payload.get("order_class") == "bracket" and live_legs:
                protected_symbols.add(symbol)
            if execution is not None:  # live legs that hold the shares but cap no loss
                live_unprotecting_legs.setdefault(symbol, []).extend(
                    leg for leg in legs if _leg_is_live(leg) and "stop" not in str(leg.get("type") or "").lower()
                )
            if symbol and _leg_is_live(payload):
                side = str(payload.get("side") or "").lower()
                order_type = str(payload.get("order_type") or payload.get("type") or "").lower()
                if order_type in {"stop", "stop_limit", "stop-limit", "limit", "trailing_stop"}:
                    live_protective_sides.setdefault(symbol, set()).add(side)
                else:
                    live_close_sides.setdefault(symbol, set()).add(side)
            key, fingerprint = f"order:{broker_order_id}", _fingerprint(payload, execution_id)
            if broker_order_id and self._changed(key, fingerprint):
                self._upsert_order(payload, execution_id=execution_id, parent_order_id=None)
                self._written[key] = fingerprint
            for leg in legs:
                key = f"order:{leg.get('broker_order_id')}"
                fingerprint = _fingerprint(leg, execution_id, broker_order_id)
                if self._changed(key, fingerprint):
                    self._upsert_order(leg, execution_id=execution_id, parent_order_id=broker_order_id)
                    self._written[key] = fingerprint

        for position in positions:
            symbol = str(position.symbol or "").upper()
            if symbol not in owned_symbols:
                issues.append(f"unknown_position:{symbol}")
            if symbol not in protected_symbols:
                closing_side = _closing_side(position)
                if closing_side in live_protective_sides.get(symbol, set()):
                    # A live stop / limit reducing order protects the position.
                    # This is how crypto positions are protected (no bracket).
                    continue
                if closing_side in live_close_sides.get(symbol, set()):
                    # A working market reducing order (usually our own flatten
                    # waiting for the open) already commits the shares.
                    self.logs.log(
                        "unprotected_position_closing_in_flight",
                        {"symbol": symbol, "quantity": float(getattr(position, "quantity", 0.0) or 0.0)},
                    )
                    continue
                release = [
                    leg
                    for leg in live_unprotecting_legs.get(symbol, [])
                    if str(leg.get("side") or "").lower() == closing_side
                ]
                if symbol in owned_symbols and self._flatten_unprotected(symbol, position, release=release):
                    continue
                issues.append(f"missing_bracket_protection:{symbol}")

        return {
            "account": account,
            "orders_seen": len(orders),
            "positions_seen": len(positions),
            "issues": sorted(set(issues)),
        }

    def _flatten_unprotected(
        self, symbol: str, position: Any, *, release: list[dict[str, Any]] | None = None
    ) -> bool:
        """Close an owned position whose protective legs are gone (paper only).

        An unattended bot must never hold a position without a working stop.
        Rather than tripping the circuit breaker (which halts everything), close
        the bare position at market and record it; the ledger sync then books the
        exit from the broker fill. Returns True when the close was submitted.

        ``release``: the position's live NON-stop bracket legs (a take-profit limit on its closing
        side). They hold its shares, so Alpaca refused the close ("insufficient qty") and the
        position was deferred every sweep with no stop at all (review 2026-11-16). They are
        cancelled first; a stop leg is never in it (a live stop leg makes the position protected,
        and it never reaches here). If the cancels have not settled, the close is deferred and the
        next sweep, finding no live leg, closes it.
        """

        if not bool(getattr(self.settings, "reconciliation_flatten_unprotected_positions", True)):
            return False
        if str(getattr(self.settings, "execution_mode", "paper")) != "paper":
            return False
        if bool(getattr(self.settings, "enable_real_trading", False)):
            return False
        if not hasattr(self.alpaca, "close_position"):
            return False
        from app.broker.etoro_live_exit_copy import mark_paper_safety_flatten

        # Before closing: eToro live must not copy this as a strategy exit.
        mark_paper_safety_flatten(self.state, symbol=symbol, reason="unprotected_position")
        self._release_legs(symbol, release or [])
        try:
            response = self.alpaca.close_position(symbol)
        except Exception as exc:  # noqa: BLE001 - broker SDK errors must surface as an issue, not crash reconciliation
            message = str(exc)
            if any(marker in message.lower() for marker in _ALREADY_FLAT_MARKERS):
                self.logs.log("unprotected_position_already_flat", {"symbol": symbol, "error": message})
                return True
            if any(marker in message.lower() for marker in _QTY_HELD_MARKERS):
                # The shares are already committed to a working order at the
                # broker, so the position is being closed or is protected after
                # all. Not a breaker condition; the next sweep sees the outcome.
                self.logs.log(
                    "unprotected_position_flatten_deferred",
                    {"symbol": symbol, "reason": "qty_held_by_working_order", "error": message},
                )
                return True
            self.logs.log(
                "unprotected_position_flatten_failed",
                {"symbol": symbol, "error": message},
            )
            return False
        self.logs.log(
            "unprotected_position_flattened",
            {
                "symbol": symbol,
                "quantity": float(getattr(position, "quantity", 0.0) or 0.0),
                "broker_order_id": str(getattr(response, "order_id", "") or ""),
                "status": str(getattr(response, "status", "") or ""),
                "reason": "bracket_legs_no_longer_live",
            },
        )
        return True

    def _release_legs(self, symbol: str, legs: list[dict[str, Any]]) -> None:
        """Cancel an unprotected position's live non-stop legs (never a stop; never raises)."""

        cancel = getattr(self.alpaca, "cancel_order", None)
        targets = [
            str(leg.get("broker_order_id") or "")
            for leg in legs
            if "stop" not in str(leg.get("type") or "").lower() and leg.get("broker_order_id")
        ]
        if not targets or not callable(cancel):
            return
        results: dict[str, Any] = {}
        for order_id in targets:
            try:
                results[order_id] = bool(cancel(order_id))
            except Exception as exc:  # noqa: BLE001 - the close below reports what is still held
                results[order_id] = str(exc)[:200]
        self.logs.log(
            "unprotected_position_legs_cancelled",
            {"symbol": symbol, "legs": results, "reason": "release_shares_for_flatten"},
        )

    def _changed(self, key: str, fingerprint: str) -> bool:
        """True unless this exact state was already written. Callers record the fingerprint
        only after the write succeeds, so a failed write is retried on the next sweep."""

        last = self._written.get(key)
        if last == fingerprint:
            return False
        if last is None:  # state unknown (restart / refresh): bounded writes per sweep
            if self._unknown_budget <= 0:
                return False  # no fingerprint recorded, so it is written on a later sweep
            self._unknown_budget -= 1
        return True

    def _update_execution(
        self, execution: Any, payload: dict[str, Any], exit_orders: list[dict[str, Any]] | None = None
    ) -> None:
        status = str(payload.get("status") or "").lower()

        # Execution quality: signed slippage of the fill vs the decision price.
        # For a long entry, positive bps means we paid up (worse); it is stamped
        # onto the execution so the dashboard can show per-fill and average
        # slippage -- the edge that leaks here never shows up in the P&L story
        # otherwise.
        fill_price = float(payload.get("filled_avg_price") or 0.0) or None
        proposed_price = float((execution.request_payload or {}).get("proposed_price") or 0.0)
        # A short's entry is a sale: a fill BELOW the decision price is the worse one.
        direction = -1.0 if str(payload.get("side") or "").lower() == "sell" else 1.0
        signed_slippage_bps = (
            round(direction * ((fill_price - proposed_price) / proposed_price) * 10_000.0, 3)
            if fill_price is not None and proposed_price > 0
            else None
        )

        execution.response_payload = {
            **dict(execution.response_payload or {}),
            "broker": "alpaca",
            "broker_execution": payload,
        }
        if fill_price is not None:
            execution.response_payload["fill_price"] = fill_price
        if signed_slippage_bps is not None:
            execution.response_payload["slippage_bps"] = signed_slippage_bps

        if status == "filled":
            execution.status = ExecutionStatus.FILLED
        elif status in {"canceled", "cancelled", "expired", "rejected"}:
            execution.status = ExecutionStatus.CANCELED if status.startswith("cancel") else ExecutionStatus.FAILED
        execution.realized_pnl_usd = self._realized_pnl(payload)
        exit_fill = None if execution.realized_pnl_usd else AlpacaReconciliationService._standalone_exit(payload, exit_orders)
        if exit_fill is not None:
            entry_qty = float(payload.get("filled_qty") or 0.0)
            # Shares a since-cancelled leg had sold already (a target filled in part) count too.
            part_qty, part_price = partial_leg_exit(payload.get("legs"), payload.get("side"))
            part_qty = min(part_qty, entry_qty)
            exit_qty = min(entry_qty - part_qty, float(exit_fill.get("filled_qty") or 0.0))
            entry_price = float(payload.get("filled_avg_price") or 0.0)
            execution.realized_pnl_usd = round(
                signed_pnl(payload.get("side"), entry_price, float(exit_fill["filled_avg_price"]), exit_qty)
                + signed_pnl(payload.get("side"), entry_price, part_price, part_qty),
                2,
            )
            execution.response_payload["exit_fill"] = {**exit_fill, "legs": [], "status": "filled"}
        execution.updated_at = utc_now().isoformat()
        self.executions.update(execution)
        if self.learning is not None:
            self.learning.record_execution_event(
                execution,
                event_type=self._learning_event_type(payload),
            )
        if self.broker_governance is not None:
            self.broker_governance.update_comparison_fill(
                broker="alpaca",
                broker_order_id=str(payload.get("broker_order_id") or execution.broker_order_id or ""),
                fill_price=fill_price,
                slippage_bps=abs(signed_slippage_bps) if signed_slippage_bps is not None else None,
            )

    @staticmethod
    def _learning_event_type(payload: dict[str, Any]) -> str:
        legs = list(payload.get("legs") or [])
        exit_side = closing_side(payload.get("side"))  # a short's exit leg is a BUY
        if any(
            str(leg.get("status") or "").lower() == "filled"
            and str(leg.get("side") or "").lower() == exit_side
            for leg in legs
        ):
            return "closure"
        if str(payload.get("status") or "").lower() == "filled":
            return "fill"
        if legs:
            return "protective_order_change"
        return "reconciled"

    @staticmethod
    def _standalone_exit(payload: dict[str, Any], exit_orders: list[dict[str, Any]] | None) -> dict[str, Any] | None:
        """Earliest filled standalone close after a filled entry with no filled leg: a sell after a
        long entry, a buy after a short one (paper shorts, 2026-11-16)."""

        entry_at = str(payload.get("filled_at") or "")
        if not exit_orders or not entry_at or float(payload.get("filled_qty") or 0.0) <= 0:
            return None
        side = str(payload.get("side") or "").lower()
        if side not in {"buy", "sell"} or float(payload.get("filled_avg_price") or 0.0) <= 0:
            return None
        exit_side = closing_side(side)
        candidates = [
            item
            for item in exit_orders
            if str(item.get("side") or "").lower() == exit_side
            and str(item.get("filled_at") or "") > entry_at
            and float(item.get("filled_avg_price") or 0.0) > 0
        ]
        return min(candidates, key=lambda item: str(item.get("filled_at"))) if candidates else None

    @staticmethod
    def _realized_pnl(payload: dict[str, Any]) -> float:
        entry_price = float(payload.get("filled_avg_price") or 0.0)
        entry_qty = float(payload.get("filled_qty") or 0.0)
        if entry_price <= 0 or entry_qty <= 0:
            return 0.0
        for leg in list(payload.get("legs") or []):
            if str(leg.get("status") or "").lower() != "filled":
                continue
            exit_price = float(leg.get("filled_avg_price") or 0.0)
            exit_qty = float(leg.get("filled_qty") or 0.0)
            if exit_price > 0 and exit_qty > 0:  # signed by the entry side: a short gains on a fall
                return round(signed_pnl(payload.get("side"), entry_price, exit_price, min(entry_qty, exit_qty)), 2)
        return 0.0

    def _upsert_order(
        self,
        payload: dict[str, Any],
        *,
        execution_id: str | None,
        parent_order_id: str | None,
    ) -> None:
        broker_order_id = str(payload.get("broker_order_id") or "")
        if not broker_order_id:
            return
        self.broker_orders.upsert(
            broker_order_id=broker_order_id,
            execution_id=execution_id,
            client_order_id=str(payload.get("client_order_id") or "") or None,
            symbol=str(payload.get("symbol") or ""),
            side=str(payload.get("side") or ""),
            order_class=str(payload.get("order_class") or ("bracket_leg" if parent_order_id else "")),
            status=str(payload.get("status") or ""),
            filled_qty=float(payload.get("filled_qty") or 0.0),
            filled_avg_price=(
                float(payload["filled_avg_price"])
                if payload.get("filled_avg_price") not in (None, "")
                else None
            ),
            parent_order_id=parent_order_id,
            payload=payload,
        )

    def _record_failure(
        self,
        issues: list[str],
        *,
        result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        previous = int(self.state.get(self.FAILURE_COUNT_KEY) or 0)
        count = previous + 1
        now = utc_now().isoformat()
        self.state.set(self.FAILURE_COUNT_KEY, str(count))
        self.state.set(self.LAST_RUN_KEY, now)
        self.state.set(self.LAST_STATUS_KEY, "error")
        self.state.set(self.LAST_ISSUES_KEY, ",".join(issues))
        account = dict((result or {}).get("account") or {})
        self.safety.record_reconciliation(
            status="error",
            account_number=str(account.get("account_number") or ""),
            orders_seen=int((result or {}).get("orders_seen") or 0),
            positions_seen=int((result or {}).get("positions_seen") or 0),
            issues=issues,
            account=account,
        )
        self._record_governance_reconciliation(status="error", issues=issues, result=result or {})
        self.logs.log("alpaca_reconciliation_failed", {"issues": issues, "consecutive_failures": count})
        threshold = max(int(getattr(self.settings, "reconciliation_failures_before_kill_switch", 3)), 1)
        immediate = any(
            item.startswith(("account_mismatch:", "unknown_position:", "missing_bracket_protection:"))
            for item in issues
        )
        if immediate or count >= threshold:
            account_mismatch = any(item.startswith("account_mismatch:") for item in issues)
            # Operator 2026-11-10 ("Pause, don't sell"): a failure that is only failed reads (the
            # broker could not be reached, e.g. Alpaca's 500s on Sat 11-07, which cancelled every
            # bracket and sold the whole paper book at Monday's open) pauses new entries until a
            # good read, and never cancels orders or closes positions: nothing wrong was seen in
            # the account. Anything actually seen (a missing bracket, an unknown position, an
            # account mismatch) keeps the full emergency stop.
            read_errors_only = all(item.startswith(READ_ERROR_PREFIX) for item in issues)
            emergency_stop = not account_mismatch and not read_errors_only
            self.automation.trip_circuit_breaker(
                reason=";".join(issues),
                emergency_stop=emergency_stop,
            )
            self._send_failure_alert(
                issues=issues,
                consecutive_failures=count,
                emergency_stop=emergency_stop,
            )
        return {"status": "error", "issues": issues, "consecutive_failures": count, **(result or {})}

    def _send_failure_alert(
        self,
        *,
        issues: list[str],
        consecutive_failures: int,
        emergency_stop: bool,
    ) -> None:
        if self.notifier is None:
            return
        signature = "|".join(sorted(issues))
        if self.state.get(self.LAST_ALERT_SIGNATURE_KEY) == signature:
            return
        self.state.set(self.LAST_ALERT_SIGNATURE_KEY, signature)
        try:
            self.notifier.send_text(
                "\n".join(
                    [
                        "Paper automation safety alert",
                        "Reconciliation failure tripped safety controls.",
                        f"Issues: {', '.join(issues)}",
                        f"Consecutive failures: {consecutive_failures}",
                        f"Emergency stop: {'yes' if emergency_stop else 'no'}",
                    ]
                )
            )
        except Exception:  # noqa: BLE001 - alert failure must not mask safety state
            self.logs.log(
                "alpaca_reconciliation_alert_failed",
                {"issues": issues, "consecutive_failures": consecutive_failures},
            )

    def _record_governance_reconciliation(
        self,
        *,
        status: str,
        issues: list[str],
        result: dict[str, Any],
    ) -> None:
        if self.broker_governance is None:
            return
        account = dict(result.get("account") or {})
        self.broker_governance.record_reconciliation(
            BrokerReconciliationResult(
                broker="alpaca",
                account_id=str(account.get("id") or account.get("account_number") or ""),
                status=status,
                orders_seen=int(result.get("orders_seen") or 0),
                positions_seen=int(result.get("positions_seen") or 0),
                unknown_positions=sum(item.startswith("unknown_position:") for item in issues),
                unprotected_positions=sum(
                    item.startswith("missing_bracket_protection:") for item in issues
                ),
                issues=issues,
                details={"account_number": str(account.get("account_number") or "")},
            )
        )
