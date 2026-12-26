"""The real-money trial of two unproven daily strategies (operator 2026-12-26): off by default,
and every limit it promises. A fake client records what would have been sent."""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest

from app.broker import etoro_live_trial as trial
from app.broker.etoro_live_backup_stop import MARKS_KEY, POSITIONS_KEY, STOPS_KEY, VALUE_KEY
from app.broker.etoro_live_mirror import HALTED_KEY, PAPER_ONLY_REASON, STATE_KEY
from app.broker.etoro_live_room import room_verdict
from app.broker.etoro_live_scorecard import SCORECARD_KEY
from app.broker.etoro_live_trial import LEDGER_KEY, STOPPED_KEY
from app.utils.time import utc_now
from tests.test_etoro_live_mirror import COPYABLE_METADATA, _Client, _mirror, _proposal, _run, _state

EQUITY = 10_000.0


class _TrialClient(_Client):
    """Adds what closing a trade needs: a price read and a close by position id."""

    def __init__(self, *, rates=None, **kwargs):
        super().__init__(**kwargs)
        self.rates = rates or {}

    def _request(self, _method, _path, params=None):
        symbol = (params or {}).get("internalSymbolFull")
        return {"items": [{"internalSymbolFull": symbol, "currentRate": self.rates.get(symbol, 0)}]}

    def close_position_by_id(self, position_id, instrument_id, **_kwargs):
        if self.fail:
            raise RuntimeError("eToro 500")
        self.closed.append(position_id)


def _account(cash=3_000.0, passing=(), **live):
    state = _state(passing=passing)
    state.set(STATE_KEY, json.dumps({"last_equity": EQUITY, "last_cash": cash, **live}))
    return state


def _order(symbol="AAPL", strategy="momentum_breakout", reason="exploration", tf="1d", **kwargs):
    metadata = {
        **copy.deepcopy(COPYABLE_METADATA),
        "backtest_validated": False,  # what these strategies' signals carry
        "paper_only": True,
        "paper_only_reason": reason,
        "timeframe": tf,
        **kwargs.pop("extra", {}),
    }
    return _proposal(symbol, strategy, tf, metadata=metadata, **kwargs)


def _service(tmp_path, *, leverage=2, **kwargs):
    return _mirror(tmp_path, etoro_live_trial_leverage=leverage, **kwargs)


def _ledger(*trades):
    """Ledger and scorecard records for (order id, position $, risk $, card) trades."""

    ledger = {
        f"p{oid}": {"symbol": "X", "position_usd": size, "risk_usd": risk, "order_id": oid}
        for oid, size, risk, _ in trades
    }
    return json.dumps(ledger), json.dumps({oid: card for oid, _, _, card in trades if card})


def _with(state, *trades):
    ledger, cards = _ledger(*trades)
    state.set(LEDGER_KEY, ledger)
    state.set(SCORECARD_KEY, cards)
    return state


def _closed(pnl, **extra):
    return {"symbol": "X", "status": "closed", "pnl_usd": pnl, **extra}


def _open(symbol="MSFT", size=1_000.0, stop=95.0, **extra):
    return {
        "symbol": symbol, "status": "open", "open_rate": 100.0, "stop_loss": stop,
        "notional_usd": size, "amount_usd": size / 2, "leverage": 2, "units": size / 100.0,
        "position_ids": [7], "instrument_id": 1004, **extra,
    }  # fmt: skip


def _reasons(logs):
    return logs.events[-1][1]["reasons"]


# -- the switch ----------------------------------------------------------------
@pytest.mark.parametrize("value", [0, 3, 5, 10, -2])
def test_off_by_default_and_for_any_other_value(tmp_path, value) -> None:
    client = _TrialClient()
    service, logs = _service(tmp_path, leverage=value, client=client, state=_account())
    assert _run(service, _order()) is None and client.orders == []
    assert _reasons(logs) == [PAPER_ONLY_REASON]


