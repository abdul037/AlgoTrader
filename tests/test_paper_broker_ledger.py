"""Real Alpaca-paper fills must land in the internal P&L ledger.

Before this, a broker-backed paper trade existed only as an execution + broker
order snapshots; paper_positions / paper_trades (and everything that reads
them: equity curve, EOD digest, strategy scorecard) never saw it.
"""

from __future__ import annotations

from types import SimpleNamespace

from app.main import create_app
from app.models.execution import ExecutionRecord
from tests.conftest import MockBroker, make_settings


def _googl_execution(*, exit_leg_status: str = "new", exit_fill: float | None = None) -> ExecutionRecord:
    stop_leg = {
        "broker_order_id": "leg-stop",
        "side": "sell",
        "type": "stop",
        "status": exit_leg_status,
        "qty": 1.0,
        "filled_qty": 1.0 if exit_fill is not None else 0.0,
        "filled_avg_price": exit_fill,
        "stop_price": 333.24,
        "created_at": "2026-09-08T17:00:50+00:00",
        "filled_at": "2026-09-08T19:12:03+00:00" if exit_fill is not None else None,
    }
    target_leg = {
        "broker_order_id": "leg-target",
        "side": "sell",
        "type": "limit",
        "status": "new",
        "qty": 1.0,
        "filled_qty": 0.0,
        "limit_price": 349.39,
        "created_at": "2026-09-08T17:00:50+00:00",
    }
    return ExecutionRecord(
        id="exec_googl",
        proposal_id="prop_googl",
        status="filled",
        mode="alpaca_paper",
        broker_order_id="parent-googl",
        request_payload={
            "symbol": "GOOGL",
            "side": "buy",
            "amount_usd": 500.0,
            "proposed_price": 338.62,
            "stop_loss": 333.235,
            "take_profit": 349.39,
            "strategy_name": "opening_range_breakout_retest",
            "client_order_id": "client-googl",
            "metadata": {"timeframe": "5m", "risk_reward_ratio": 2.0},
        },
        response_payload={
            "broker": "alpaca",
            "fill_price": 338.75,
            "broker_execution": {
                "broker_order_id": "parent-googl",
                "client_order_id": "client-googl",
                "symbol": "GOOGL",
                "side": "buy",
                "qty": 1.0,
                "filled_qty": 1.0,
                "filled_avg_price": 338.75,
                "order_class": "bracket",
                "status": "filled",
                "submitted_at": "2026-09-08T17:00:50+00:00",
                "filled_at": "2026-09-08T17:00:50+00:00",
                "legs": [stop_leg, target_leg],
            },
        },
        created_at="2026-09-08T17:00:50+00:00",
        updated_at="2026-09-08T17:00:57+00:00",
    )


class _Quote:
    def __init__(self, price: float) -> None:
        self.last_execution = price
        self.ask = price
        self.bid = price
        self.timestamp = "2026-09-08T18:00:00+00:00"


def _market(price: float):
    return SimpleNamespace(get_quote=lambda symbol, timeframe=None, force_refresh=False: _Quote(price))


def test_filled_bracket_entry_opens_a_ledger_position(tmp_path) -> None:
    app = create_app(make_settings(tmp_path), broker=MockBroker())
    service = app.state.paper_trading_service
    service.executions.create(_googl_execution())

    result = service.sync_broker_backed_positions()

    assert result == {"scanned": 1, "opened": 1, "closed": 0}
    (position,) = service.positions.list(status="open")
    assert position.symbol == "GOOGL"
    assert position.strategy_name == "opening_range_breakout_retest"
    assert position.timeframe == "5m"
    assert position.quantity == 1.0
    assert position.entry_price == 338.75  # the broker's fill, not the proposed price
    assert position.stop_loss == 333.24  # from the bracket legs
    assert position.target_1 == 349.39
    assert position.opened_at == "2026-09-08T17:00:50+00:00"  # broker fill time
    assert position.payload["ledger_source"] == "alpaca_paper"
    assert position.payload["execution_id"] == "exec_googl"


