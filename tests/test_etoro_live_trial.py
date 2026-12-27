"""The real-money trial of two unproven daily strategies (operator 2026-12-26): off by default,
and every limit it promises. A fake client records what would have been sent."""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.broker import etoro_live_trial as trial
from app.broker.etoro_live_backup_stop import MARKS_KEY, POSITIONS_KEY, STOPS_KEY, VALUE_KEY
from app.broker.etoro_live_mirror import HALTED_KEY, PAPER_ONLY_REASON, STATE_KEY
from app.broker.etoro_live_room import room_verdict
from app.broker.etoro_live_scorecard import SCORECARD_KEY
from app.broker.etoro_live_trial import LEDGER_KEY, STOPPED_KEY
from app.utils.time import utc_now
from app.workflow.earnings_calendar import CACHE_KEY
from tests.test_etoro_live_mirror import (
    COPYABLE_METADATA,
    _Client,
    _mirror,
    _proposal,
    _run,
    _state,
)

EQUITY = 10_000.0
SESSION_OPEN = trial._session_open
SHIPPED_KEYS = trial.TRIAL_KEYS
KEYS = frozenset({"inside_bar_narrow_range_breakout:1d", "momentum_breakout:1d"})  # as first built


class _TrialClient(_Client):
    """Adds what closing a trade needs: a price read and a close by position id."""

    def __init__(self, *, rates=None, **kwargs):
        super().__init__(**kwargs)
        self.rates = rates or {}

    def _request(self, _method, _path, params=None):
        symbol = (params or {}).get("internalSymbolFull")
        return {"items": [{"internalSymbolFull": symbol, "currentRate": self.rates.get(symbol, 100.0)}]}

    def _search_instrument(self, symbol):
        return {"instrument_id": 1001}

    def close_position_by_id(self, position_id, instrument_id, **_kwargs):
        if self.fail:
            raise RuntimeError("eToro 500")
        self.closed.append(position_id)

    def fetch_raw_portfolio(self):
        left = [p for p in self.raw_positions if p.get("positionID") not in self.closed]
        return {"clientPortfolio": {"credit": 9_000.0, "positions": left}}


def _account(cash=3_000.0, passing=(), **live):
    state = _state(passing=passing)
    today = utc_now().date()
    later = {"status": "ok", "fetched_on": today.isoformat(), "last": None, "upcoming": [(today + timedelta(days=60)).isoformat()]}
    state.set(CACHE_KEY, json.dumps({"symbols": {name: later for name in ("AAPL", "MSFT", "NVDA")}}))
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
    kwargs.setdefault("client", _TrialClient())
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


LONG_AGO = "2026-12-01T15:00:00+00:00"


def _closed(pnl, **extra):
    """A closed trade; ``pnl`` is after the $3 of commissions on a $1,000 position."""

    pnl = None if pnl is None else pnl + 3.0
    return {"symbol": "X", "status": "closed", "pnl_usd": pnl, "closed_seen_at": LONG_AGO, **extra}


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


@pytest.mark.parametrize("leverage", [1, 2])
def test_the_switch_alone_buys_nothing(tmp_path, monkeypatch, leverage) -> None:
    monkeypatch.setattr(trial, "TRIAL_KEYS", SHIPPED_KEYS)  # both strategies failed on past prices
    assert SHIPPED_KEYS == frozenset()
    for strategy in ("momentum_breakout", "inside_bar_narrow_range_breakout"):
        client = _TrialClient()
        service, logs = _service(tmp_path, leverage=leverage, client=client, state=_account())
        assert _run(service, _order(strategy=strategy)) is None and client.orders == []
        assert _reasons(logs) == [PAPER_ONLY_REASON]


def test_the_default_setting_is_off(tmp_path) -> None:
    service, _ = _mirror(tmp_path, state=_account())
    assert service.settings.etoro_live_trial_leverage == 0
    assert trial.leverage(SimpleNamespace(etoro_live_trial_leverage=True)) == 0
    assert trial.leverage(SimpleNamespace(etoro_live_trial_leverage="2")) == 0
    assert trial.leverage(SimpleNamespace()) == 0