def test_the_default_setting_is_off(tmp_path) -> None:
    service, _ = _mirror(tmp_path, state=_account())
    assert service.settings.etoro_live_trial_leverage == 0
    assert trial.leverage(SimpleNamespace(etoro_live_trial_leverage=True)) == 0
    assert trial.leverage(SimpleNamespace(etoro_live_trial_leverage="2")) == 0
    assert trial.leverage(SimpleNamespace()) == 0


# -- what it opens -------------------------------------------------------------
@pytest.mark.parametrize(("leverage", "amount"), [(2, 500.0), (1, 1_000.0)])
def test_the_same_position_at_2x_or_outright(tmp_path, leverage, amount) -> None:
    client = _TrialClient()
    service, _ = _service(tmp_path, leverage=leverage, client=client, state=_account())
    record = _run(service, _order())
    # 0.5% of $10,000 at a stop 5% away = a $1,000 position; at 2x eToro's Amount is half of it.
    assert (client.orders[0].leverage, client.orders[0].amount_usd) == (leverage, amount)
    assert record["trial"] is True
    ledger = json.loads(service.state.get(LEDGER_KEY))["prop_AAPL"]
    assert (ledger["position_usd"], ledger["risk_usd"], ledger["order_id"]) == (1_000.0, 53.5, "et1")
    state = json.loads(service.state.get(STATE_KEY))
    assert state["open_notional"]["AAPL"]["cost_usd"] == 1_000.0
    assert state["last_cash"] == 3_000.0 - amount and not state["leverage_2x_done"]
    assert json.loads(service.state.get(STOPS_KEY))["AAPL"]["stop"] == 95.0
    card = json.loads(service.state.get(SCORECARD_KEY))["et1"]
    assert (card["notional_usd"], card["leverage"]) == (1_000.0, leverage)


def test_one_position_is_never_above_the_trials_size(tmp_path) -> None:
    client = _TrialClient()
    service, _ = _service(tmp_path, client=client, state=_account())
    _run(service, _order(stop=99.0))  # the ordinary copy would take 25% of equity: $2,500
    assert client.orders[0].amount_usd * 2 == trial.MAX_POSITIONS_USD


@pytest.mark.parametrize(
    "proposal",
    [
        _order(strategy="ema_trend_stack"),
        _order(tf="15m"),
        _order(extra={"timeframe": None}),
    ],
)
def test_only_the_two_daily_strategies(tmp_path, proposal) -> None:
    client = _TrialClient()
    service, logs = _service(tmp_path, client=client, state=_account())
    assert _run(service, proposal) is None and client.orders == []
    assert _reasons(logs) == [PAPER_ONLY_REASON]


def test_never_a_short(tmp_path) -> None:
    client = _TrialClient()
    service, logs = _service(tmp_path, client=client, state=_account())
    for proposal in (
        _order(side="sell", stop=105.0, target=90.0),
        _order(extra={"position_side": "short"}),
    ):
        assert _run(service, proposal) is None and client.orders == []
        assert "etoro_live_short_not_enabled" in _reasons(logs)


def test_a_strategy_that_passes_is_copied_the_ordinary_way(tmp_path) -> None:
    client = _TrialClient()
    state = _account(passing=("momentum_breakout:1d",))
    service, _ = _service(tmp_path, client=client, state=state)
    assert _run(service, _proposal())["trial"] is False  # not tagged paper-only
    assert client.orders[0].leverage == 1 and state.get(LEDGER_KEY) is None