def test_sync_is_idempotent_across_runs(tmp_path) -> None:
    app = create_app(make_settings(tmp_path), broker=MockBroker())
    service = app.state.paper_trading_service
    service.executions.create(_googl_execution())

    service.sync_broker_backed_positions()
    second = service.sync_broker_backed_positions()

    assert second == {"scanned": 1, "opened": 0, "closed": 0}
    assert len(service.positions.list(limit=50)) == 1


def test_simulator_marks_to_market_but_never_closes_a_broker_backed_position(tmp_path) -> None:
    app = create_app(make_settings(tmp_path), broker=MockBroker())
    service = app.state.paper_trading_service
    service.executions.create(_googl_execution())

    # Price trades through the stop, but the bracket at the broker owns the exit.
    result = service.refresh_open_positions(market_data_engine=_market(330.0), force_refresh=False)

    assert result["closed"] == 0
    assert result["broker_opened"] == 1
    (position,) = service.positions.list(status="open")
    assert position.current_price == 330.0
    assert position.unrealized_pnl_usd == -8.75
    assert service.trades.list() == []


def test_filled_stop_leg_closes_into_a_paper_trade_with_realized_pnl(tmp_path) -> None:
    app = create_app(make_settings(tmp_path), broker=MockBroker())
    service = app.state.paper_trading_service
    service.executions.create(_googl_execution())
    service.sync_broker_backed_positions()

    # Reconciliation later observes the stop leg filled at the broker.
    service.executions.update(_googl_execution(exit_leg_status="filled", exit_fill=333.2))
    result = service.sync_broker_backed_positions()

    assert result == {"scanned": 1, "opened": 0, "closed": 1}
    assert service.positions.list(status="open") == []
    (trade,) = service.trades.list()
    assert trade.symbol == "GOOGL"
    assert trade.outcome == "stop_loss"
    assert trade.entry_price == 338.75
    assert trade.exit_price == 333.2
    assert trade.realized_pnl_usd == -5.55
    assert trade.closed_at == "2026-09-08T19:12:03+00:00"  # broker's fill time
    assert trade.payload["ledger_source"] == "alpaca_paper"
    # A second pass must not double-count the closed trade.
    assert service.sync_broker_backed_positions() == {"scanned": 1, "opened": 0, "closed": 0}
    assert len(service.trades.list()) == 1


def test_unfilled_or_canceled_executions_never_open_positions(tmp_path) -> None:
    app = create_app(make_settings(tmp_path), broker=MockBroker())
    service = app.state.paper_trading_service
    service.executions.create(
        ExecutionRecord(
            id="exec_canceled",
            proposal_id="prop_canceled",
            status="canceled",
            mode="alpaca_paper",
            broker_order_id="old-canceled-order",
            request_payload={"symbol": "NVDA", "side": "buy", "strategy_name": "x"},
            response_payload={
                "broker": "alpaca",
                "broker_execution": {
                    "broker_order_id": "old-canceled-order",
                    "symbol": "NVDA",
                    "side": "buy",
                    "qty": 1.0,
                    "filled_qty": 0.0,
                    "status": "canceled",
                },
            },
        )
    )

    assert service.sync_broker_backed_positions() == {"scanned": 1, "opened": 0, "closed": 0}
    assert service.positions.list(limit=10) == []


def _standalone_sell(order_id: str, *, qty: float, price: float, filled_at: str) -> dict:
    """A close the bot sent outside the bracket (unprotected / safety flatten): no execution id."""

    return {
        "broker_order_id": order_id,
        "execution_id": None,
        "client_order_id": None,
        "symbol": "GOOGL",
        "side": "sell",
        "order_class": "simple",
        "status": "filled",
        "filled_qty": qty,
        "filled_avg_price": price,
        "parent_order_id": None,
        "payload": {"filled_qty": qty, "filled_avg_price": price, "filled_at": filled_at, "created_at": filled_at},
    }