# -- what it opens -------------------------------------------------------------
@pytest.mark.parametrize(("leverage", "size"), [(2, 884.96), (1, 934.58)])
def test_a_position_at_2x_or_outright(tmp_path, leverage, size) -> None:
    client = _TrialClient()
    service, _ = _service(tmp_path, leverage=leverage, client=client, state=_account())
    record = _run(service, _order())
    # $50 lost at a stop 5% away with the costs in it (2x: ten nights' fees too); at 2x eToro's
    # Amount is half the position.
    amount = round(size / leverage, 2)
    assert (client.orders[0].leverage, client.orders[0].amount_usd) == (leverage, amount)
    assert record["trial"] is True
    ledger = json.loads(service.state.get(LEDGER_KEY))["prop_AAPL"]
    assert (ledger["position_usd"], ledger["risk_usd"], ledger["order_id"]) == (size, 50.0, "et1")
    state = json.loads(service.state.get(STATE_KEY))
    assert state["open_notional"]["AAPL"]["cost_usd"] == pytest.approx(size)
    assert state["last_cash"] == 3_000.0 - amount and not state["leverage_2x_done"]
    assert json.loads(service.state.get(STOPS_KEY))["AAPL"]["stop"] == 95.0
    card = json.loads(service.state.get(SCORECARD_KEY))["et1"]
    assert (card["notional_usd"], card["leverage"]) == (pytest.approx(size), leverage)