# -- the rules that stay -------------------------------------------------------
def test_every_other_copy_rule_still_refuses(tmp_path) -> None:
    extended = {**COPYABLE_METADATA["entry_extension"], "return_20d_pct": 22.0}
    wait = {"trade_plan": {"timing_label": "wait"}}
    today = utc_now().date().isoformat()
    cases = [
        ("etoro_live_planner_not_buy_now", _order(extra=wait), {}, {}),
        ("etoro_live_extended_20d_rise", _order(extra={"entry_extension": extended}), {}, {}),
        ("etoro_live_stop_too_wide", _order(stop=90.0), {}, {}),
        ("etoro_live_daily_trade_cap", _order(), {"day": today, "trades_today": 3, "day_start_equity": EQUITY}, {}),
        ("etoro_live_daily_loss_stop", _order(), {"day": today, "day_start_equity": 10_600.0}, {}),
        ("etoro_live_exposure_cap", _order(), {"open_symbols": ["JPM"], "open_notional": {"JPM": {"cost_usd": 9_500.0}}}, {}),
        ("etoro_live_acknowledgement_missing", _order(), {}, {"etoro_live_acknowledgement": ""}),
        ("strategy_key_stopped", _order(), {}, {"paper_stopped_strategy_keys": ["momentum_breakout:1d"]}),
    ]  # fmt: skip
    for reason, proposal, live, settings in cases:
        client = _TrialClient()
        service, logs = _service(tmp_path, client=client, state=_account(**live), **settings)
        assert _run(service, proposal) is None and client.orders == [], reason
        assert _reasons(logs) == [reason]
    service, logs = _service(tmp_path, state=_account())
    service.state.set(HALTED_KEY, "{}")
    assert _run(service, _order()) is None and _reasons(logs) == ["etoro_live_mirror_halted"]


def test_a_strategy_losing_on_paper_is_not_copied(tmp_path) -> None:
    def ledger(*pnls, **extra):
        rows = [
            SimpleNamespace(
                strategy_name="momentum_breakout", timeframe="1d", side="buy",
                realized_pnl_usd=pnl, payload={"paper_only": True, **extra},
            )
            for pnl in pnls
        ]  # fmt: skip
        return SimpleNamespace(list=lambda limit=0: rows)

    for paper, reason in (
        (ledger(100.0, 50.0), "etoro_live_paper_record_too_few"),
        (ledger(100.0, -80.0, -60.0), "etoro_live_paper_record_not_positive"),
        # Winning shorts of the same name are another strategy's record.
        (ledger(100.0, 90.0, 80.0, position_side="short"), "etoro_live_paper_record_too_few"),
    ):
        service, logs = _service(tmp_path, state=_account(), paper_trades=paper)
        assert _run(service, _order()) is None and _reasons(logs) == [reason]
    service, _ = _service(tmp_path, state=_account(), paper_trades=ledger(100.0, 90.0, -80.0))
    assert _run(service, _order()) is not None


def test_papers_own_room_rules_are_untouched(tmp_path) -> None:
    service, _ = _service(tmp_path, state=_account())
    assert room_verdict(service, _order().order) is None


# -- its own limits ------------------------------------------------------------
def test_free_cash_only_and_spy_is_never_sold(tmp_path) -> None:
    spy = {"open_symbols": ["SPY"], "open_notional": {"SPY": {"cost_usd": 5_000.0}}}
    for cash, opened in ((599.0, False), (601.0, True), (None, False)):  # $500 margin + $100 kept
        client = _TrialClient()
        service, logs = _service(tmp_path, client=client, state=_account(cash=cash, **spy))
        assert (_run(service, _order()) is not None) is opened, cash
        assert client.closed == []
        if not opened:
            assert _reasons(logs) == ["etoro_live_insufficient_cash"]


def test_open_positions_stay_within_the_trials_size(tmp_path) -> None:
    for size, opened in ((1_000.0, True), (1_001.0, False)):
        state = _with(_account(), ("a", size, 50.0, _open(size=size)))
        service, logs = _service(tmp_path, state=state)
        assert (_run(service, _order()) is not None) is opened
        if not opened:
            assert _reasons(logs) == [trial.SIZE_CAP]


def test_a_trade_never_risks_more_than_is_left_of_the_loss_budget(tmp_path) -> None:
    for lost, position in ((0.0, 1_000.0), (-150.0, 934.58), (60.0, 1_000.0), (-190.0, None)):
        client = _TrialClient()
        state = _with(_account(), ("a", 1_000.0, 50.0, _closed(lost)))
        service, logs = _service(tmp_path, client=client, state=state)
        assert (_run(service, _order()) is not None) is (position is not None)
        if position is None:
            assert _reasons(logs) == [trial.NO_LOSS_ROOM]
        else:
            assert client.orders[0].amount_usd == round(position / 2, 2)
            assert position * 0.0535 <= 200.0 + min(lost, 0.0) + 0.01