def test_a_standalone_close_weeks_after_the_entry_closes_the_ledger_row(tmp_path) -> None:
    """2026-11-09: five swing positions (14-32 days old) whose brackets the 11-07 emergency stop had
    cancelled were sold by the unprotected-position flatten at the open; the pairing only looked
    7 days past the entry, so their ledger rows stayed open. Pairing now runs to the next entry."""

    app = create_app(make_settings(tmp_path), broker=MockBroker())
    service = app.state.paper_trading_service
    service.executions.create(_googl_execution(exit_leg_status="canceled"))
    service.sync_broker_backed_positions()
    service.broker_orders.upsert(
        **_standalone_sell("flatten-googl", qty=1.0, price=351.10, filled_at="2026-09-29T13:30:05+00:00")
    )

    result = service.sync_broker_backed_positions()

    assert result["closed"] == 1
    assert service.positions.list(status="open") == []
    (trade,) = service.trades.list()
    assert trade.exit_price == 351.10
    assert trade.outcome == "broker_close"
    assert trade.closed_at.startswith("2026-09-29T13:30:05")  # the sale's own fill time, 21 days on
    assert trade.realized_pnl_usd == 12.35


def test_a_close_after_the_next_entry_is_never_paired_with_the_earlier_one(tmp_path) -> None:
    app = create_app(make_settings(tmp_path), broker=MockBroker())
    service = app.state.paper_trading_service
    service.executions.create(_googl_execution(exit_leg_status="canceled"))
    service.sync_broker_backed_positions()
    service.broker_orders.upsert(  # a later entry in the same symbol...
        broker_order_id="parent-googl-2", execution_id="exec_googl_2", client_order_id=None,
        symbol="GOOGL", side="buy", order_class="bracket", status="filled", filled_qty=1.0,
        filled_avg_price=340.0, parent_order_id=None,
        payload={"filled_qty": 1.0, "filled_avg_price": 340.0, "filled_at": "2026-09-20T14:00:00+00:00"},
    )
    service.broker_orders.upsert(  # ...then a standalone sale, which belongs to that later entry
        **_standalone_sell("flatten-googl", qty=1.0, price=351.10, filled_at="2026-09-29T13:30:05+00:00")
    )

    assert service.sync_broker_backed_positions()["closed"] == 0
    assert len(service.positions.list(status="open")) == 1


def _booked(execution: ExecutionRecord, *, price: float, filled_at: str, qty: float = 1.0) -> ExecutionRecord:
    """The row as reconciliation leaves it after pairing a standalone close (``exit_fill``)."""

    execution.realized_pnl_usd = round((price - 338.75) * qty, 2)
    execution.response_payload["exit_fill"] = {
        "broker_order_id": "close-googl",
        "side": "sell",
        "filled_qty": qty,
        "filled_avg_price": price,
        "filled_at": filled_at,
        "legs": [],
        "status": "filled",
    }
    return execution


def test_a_close_reconciliation_booked_on_the_row_closes_the_ledger_row(tmp_path) -> None:
    """2026-12-21: the 12-11 META long was sold at Alpaca and reconciliation booked +$41.49 on its
    execution row, but no close-order snapshot met the pairing rule (here: none stored at all),
    so its ledger row stayed open for ten days. The booked close now closes it."""

    app = create_app(make_settings(tmp_path), broker=MockBroker())
    service = app.state.paper_trading_service
    service.executions.create(_googl_execution(exit_leg_status="canceled"))
    service.sync_broker_backed_positions()
    service.executions.update(
        _booked(_googl_execution(exit_leg_status="canceled"), price=341.71, filled_at="2026-09-10T13:30:04+00:00")
    )

    result = service.sync_broker_backed_positions()

    assert result["closed"] == 1
    assert service.positions.list(status="open") == []
    (trade,) = service.trades.list()
    assert trade.exit_price == 341.71
    assert trade.outcome == "broker_close"
    assert trade.closed_at.startswith("2026-09-10T13:30:04")
    assert trade.realized_pnl_usd == 2.96
    (record,) = service.broker_executions(limit=10)
    assert record.payload["exit_source"] == "reconciliation"
    assert service.sync_broker_backed_positions()["closed"] == 0  # once only


