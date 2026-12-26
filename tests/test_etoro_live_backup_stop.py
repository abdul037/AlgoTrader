"""Backup stop for eToro LIVE positions: eToro may set its own (wider) stop, so the bot
closes a live position itself once a fresh price reaches the strategy's stop."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.automation.service import LIVE_OPERATOR_ACKNOWLEDGEMENT
from app.broker import etoro_live_backup_stop
from app.broker.etoro_client import EToroClient
from app.broker.etoro_live_backup_stop import (
    STOPS_KEY,
    check_backup_stops,
    fresh_rate,
    remember_stop,
)
from app.broker.etoro_live_mirror import HALTED_KEY, EtoroLiveMirrorService
from app.broker.etoro_live_test_order import REQUEST_KEY, EtoroLiveTestOrder
from app.utils.time import utc_now
from tests.conftest import make_settings
from tests.test_etoro_live_mirror import _PaperLedger
from tests.test_etoro_live_test_order import _bars


class _State(dict):
    def get(self, key, default=None):
        return super().get(key, default)

    def set(self, key, value):
        self[key] = value


class _Logs:
    def __init__(self):
        self.events = []

    def log(self, event, payload):
        self.events.append((event, payload))


class _Client:
    """Fake eToro client: search returns ``rates``; positions are raw portfolio rows."""

    def __init__(self, rates=None, positions=None, fail_close=False):
        self.rates = rates or {}
        self.positions = positions or []
        self.fail_close = fail_close
        self.closed = []
        self.settings = SimpleNamespace(broker_simulation_enabled=False)
        self._instrument_cache_by_symbol = {}

    def _request(self, method, path, *, params=None, json_body=None):
        if method == "GET":
            symbol = params["internalSymbolFull"]
            rate = self.rates.get(symbol)
            items = [{"internalSymbolFull": symbol, "currentRate": rate}] if rate else []
            return {"items": items + [{"internalSymbolFull": symbol + "X", "currentRate": 1.0}]}
        return {"orderForOpen": {"orderID": 1, "statusID": 1}}

    def _search_instrument(self, symbol):
        return {
            "symbol": symbol,
            "instrument_id": {"AAPL": 1001, "ETH": 100001}[symbol],
            "current_rate": 2_000.0,
            "is_tradable": True,
            "is_buy_enabled": True,
        }

    def _ensure_order_mode_allowed(self):
        return None

    def _trading_execution_path(self, suffix):
        return f"/trading/execution/{suffix}"

    def fetch_raw_portfolio(self):
        return {"clientPortfolio": {"credit": 9_000.0, "positions": self.positions}}

    def close_position_by_id(self, position_id, instrument_id):
        if self.fail_close:
            raise RuntimeError("eToro 500")
        self.closed.append((position_id, instrument_id))
        self.positions = [p for p in self.positions if p["positionID"] != position_id]


def _mirror(tmp_path, client, state=None):
    settings = make_settings(
        tmp_path,
        etoro_live_mirror_enabled=True,
        etoro_live_acknowledgement=LIVE_OPERATOR_ACKNOWLEDGEMENT,
    )
    logs = _Logs()
    return EtoroLiveMirrorService(
        settings=settings,
        client=client,
        runtime_state=state if state is not None else _State(),
        run_logs=logs,
        paper_trades=_PaperLedger(),
    ), logs


def test_fresh_rate_uses_the_exact_symbol_match() -> None:
    client = _Client(rates={"ETH": 2_650.5})
    assert fresh_rate(client, "eth") == 2_650.5
    assert fresh_rate(_Client(), "ETH") is None


def test_mirrored_position_closed_when_price_reaches_strategy_stop(tmp_path) -> None:
    client = _Client(rates={"AAPL": 94.9}, positions=[{"positionID": 7, "instrumentID": 1001}])
    mirror, logs = _mirror(tmp_path, client)
    remember_stop(mirror, "AAPL", 95.0, 1001)
    closed = check_backup_stops(mirror)
    assert client.closed == [(7, 1001)] and closed[0]["symbol"] == "AAPL"
    assert logs.events[-1][0] == "etoro_live_backup_stop_closed"
    assert json.loads(mirror.state.get(STOPS_KEY)) == {}


def test_position_above_its_stop_is_kept(tmp_path) -> None:
    client = _Client(rates={"AAPL": 99.0}, positions=[{"positionID": 7, "instrumentID": 1001}])
    mirror, _ = _mirror(tmp_path, client)
    remember_stop(mirror, "AAPL", 95.0, None)  # instrument id resolved at check time
    assert check_backup_stops(mirror) == [] and client.closed == []
    assert json.loads(mirror.state.get(STOPS_KEY))["AAPL"]["instrument_id"] == 1001


def test_unseen_entry_ages_out_and_no_price_never_closes(tmp_path) -> None:
    client = _Client(rates={}, positions=[{"positionID": 7, "instrumentID": 1001}])
    mirror, _ = _mirror(tmp_path, client)
    remember_stop(mirror, "AAPL", 95.0, 1001)
    assert check_backup_stops(mirror) == [] and client.closed == []  # no price: eToro's stop holds
    stops = json.loads(mirror.state.get(STOPS_KEY))
    stops["AAPL"]["recorded_at"] = (utc_now() - timedelta(hours=2)).isoformat()
    mirror.state.set(STOPS_KEY, json.dumps(stops))
    client.positions = []  # closed at eToro by its own stop or target
    check_backup_stops(mirror)
    assert json.loads(mirror.state.get(STOPS_KEY)) == {}


def test_failed_close_halts_new_entries_and_keeps_the_stop(tmp_path) -> None:
    client = _Client(
        rates={"AAPL": 90.0}, positions=[{"positionID": 7, "instrumentID": 1001}], fail_close=True
    )
    mirror, logs = _mirror(tmp_path, client)
    remember_stop(mirror, "AAPL", 95.0, 1001)
    check_backup_stops(mirror)
    assert mirror.state.get(HALTED_KEY) and "AAPL" in json.loads(mirror.state.get(STOPS_KEY))
    assert any(event == "etoro_live_backup_stop_close_failed" for event, _ in logs.events)


def test_etoro_status_codes_are_read_as_its_reference_lists_them() -> None:
    names = {code: EToroClient._normalize_order_status(code) for code in range(1, 13)}
    waiting = dict.fromkeys((1, 2, 5, 6, 11, 12), "submitted")
    done = {3: "filled", 4: "rejected", 7: "cancelled", 8: "cancelled"}
    assert names == {**waiting, **done, 9: "partially_filled", 10: "partially_filled"}
    assert EToroClient._normalize_order_status(None) == "submitted"


def test_an_accepted_close_is_never_taken_for_a_refusal() -> None:
    for code in range(1, 13):
        answer = SimpleNamespace(status=EToroClient._normalize_order_status(code))
        if code in {4, 7, 8, 9, 10}:
            with pytest.raises(RuntimeError):
                etoro_live_backup_stop.raise_if_refused(answer)
        else:
            etoro_live_backup_stop.raise_if_refused(answer)
    etoro_live_backup_stop.raise_if_refused(None)


@pytest.mark.parametrize("status", ["rejected", "cancelled", "partially_filled"])
def test_a_close_etoro_refuses_keeps_the_stop_and_is_tried_again(tmp_path, monkeypatch, status) -> None:
    """Until 2026-12-26 it was announced as closed and its stop was deleted."""

    monkeypatch.setattr(etoro_live_backup_stop, "CLOSE_RECHECK_SECONDS", 0)
    client = _Client(rates={"AAPL": 90.0}, positions=[{"positionID": 7, "instrumentID": 1001}])
    accept = client.close_position_by_id
    client.close_position_by_id = lambda *_a: SimpleNamespace(status=status)
    mirror, logs = _mirror(tmp_path, client)
    sent: list[str] = []
    mirror._notify = sent.append
    remember_stop(mirror, "AAPL", 95.0, 1001)
    check_backup_stops(mirror)
    assert "AAPL" in json.loads(mirror.state.get(STOPS_KEY)) and mirror.state.get(HALTED_KEY)
    assert not any(event == "etoro_live_backup_stop_closed" for event, _ in logs.events)
    assert sent and not any("closed AAPL" in text for text in sent)
    client.close_position_by_id = accept
    check_backup_stops(mirror)
    assert client.closed == [(7, 1001)] and "AAPL" not in json.loads(mirror.state.get(STOPS_KEY))


def test_mirror_entry_records_its_strategy_stop(tmp_path) -> None:
    from app.models.signal import Signal, SignalAction
    from app.models.trade import TradeOrder
    from app.performance.strategy_evidence import VERDICTS_KEY
    from tests.test_etoro_live_mirror import COPYABLE_METADATA, verdicts_cache

    client = _Client()
    client._instrument_cache_by_symbol = {"AAPL": {"instrument_id": 1001}}
    client.open_market_order_by_amount = lambda order, client_order_id=None: SimpleNamespace(
        order_id="e1", status="submitted"
    )
    state = _State()
    passing = {"momentum_breakout:1d": {"passed": True, "oos_expectancy_r": 0.05}}
    state.set(VERDICTS_KEY, verdicts_cache(passing))
    state.set("etoro_live:state", json.dumps({"last_equity": 10_000.0}))
    mirror, _ = _mirror(tmp_path, client, state=state)
    mirror.settings = mirror.settings.model_copy(update={"allowed_instruments": ["AAPL"]})
    order = TradeOrder(
        symbol="AAPL",
        amount_usd=5_000,
        leverage=1,
        proposed_price=100.0,
        stop_loss=95.0,
        take_profit=110.0,
        strategy_name="momentum_breakout",
        side="buy",
        metadata=dict(COPYABLE_METADATA),
    )
    signal = Signal(
        symbol="AAPL",
        strategy_name="momentum_breakout",
        action=SignalAction.BUY,
        rationale="t",
        metadata={"timeframe": "1d"},
    )
    proposal = SimpleNamespace(id="p1", order=order, signal=signal)
    assert mirror.mirror(
        proposal=proposal,
        primary_execution=SimpleNamespace(broker_order_id="a1"),
        primary_broker="alpaca",
    )
    assert json.loads(state.get(STOPS_KEY))["AAPL"]["stop"] == 95.0


def test_eth_test_closed_by_the_bot_at_the_strategy_stop(tmp_path) -> None:
    client = _Client(rates={})
    state = _State()
    state.set(REQUEST_KEY, json.dumps({"symbol": "ETH", "amount_usd": 1_000}))
    mirror, logs = _mirror(tmp_path, client, state=state)
    tester = EtoroLiveTestOrder(mirror=mirror, bars=_bars)
    opened = tester.run()  # rate 2,000, ATR 60 -> stop 1,910
    assert opened["stop_loss"] == 1_910.0
    client.positions = [
        {"positionID": 9, "instrumentID": 100001, "stopLossRate": 1_800.0, "openRate": 2_000.0}
    ]
    client.rates = {"ETH": 1_950.0}
    assert tester.run()["status"] == "open" and client.closed == []  # above the stop
    client.rates = {"ETH": 1_905.0}
    closed = tester.run()
    assert closed["close_reason"] == "bot_backup_stop" and client.closed == [(9, 100001)]


def test_malformed_read_keeps_every_stop(tmp_path) -> None:
    client = _Client(rates={"AAPL": 90.0}, positions=[{"positionID": 7, "instrumentID": 1001}])
    mirror, _ = _mirror(tmp_path, client)
    remember_stop(mirror, "AAPL", 95.0, 1001)
    stops = json.loads(mirror.state.get(STOPS_KEY))
    stops["AAPL"]["recorded_at"] = (utc_now() - timedelta(hours=2)).isoformat()
    mirror.state.set(STOPS_KEY, json.dumps(stops))
    client.fetch_raw_portfolio = lambda: {}
    assert check_backup_stops(mirror) is None and client.closed == []
    assert "AAPL" in json.loads(mirror.state.get(STOPS_KEY))


def test_eToro_prices_are_saved_for_the_scorecard(tmp_path) -> None:
    # Operator 2026-10-07: the scorecard's live P/L should use eToro's own price.
    from app.broker.etoro_live_backup_stop import MARKS_KEY

    client = _Client(rates={"AAPL": 104.0}, positions=[{"positionID": 7, "instrumentID": 1001}])
    mirror, _ = _mirror(tmp_path, client)
    remember_stop(mirror, "AAPL", 95.0, 1001)
    assert check_backup_stops(mirror) == []
    marks = json.loads(mirror.state.get(MARKS_KEY))
    assert marks["AAPL"]["rate"] == 104.0 and marks["AAPL"]["at"]


def test_eToro_positions_are_saved_as_eToro_reports_them(tmp_path) -> None:
    # Operator 2026-10-07: show the actual eToro trades and P/L on the scorecard.
    from app.broker.etoro_live_backup_stop import POSITIONS_KEY

    raw = {
        "positionID": 7,
        "instrumentID": 1001,
        "openRate": 100.5,
        "units": 9.9,
        "amount": 995.0,
        "totalFees": 0.0,
        "secret": "not copied",
    }
    client = _Client(rates={"AAPL": 104.0}, positions=[raw])
    mirror, _ = _mirror(tmp_path, client)
    remember_stop(mirror, "AAPL", 95.0, 1001)
    check_backup_stops(mirror)
    snap = json.loads(mirror.state.get(POSITIONS_KEY))
    assert snap["credit"] == 9_000.0 and snap["at"]
    (row,) = snap["positions"]
    assert row["symbol"] == "AAPL" and row["openRate"] == 100.5 and row["units"] == 9.9
    assert "secret" not in row  # only the whitelisted position fields