def test_open_trades_count_at_their_stops(tmp_path) -> None:
    state = _with(_account(), ("a", 1_000.0, 50.0, _closed(-145.0)), ("b", 900.0, 48.0, _open(size=900.0)))
    service, logs = _service(tmp_path, state=state)
    assert trial.read_book(state).at_stops == pytest.approx(48.15)  # 5% + costs of $900
    assert _run(service, _order()) is None and _reasons(logs) == [trial.NO_LOSS_ROOM]


def test_fees_are_part_of_the_result(tmp_path) -> None:
    state = _with(
        _account(),
        ("a", 1_000.0, 50.0, _closed(-50.0, etoro_net_profit_usd=-51.0, etoro_fees_usd=2.0)),
        ("b", 1_000.0, 50.0, _closed(10.0, etoro_fees_usd=-3.0)),  # a dividend is not counted
        ("c", 1_000.0, 50.0, _open()),
    )
    state.set(POSITIONS_KEY, json.dumps({"positions": [{"positionID": 7, "totalFees": 4.0}]}))
    state.set(MARKS_KEY, json.dumps({"MSFT": {"rate": 98.0, "at": utc_now().isoformat()}}))
    book = trial.read_book(state)
    assert (book.realized, book.open_now) == (-43.0, -24.0)


# -- what goes wrong -----------------------------------------------------------
def test_an_order_that_times_out_counts_as_lost_and_open(tmp_path) -> None:
    service, _ = _service(tmp_path, client=_TrialClient(fail=True), state=_account())
    assert _run(service, _order()) is None and service.state.get(HALTED_KEY)
    book = trial.read_book(service.state)
    assert (book.realized, book.positions_usd) == (-53.5, 1_000.0)


def test_a_refused_order_is_no_trade(tmp_path) -> None:
    client = _TrialClient()
    client.open_market_order_by_amount = lambda *_a, **_k: SimpleNamespace(order_id="x", status="rejected")
    service, _ = _service(tmp_path, client=client, state=_account())
    assert _run(service, _order()) is None
    assert json.loads(service.state.get(LEDGER_KEY)) == {}


def test_what_cannot_be_read_opens_and_stops_nothing(tmp_path) -> None:
    for key, value in ((LEDGER_KEY, "{bad"), (SCORECARD_KEY, "{bad"), (LEDGER_KEY, "[1]"), (LEDGER_KEY, '{"p": {}}')):
        state = _with(_account(), ("a", 1_000.0, 50.0, _closed(-500.0)))
        state.set(key, value)
        client = _TrialClient()
        service, logs = _service(tmp_path, client=client, state=state)
        assert _run(service, _order()) is None and client.orders == []
        assert trial.UNKNOWN in _reasons(logs)
        assert trial.check_stop(service) == [] and state.get(STOPPED_KEY) is None
        assert state.get(key) == value  # never overwritten as empty
    state = _with(_account(), ("a", 1_000.0, 50.0, _closed(None)))
    service, logs = _service(tmp_path, state=state)
    assert _run(service, _order()) is None and _reasons(logs) == [trial.UNKNOWN]


# -- the permanent stop --------------------------------------------------------
def test_the_loss_stop_is_permanent(tmp_path) -> None:
    state = _with(_account(), ("a", 1_000.0, 50.0, _closed(-199.99)))
    service, _ = _service(tmp_path, state=state)
    trial.check_stop(service)
    assert state.get(STOPPED_KEY) is None
    _with(state, ("a", 1_000.0, 50.0, _closed(-200.0)))
    trial.check_stop(service)
    assert json.loads(state.get(STOPPED_KEY))["result_usd"] == -200.0
    # A restart, a changed setting and an emptied ledger do not bring it back.
    state.set(LEDGER_KEY, "{}")
    for leverage in (1, 2):
        client = _TrialClient()
        restarted, logs = _service(tmp_path, leverage=leverage, client=client, state=state)
        assert _run(restarted, _order()) is None and client.orders == []
        assert _reasons(logs) == [trial.STOPPED]