def test_a_booked_close_after_the_next_entry_is_never_taken_for_this_one(tmp_path) -> None:
    app = create_app(make_settings(tmp_path), broker=MockBroker())
    service = app.state.paper_trading_service
    service.executions.create(_googl_execution(exit_leg_status="canceled"))
    service.sync_broker_backed_positions()
    service.broker_orders.upsert(  # a later entry in the same symbol...
        broker_order_id="parent-googl-2", execution_id="exec_googl_2", client_order_id=None,
        symbol="GOOGL", side="buy", order_class="bracket", status="filled", filled_qty=1.0,
        filled_avg_price=340.0, parent_order_id=None,
        payload={"filled_qty": 1.0, "filled_avg_price": 340.0, "filled_at": "2026-09-20T14:00:00+00:00"},
    )
    service.executions.update(  # ...and a booked sale after it: not this position's
        _booked(_googl_execution(exit_leg_status="canceled"), price=351.10, filled_at="2026-09-29T13:30:05+00:00")
    )

    assert service.sync_broker_backed_positions()["closed"] == 0
    assert len(service.positions.list(status="open")) == 1


def test_a_booked_close_before_the_entry_or_on_the_wrong_side_is_ignored(tmp_path) -> None:
    app = create_app(make_settings(tmp_path), broker=MockBroker())
    service = app.state.paper_trading_service
    service.executions.create(_googl_execution(exit_leg_status="canceled"))
    service.sync_broker_backed_positions()
    early = _booked(_googl_execution(exit_leg_status="canceled"), price=341.0, filled_at="2026-09-08T16:00:00+00:00")
    service.executions.update(early)
    assert service.sync_broker_backed_positions()["closed"] == 0
    wrong = _booked(_googl_execution(exit_leg_status="canceled"), price=341.0, filled_at="2026-09-10T13:30:04+00:00")
    wrong.response_payload["exit_fill"]["side"] = "buy"  # not a long's closing side
    service.executions.update(wrong)
    assert service.sync_broker_backed_positions()["closed"] == 0
    assert len(service.positions.list(status="open")) == 1


def _meta_execution(*, target_status: str = "canceled") -> ExecutionRecord:
    """META, 2026-12-21, as Alpaca reported it: 14 bought at 682.09; the target limit (720.19) sold
    13 at 727.038462, Alpaca cancelled the stop, and the flatten cancelled the rest of the target."""

    def leg(kind: str, status: str, **extra) -> dict:
        return {"broker_order_id": f"meta-{kind}", "side": "sell", "type": kind, "status": status, "qty": 14.0, **extra}

    legs = [
        leg("limit", target_status, filled_qty=13.0, filled_avg_price=727.038462, limit_price=720.19,
            filled_at="2026-12-21T14:34:22+00:00"),
        leg("stop", "canceled", filled_qty=0.0, filled_avg_price=None, stop_price=652.19),
    ]
    return ExecutionRecord(
        id="exec_meta", proposal_id="prop_meta", status="filled", mode="alpaca_paper", broker_order_id="parent-meta",
        request_payload={"symbol": "META", "side": "buy", "strategy_name": "momentum_breakout", "metadata": {"timeframe": "1d"}},
        response_payload={"broker": "alpaca", "broker_execution": {
            "broker_order_id": "parent-meta", "symbol": "META", "side": "buy", "qty": 14.0, "filled_qty": 14.0,
            "filled_avg_price": 682.09, "order_class": "bracket", "status": "filled",
            "filled_at": "2026-12-11T19:12:44+00:00", "legs": legs}},
        created_at="2026-12-11T19:12:43+00:00", updated_at="2026-12-11T19:12:44+00:00",
    )


META_CLOSE = {
    "broker_order_id": "flatten-meta", "symbol": "META", "side": "sell", "order_class": "simple", "status": "filled",
    "filled_qty": 1.0, "filled_avg_price": 723.58, "filled_at": "2026-12-21T14:35:39+00:00",
}


