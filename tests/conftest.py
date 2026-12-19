"""Shared test helpers."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import AppSettings
from app.models.execution import AccountSummary, BrokerOrderResponse, PortfolioSummary


class MockBroker:
    """Simple broker double used by tests."""

    def __init__(self) -> None:
        self.orders = []

    def get_portfolio(self) -> PortfolioSummary:
        return PortfolioSummary(
            mode="demo",
            account=AccountSummary(cash_balance=10000.0, equity=10000.0, daily_pnl=0.0),
            positions=[],
        )

    def get_balance(self) -> AccountSummary:
        return self.get_portfolio().account

    def open_market_order_by_amount(self, order, *, client_order_id=None):
        self.orders.append({"order": order, "client_order_id": client_order_id})
        return BrokerOrderResponse(
            order_id=f"mock-order-{len(self.orders)}",
            status="submitted",
            mode="demo",
            message="mock broker accepted order",
            raw_response={"symbol": order.symbol, "client_order_id": client_order_id},
        )

    def close_position(self, symbol: str) -> BrokerOrderResponse:
        return BrokerOrderResponse(
            order_id="mock-close",
            status="submitted",
            mode="demo",
            raw_response={"symbol": symbol},
        )

    def list_supported_instruments(self):
        return []


def make_settings(tmp_path: Path, **overrides) -> AppSettings:
    """Create isolated test settings."""

    defaults = {
        "database_url": f"sqlite:///{(tmp_path / 'test.db').resolve()}",
        "etoro_account_mode": "demo",
        "enable_real_trading": False,
        "require_approval": True,
        "alpaca_enabled": False,
        "alpaca_expected_account_number": "",
        "paper_broker": "self_simulated",
        "broker_for_equities": "etoro",
        "paper_auto_approve_proposals": False,
        "auto_execution_worker_enabled": False,
        "etoro_api_key": "",
        "etoro_user_key": "",
        "etoro_base_url": "https://api.etoro.example",
        "allowed_instruments": ["NVDA", "GOOG", "GOOGL", "AMD", "MU", "GOLD"],
        "blocked_instruments": ["OIL", "NATGAS", "SILVER"],
        "market_universe_symbols": [],
        "screener_active_strategy_names": ["all"],
        "require_backtest_validation_for_alerts": False,
        "screener_min_final_score_to_alert": 65.0,
        "screener_min_final_score_to_keep": 55.0,
        "screener_min_accuracy_score": 0.52,
        "screener_min_confirmation_score": 0.45,
        "screener_max_false_positive_risk": 0.68,
        # Wall-clock dependent (quiet hours); its own tests enable it and inject the clocks.
        "backtest_short_research_enabled": False,
        # Adds research rows and a run-log key to every minute-bar walk-forward pass; its own
        # tests enable it (tests/test_intraday_short_research.py).
        "backtest_intraday_short_research_enabled": False,
        # Wall-clock dependent (off-hours earnings refresh, Yahoo by default) and it adds run
        # logs to the proposal path; its own tests enable it with a fake provider and clocks.
        "event_risk_shadow_enabled": False,
        # Wall-clock dependent (the pre-market window) and Yahoo by default; its own tests
        # enable it with a fake provider and clocks.
        "premarket_market_panel_enabled": False,
        # Admits evidence-refused candidates as paper-only exploration entries, which changes what
        # every evidence-gate test expects; its own tests enable it
        # (tests/test_paper_exploration_lane.py).
        "paper_exploration_lane_enabled": False,
        # The operator's stopped keys (2026-12-19) name strategies many gate tests use; their own
        # tests set them (tests/test_stopped_strategy_keys.py).
        "paper_stopped_strategy_keys": [],
    }
    defaults.update(overrides)
    return AppSettings(**defaults)


@pytest.fixture
def go_live_locks_open(monkeypatch):
    """For tests of live-mode *routing* only: bypass the Phase 4 go-live locks
    (readiness bar, micro-live cap, operator acknowledgement). The locks
    themselves are covered in tests/test_go_live_guard.py."""

    from app.automation.service import AutomationService

    monkeypatch.setattr(AutomationService, "_go_live_guard_blockers", lambda self: [])