def _losing(rate=84.0):
    state = _with(_account(), ("a", 1_000.0, 50.0, _closed(-45.0)), ("b", 1_000.0, 50.0, _open()))
    state.set(MARKS_KEY, json.dumps({"MSFT": {"rate": rate, "at": utc_now().isoformat()}}))
    state.set(STOPS_KEY, json.dumps({"MSFT": {"stop": 95.0}}))
    return state


@pytest.mark.parametrize("leverage", [2, 0])  # switched off with a trade open: still protected
def test_an_open_loss_past_the_stop_closes_the_trial(tmp_path, leverage) -> None:
    client, state = _TrialClient(rates={"MSFT": 84.0}), _losing()
    service, _ = _service(tmp_path, leverage=leverage, client=client, state=state)
    service.market_open = lambda: False  # a thin quote outside the session ends nothing
    assert trial.check_stop(service) == [] and state.get(STOPPED_KEY) is None
    service.market_open = lambda: True
    assert trial.check_stop(service) == ["MSFT"] and client.closed == [7]
    card = json.loads(state.get(SCORECARD_KEY))["b"]
    assert (card["status"], card["exit_reason"], card["pnl_usd"]) == ("closed", "trial_stop", -160.0)
    assert json.loads(state.get(STOPS_KEY)) == {}
    assert trial.check_stop(service) == [] and client.closed == [7]  # once


def test_a_failed_close_is_tried_again(tmp_path) -> None:
    client, state = _TrialClient(rates={"MSFT": 84.0}, fail=True), _losing()
    service, _ = _service(tmp_path, client=client, state=state)
    service.market_open = lambda: True
    assert trial.check_stop(service) == [] and state.get(STOPPED_KEY)
    assert json.loads(state.get(SCORECARD_KEY))["b"]["status"] == "open"
    client.fail = False
    assert trial.check_stop(service) == ["MSFT"]


def test_a_stale_price_ends_nothing(tmp_path) -> None:
    state = _losing()
    state.set(MARKS_KEY, json.dumps({"MSFT": {"rate": 84.0, "at": "2026-12-01T15:00:00+00:00"}}))
    service, _ = _service(tmp_path, state=state)
    service.market_open = lambda: True
    assert trial.check_stop(service) == [] and state.get(STOPPED_KEY) is None


def test_only_the_trials_own_positions_are_closed(tmp_path) -> None:
    client, state = _TrialClient(rates={"MSFT": 84.0}), _losing()
    cards = json.loads(state.get(SCORECARD_KEY))
    cards["ordinary"] = _open("PYPL", position_ids=[99])
    state.set(SCORECARD_KEY, json.dumps(cards))
    service, _ = _service(tmp_path, client=client, state=state)
    service.market_open = lambda: True
    assert trial.check_stop(service) == ["MSFT"] and client.closed == [7]


def test_the_guard_runs_the_stop_every_minute(tmp_path) -> None:
    from app.broker.etoro_live_guard import run_live_checks

    state = _with(_account(), ("a", 1_000.0, 50.0, _closed(-250.0)))
    service, _ = _service(tmp_path, state=state)
    run_live_checks(service, None)
    assert state.get(STOPPED_KEY)


def test_the_account_value_counts_a_2x_position_without_the_loan(tmp_path) -> None:
    from app.broker.etoro_live_backup_stop import _save_value

    state = _account()
    service, _ = _service(tmp_path, state=state)
    position = {"positionID": 7, "instrumentID": 1004, "units": 10.0, "amount": 500.0, "openRate": 100.0, "leverage": 2}
    raw = {"clientPortfolio": {"credit": 1_000.0, "positions": [position]}}
    marks, stops = {"MSFT": {"rate": 103.0}}, {"MSFT": {"instrument_id": 1004}}
    _save_value(service, raw, [position], stops, None, marks)
    assert json.loads(state.get(VALUE_KEY))["points"][-1][1] == 1_530.0  # cash + margin + $30