def test_a_target_filled_in_part_then_flattened_books_every_share(tmp_path) -> None:
    from app.automation.reconciliation import AlpacaReconciliationService

    app = create_app(make_settings(tmp_path), broker=MockBroker())
    service = app.state.paper_trading_service
    execution = _meta_execution()
    service.executions.create(execution)

    # Reconciliation: 13 x 44.948462 + 1 x 41.49, not the last share's 41.49 alone.
    recon = AlpacaReconciliationService.__new__(AlpacaReconciliationService)
    recon.executions, recon.learning, recon.broker_governance = service.executions, None, None
    recon._update_execution(execution, execution.response_payload["broker_execution"], [META_CLOSE])
    assert execution.realized_pnl_usd == 625.82

    # The ledger, from the same row: the average price over the 14 shares, so the same gain.
    assert service.sync_broker_backed_positions()["closed"] == 1
    (trade,) = service.trades.list()
    assert trade.realized_pnl_usd == 625.82
    assert round(trade.exit_price, 2) == 726.79


def test_the_flatten_of_the_remaining_shares_pairs_by_its_snapshot(tmp_path) -> None:
    """The close-order snapshot is for 1 share, the entry for 14: with the 13 the target sold, it
    is this position's close (the pairing had asked for 14)."""

    app = create_app(make_settings(tmp_path), broker=MockBroker())
    service = app.state.paper_trading_service
    service.executions.create(_meta_execution())
    service.broker_orders.upsert(
        **{k: v for k, v in META_CLOSE.items() if k != "filled_at"}, execution_id=None, client_order_id=None,
        parent_order_id=None, payload={"filled_qty": 1.0, "filled_at": META_CLOSE["filled_at"]},
    )
    assert service.sync_broker_backed_positions()["closed"] == 1
    assert service.trades.list()[0].realized_pnl_usd == 625.82


def test_a_leg_still_filling_never_closes_the_position(tmp_path) -> None:
    app = create_app(make_settings(tmp_path), broker=MockBroker())
    service = app.state.paper_trading_service
    service.executions.create(_meta_execution(target_status="partially_filled"))
    assert service.sync_broker_backed_positions()["closed"] == 0
    assert len(service.positions.list(status="open")) == 1


def test_a_position_without_a_price_keeps_its_last_one_and_the_others_are_marked(tmp_path) -> None:
    app = create_app(make_settings(tmp_path), broker=MockBroker())
    service = app.state.paper_trading_service
    service.executions.create(_googl_execution())
    service.refresh_open_positions(market_data_engine=_market(340.0), force_refresh=False)
    (first,) = service.positions.list(status="open")
    service.positions.create(first.model_copy(update={"id": "pos_other", "symbol": "MSFT", "current_price": 340.0}))

    class _Gap:
        def get_quote(self, symbol, **kwargs):
            if symbol == "GOOGL":
                raise RuntimeError("no price")
            return _market(345.0).get_quote(symbol, **kwargs)

    result = service.refresh_open_positions(market_data_engine=_Gap(), force_refresh=False)
    prices = {p.symbol: p.current_price for p in service.positions.list(status="open")}
    assert prices == {"GOOGL": 340.0, "MSFT": 345.0} and result["checked"] == 2 and result["closed"] == 0


def test_marking_stops_after_three_positions_in_a_row_without_a_price(tmp_path) -> None:
    app = create_app(make_settings(tmp_path), broker=MockBroker())
    service = app.state.paper_trading_service
    service.executions.create(_googl_execution())
    service.sync_broker_backed_positions()
    (first,) = service.positions.list(status="open")
    for name in ("AAA", "BBB", "CCC", "DDD"):
        service.positions.create(first.model_copy(update={"id": f"pos_{name}", "symbol": name}))
    asked = []

    def down(symbol, **kwargs):
        asked.append(symbol)
        raise RuntimeError("Alpaca is down")

    result = service.refresh_open_positions(market_data_engine=SimpleNamespace(get_quote=down), force_refresh=False)
    assert len(asked) == 3 and result["checked"] == 3 and result["closed"] == 0
    assert len(service.positions.list(status="open")) == 5