def test_one_position_is_never_above_the_trials_size(tmp_path) -> None:
    client = _TrialClient()
    service, _ = _service(tmp_path, client=client, state=_account())
    _run(service, _order(stop=99.0))  # the ordinary copy would take 25% of equity: $2,500
    assert client.orders[0].amount_usd * 2 == trial.MAX_TRADE_USD == 1_000.0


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
    today = utc_now().date().isoformat()
    cases = [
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
    for cash, opened in ((542.0, False), (543.0, True), (None, False)):  # $442 margin + $100 kept
        client = _TrialClient()
        service, logs = _service(tmp_path, client=client, state=_account(cash=cash, **spy))
        assert (_run(service, _order()) is not None) is opened, cash
        assert client.closed == []
        if not opened:
            assert _reasons(logs) == ["etoro_live_insufficient_cash"]


def test_open_positions_stay_within_the_trials_size(tmp_path) -> None:
    for size, opened in ((1_115.0, True), (1_116.0, False)):
        state = _with(_account(), ("a", size, 50.0, _open(size=size)))
        service, logs = _service(tmp_path, state=state)
        assert (_run(service, _order()) is not None) is opened
        if not opened:
            assert _reasons(logs) == [trial.SIZE_CAP]


def test_a_trade_never_risks_more_than_is_left_of_the_loss_budget(tmp_path) -> None:
    for lost, position in ((0.0, 884.96), (-160.0, 707.96), (60.0, 884.96), (-190.0, None)):
        client = _TrialClient()
        state = _with(_account(), ("a", 1_000.0, 50.0, _closed(lost)))
        service, logs = _service(tmp_path, client=client, state=state)
        assert (_run(service, _order()) is not None) is (position is not None)
        if position is None:
            assert _reasons(logs) == [trial.NO_LOSS_ROOM]
        else:
            assert client.orders[0].amount_usd == round(position / 2, 2)
            assert position * 0.0565 <= 200.0 + min(lost, 0.0) + 0.01


def test_open_trades_count_at_their_stops(tmp_path) -> None:
    state = _with(_account(), ("a", 1_000.0, 50.0, _closed(-141.0)), ("b", 900.0, 48.0, _open(size=900.0)))
    service, logs = _service(tmp_path, state=state)
    assert trial.read_book(state).at_stops == pytest.approx(48.15)  # 5% + costs of $900
    assert _run(service, _order()) is None and _reasons(logs) == [trial.NO_LOSS_ROOM]


def test_fees_are_part_of_the_result(tmp_path) -> None:
    state = _with(
        _account(),
        ("a", 1_000.0, 50.0, _closed(-50.0, etoro_net_profit_usd=-51.0, etoro_fees_usd=2.0)),
        ("b", 400.0, 50.0, _closed(10.0, etoro_fees_usd=-3.0)),  # a dividend is not counted
        ("c", 1_000.0, 50.0, _open()),
    )
    state.set(POSITIONS_KEY, json.dumps({"positions": [{"positionID": 7, "totalFees": 4.0}]}))
    state.set(MARKS_KEY, json.dumps({"MSFT": {"rate": 98.0, "at": utc_now().isoformat()}}))
    book = trial.read_book(state)
    # -51 less $2 of fees and $3 of commissions; +13 less the least commission, $1 each way.
    assert (book.realized, book.open_now) == (-56.0 + 11.0, -20.0 - 4.0 - 3.0)


# -- what goes wrong -----------------------------------------------------------
def test_an_order_that_times_out_counts_as_lost_and_open(tmp_path) -> None:
    service, _ = _service(tmp_path, client=_TrialClient(fail=True), state=_account())
    assert _run(service, _order()) is None and service.state.get(HALTED_KEY)
    book = trial.read_book(service.state)
    assert (book.realized, book.settled, book.positions_usd) == (-50.0, 0.0, 884.96)
    assert book.unconfirmed == ("AAPL",)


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
    state = _with(_account(), ("a", 1_000.0, 50.0, _closed(-199.99)), ("b", 200.0, 10.0, _open(size=200.0)))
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


@pytest.fixture(autouse=True)
def _in_session(monkeypatch):
    """The market opened an hour ago, whenever the tests run, and the trial has strategies to copy."""

    monkeypatch.setattr(trial, "TRIAL_KEYS", KEYS)
    monkeypatch.setattr(trial, "_session_open", lambda: utc_now() - timedelta(hours=1))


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


# -- what the team's review of 2026-12-26 found ---------------------------------
def _in_market(service, open_=True):
    service.market_open = lambda: open_
    sent: list[str] = []
    service._notify = sent.append
    return sent


def test_the_inside_bar_key_is_copied_and_its_15_minute_version_is_not(tmp_path) -> None:
    rows = [
        SimpleNamespace(strategy_name="inside_bar_narrow_range_breakout", timeframe="1d", side="buy",
                        realized_pnl_usd=pnl, payload={"paper_only": True}) for pnl in (500.0, 500.0, -190.0)
    ]  # fmt: skip
    paper = SimpleNamespace(list=lambda limit=0: rows)
    for tf, opened in (("1d", True), ("15m", False)):
        service, _ = _service(tmp_path, state=_account(), paper_trades=paper)
        order = _order(strategy="inside_bar_narrow_range_breakout", tf=tf)
        assert (_run(service, order) is not None) is opened


def test_the_buy_now_label_is_set_aside_for_the_trial_alone(tmp_path) -> None:
    wait = {"trade_plan": {"timing_label": "watchlist"}}
    service, _ = _service(tmp_path, state=_account())
    assert _run(service, _order(extra=wait)) is not None
    service, logs = _service(tmp_path, state=_account(passing=("momentum_breakout:1d",)))
    metadata = {**copy.deepcopy(COPYABLE_METADATA), **wait}
    assert _run(service, _proposal(metadata=metadata)) is None
    assert _reasons(logs) == ["etoro_live_planner_not_buy_now"]


def test_a_retired_strategy_and_spy_are_refused(tmp_path, monkeypatch) -> None:
    service, logs = _service(tmp_path, state=_account())
    assert _run(service, _order("SPY")) is None and trial.NOT_SPY in _reasons(logs)
    retired = "etf_mega_cap_relative_strength_rotation"
    monkeypatch.setattr(trial, "TRIAL_KEYS", frozenset({f"{retired}:1d"}))
    service, logs = _service(tmp_path, state=_account())
    assert _run(service, _order(strategy=retired)) is None and "strategy_retired" in _reasons(logs)


@pytest.mark.parametrize(
    ("record", "reason"),
    [
        ({"upcoming": [5]}, trial.EARNINGS_DUE),
        ({"upcoming": [60]}, None),
        ({"upcoming": [], "last": -20}, trial.EARNINGS_UNKNOWN),  # the next date is not known
        ({"upcoming": [60], "fetched": -90}, trial.EARNINGS_UNKNOWN),
        (None, trial.EARNINGS_UNKNOWN),
    ],
)
def test_no_entry_before_earnings_or_with_the_date_unknown(tmp_path, record, reason) -> None:
    today, state = utc_now().date(), _account()

    def day(offset):
        return None if offset is None else (today + timedelta(days=offset)).isoformat()

    symbols = {} if record is None else {
        "AAPL": {"status": "ok", "fetched_on": day(record.get("fetched", 0)), "last": day(record.get("last")),
                 "upcoming": [day(offset) for offset in record["upcoming"]]}
    }  # fmt: skip
    state.set(CACHE_KEY, json.dumps({"symbols": symbols}))
    service, logs = _service(tmp_path, state=state)
    assert (_run(service, _order()) is not None) is (reason is None)
    if reason:
        assert _reasons(logs) == [reason]
    state.set(CACHE_KEY, "{bad")
    assert trial.earnings_blocker(state, "AAPL") == trial.EARNINGS_UNKNOWN


def test_no_other_order_reaches_the_earnings_and_price_checks(tmp_path, monkeypatch) -> None:
    """Earnings dates decide nothing outside the trial (tests/test_event_risk_shadow.py)."""

    def never(*_a, **_k):
        raise AssertionError("read for an ordinary order")

    for name in ("earnings_blocker", "price_blocker"):
        monkeypatch.setattr(trial, name, never)
    for leverage in (0, 1, 2):  # an ordinary copy, whatever the trial's setting
        client = _TrialClient()
        state = _account(passing=("momentum_breakout:1d",))
        service, _ = _service(tmp_path, leverage=leverage, client=client, state=state)
        assert _run(service, _proposal()) is not None and len(client.orders) == 1
    client = _TrialClient()  # a paper-only order with the trial off
    service, logs = _service(tmp_path, leverage=0, client=client, state=_account())
    assert _run(service, _order()) is None and _reasons(logs) == [PAPER_ONLY_REASON]


@pytest.mark.parametrize(
    ("rate", "reason"),
    [(101.1, trial.PRICE_MOVED), (100.9, None), (95.0, trial.PRICE_MOVED), (0.0, trial.PRICE_UNKNOWN)],
)
def test_etoros_own_price_is_checked_before_anything_is_written(tmp_path, rate, reason) -> None:
    client = _TrialClient(rates={"AAPL": rate})
    service, logs = _service(tmp_path, client=client, state=_account())
    assert (_run(service, _order()) is not None) is (reason is None)
    if reason:
        assert _reasons(logs) == [reason] and client.orders == []
        assert service.state.get(LEDGER_KEY) is None  # a failed lookup uses up nothing


def test_a_refusal_by_etoro_leaves_the_ordinary_copies_running(tmp_path) -> None:
    client = _TrialClient()

    def refuse(*_a, **_k):
        raise RuntimeError("eToro request failed with status 400")

    client.open_market_order_by_amount = refuse
    service, logs = _service(tmp_path, client=client, state=_account())
    sent = _in_market(service)
    assert _run(service, _order()) is None
    assert service.state.get(HALTED_KEY) is None and json.loads(service.state.get(LEDGER_KEY)) == {}
    assert logs.events[-1][0] == "etoro_live_trial_refused" and len(sent) == 1
    ordinary, _ = _service(tmp_path, client=client, state=_account(passing=("momentum_breakout:1d",)))
    assert _run(ordinary, _proposal()) is None and ordinary.state.get(HALTED_KEY)  # as before


@pytest.mark.parametrize("step", ["state", "backup stop"])
def test_a_failed_save_before_the_order_is_no_trade(tmp_path, monkeypatch, step) -> None:
    from app.broker import etoro_live_backup_stop

    client = _TrialClient()
    service, _ = _service(tmp_path, client=client, state=_account())

    def fail(*_args):
        raise RuntimeError("database")

    if step == "state":
        service._save = fail
    else:
        monkeypatch.setattr(etoro_live_backup_stop, "remember_stop", fail)
    with pytest.raises(RuntimeError):
        _run(service, _order())
    assert client.orders == [] and json.loads(service.state.get(LEDGER_KEY)) == {}


def test_a_link_that_was_not_saved_is_found_by_the_proposal(tmp_path, monkeypatch) -> None:
    def fail(*_a, **_k):
        raise RuntimeError("database")

    monkeypatch.setattr(trial, "attach_order", fail)
    service, _ = _service(tmp_path, state=_account())
    assert _run(service, _order()) is not None  # the trade itself stands
    monkeypatch.undo()
    assert "order_id" not in json.loads(service.state.get(LEDGER_KEY))["prop_AAPL"]
    book = trial.read_book(service.state)
    assert (book.realized, book.unconfirmed, book.at_stops > 0) == (0.0, (), True)


@pytest.mark.parametrize(
    "card",
    [
        _closed(None),  # sold, but no price could be read
        _closed(-150.0, closed_seen_at=None),
    ],
)
def test_a_result_that_is_not_final_never_ends_the_trial(tmp_path, card) -> None:
    state = _with(_account(), ("a", 1_000.0, 60.0, _closed(-150.0)), ("b", 1_000.0, 60.0, card))
    service, _ = _service(tmp_path, state=state)
    _in_market(service)
    assert trial.read_book(state).realized <= -200.0  # the next trade's size counts it as lost
    trial.check_stop(service)
    assert state.get(STOPPED_KEY) is None


def test_an_estimate_is_final_after_half_an_hour_or_with_etoros_figure(tmp_path) -> None:
    just_now = utc_now().isoformat()
    for extra, stopped in (({}, False), ({"etoro_net_profit_usd": -157.0}, True)):
        card = _closed(-157.0, **{"closed_seen_at": just_now, **extra})
        state = _with(_account(), ("a", 1_000.0, 60.0, _closed(-45.0)), ("b", 1_000.0, 60.0, card))
        service, _ = _service(tmp_path, state=state)
        _in_market(service)
        trial.check_stop(service)
        assert bool(state.get(STOPPED_KEY)) is stopped


def test_a_gain_that_is_not_final_yet_still_counts_against_the_stop(tmp_path) -> None:
    now = utc_now().isoformat()
    sold = _closed(80.0, closed_seen_at=now)
    lost = _closed(-53.0, closed_seen_at=now, etoro_net_profit_usd=-50.0)
    trades = (("a", 1_000.0, 60.0, _closed(-150.0)), ("b", 1_000.0, 60.0, sold), ("c", 1_000.0, 60.0, lost))
    state = _with(_account(), *trades)
    service, _ = _service(tmp_path, state=state)
    _in_market(service)
    trial.check_stop(service)
    book = trial.read_book(state)
    assert (book.settled, book.known) == (-203.0, -123.0) and state.get(STOPPED_KEY) is None


def test_a_timed_out_order_blocks_size_but_does_not_end_the_trial(tmp_path) -> None:
    state = _with(_account(), ("a", 1_000.0, 60.0, _closed(-150.0)), ("b", 1_000.0, 60.0, None))
    service, _ = _service(tmp_path, state=state)
    _in_market(service)
    trial.check_stop(service)
    book = trial.read_book(state)
    assert state.get(STOPPED_KEY) is None and (book.realized, book.settled) == (-210.0, -150.0)


def test_the_stop_is_told_once_and_names_an_order_etoro_never_confirmed(tmp_path) -> None:
    state = _with(_account(), ("a", 1_000.0, 60.0, _closed(-205.0)), ("b", 1_000.0, 60.0, None))
    service, _ = _service(tmp_path, state=state)
    sent = _in_market(service)
    trial.check_stop(service)
    trial.check_stop(service)
    assert len(sent) == 1 and "stopped for good" in sent[0] and "about $20" in sent[0]
    assert "never confirmed the order for X" in sent[0]


def test_a_used_up_budget_ends_the_trial_instead_of_leaving_it_idle(tmp_path) -> None:
    for lost, stopped in ((-194.0, False), (-196.0, True)):
        state = _with(_account(), ("a", 1_000.0, 60.0, _closed(lost)))
        service, _ = _service(tmp_path, state=state)
        _in_market(service, False)
        trial.check_stop(service)
        assert bool(state.get(STOPPED_KEY)) is stopped


def test_an_open_gain_does_not_hide_a_final_loss_nor_raise_the_budget(tmp_path) -> None:
    state = _with(_account(), ("a", 1_000.0, 60.0, _closed(-201.0)), ("b", 1_000.0, 60.0, _open()))
    state.set(MARKS_KEY, json.dumps({"MSFT": {"rate": 120.0, "at": utc_now().isoformat()}}))
    service, _ = _service(tmp_path, state=state)
    _in_market(service)
    trial.check_stop(service)
    assert state.get(STOPPED_KEY)
    assert trial.stake(trial.Book(realized=500.0), 10_000.0, 25.0) == 788.95  # $200 at 25.35%


def test_no_close_while_the_market_is_shut(tmp_path) -> None:
    client, state = _TrialClient(), _losing()
    cards = json.loads(state.get(SCORECARD_KEY))
    cards["a"]["pnl_usd"] = -300.0
    state.set(SCORECARD_KEY, json.dumps(cards))
    service, _ = _service(tmp_path, client=client, state=state)
    _in_market(service, False)
    assert trial.check_stop(service) == [] and state.get(STOPPED_KEY) and client.closed == []
    _in_market(service)
    assert trial.check_stop(service) == ["MSFT"]


def test_a_price_from_before_the_open_or_hours_old_is_not_used(tmp_path, monkeypatch) -> None:
    state = _losing()
    service, _ = _service(tmp_path, state=state)
    _in_market(service)
    monkeypatch.setattr(trial, "_session_open", lambda: utc_now() + timedelta(seconds=1))
    assert trial.check_stop(service) == [] and state.get(STOPPED_KEY) is None
    monkeypatch.setattr(trial, "_session_open", lambda: utc_now() - timedelta(hours=5))
    old = (utc_now() - timedelta(hours=2)).isoformat()
    state.set(MARKS_KEY, json.dumps({"MSFT": {"rate": 84.0, "at": old}}))
    assert trial.check_stop(service) == [] and state.get(STOPPED_KEY) is None


def test_the_session_opens_at_half_past_nine_in_new_york(monkeypatch) -> None:
    for now, opened in (("2026-12-28T15:00", "2026-12-28T14:30"), ("2026-07-06T14:00", "2026-07-06T13:30")):
        monkeypatch.setattr(trial, "utc_now", lambda now=now: datetime.fromisoformat(now + "+00:00"))
        assert SESSION_OPEN() == datetime.fromisoformat(opened + "+00:00")


def test_pending_and_never_filled_orders(tmp_path) -> None:
    pending = {**_open(), "status": "pending_fill", "open_rate": None, "signal_price": 100.0, "position_ids": None}
    book = trial.read_book(_with(_account(), ("a", 1_000.0, 60.0, pending)))
    assert (book.positions_usd, book.at_stops) == (1_000.0, 53.5)
    book = trial.read_book(_with(_account(), ("a", 1_000.0, 60.0, {**pending, "status": "not_filled"})))
    assert book == trial.Book()
    book = trial.read_book(_with(_account(), ("a", 1_000.0, 60.0, _closed(-10.0))))
    assert book.positions_usd == 0.0  # a closed trade frees its size


def test_a_missing_etoro_figure_reads_as_the_prices_loss(tmp_path) -> None:
    card = _closed(-100.0, etoro_net_profit_usd=0.0)  # eToro's row carried no profit
    assert trial.read_book(_with(_account(), ("a", 1_000.0, 60.0, card))).realized == -100.0


def test_an_ordinary_copy_never_takes_the_account_past_its_equity_beside_a_2x_trade(tmp_path) -> None:
    # $5,900 of SPY, a $2,000 trial position on $1,000 of margin, $1,100 elsewhere, $2,000 of cash.
    held = {"SPY": 5_900.0, "MSFT": 2_000.0, "JPM": 1_100.0}
    live = {
        "open_symbols": list(held),
        "open_notional": {name: {"cost_usd": cost, "units": cost / 100.0} for name, cost in held.items()},
    }
    # Room up to the equity: $1,000. The cash alone covers more, so no SPY would be sold for a copy.
    for trial_open, fits in ((True, {1_000.0: True, 1_001.0: False}), (False, {2_500.0: True})):
        state = _account(cash=2_000.0, passing=("momentum_breakout:1d",), **live)
        if trial_open:
            _with(state, ("b", 2_000.0, 100.0, _open(size=2_000.0)))
        at = utc_now().isoformat()  # SPY is in profit, so a copy may sell it
        lots = [{"symbol": "SPY", "units": 59.0, "openRate": 99.0}]
        state.set("etoro_live:positions", json.dumps({"positions": lots}))
        state.set("etoro_live:marks", json.dumps({"SPY": {"rate": 100.0, "at": at}}))
        service, _ = _service(tmp_path, state=state, etoro_live_spy_reserve_enabled=True)
        for size, fit in fits.items():
            amount, short = service._copy_amount(service._state(), size)
            assert (amount == size, short) == (fit, [] if fit else ["etoro_live_exposure_cap"])


def test_a_close_etoro_rejects_stays_open_and_is_told_once(tmp_path) -> None:
    client, state = _TrialClient(rates={"MSFT": 84.0}), _losing()
    client.close_position_by_id = lambda *_a, **_k: SimpleNamespace(status="rejected")
    service, _ = _service(tmp_path, client=client, state=state)
    sent = _in_market(service)
    for _ in range(3):
        assert trial.check_stop(service) == []
    assert json.loads(state.get(SCORECARD_KEY))["b"]["status"] == "open"
    assert json.loads(state.get(STOPS_KEY))["MSFT"]  # the backup stop still guards it
    assert sum("couldn't close MSFT" in text for text in sent) == 1


def test_what_paper_messages_say_about_etoro() -> None:
    assert trial.paper_only_note(SimpleNamespace(etoro_live_trial_leverage=0)) == "not copied to eToro"
    assert "trial" in trial.paper_only_note(SimpleNamespace(etoro_live_trial_leverage=1))
