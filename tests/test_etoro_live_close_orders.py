"""A real-money sale is followed until the position has left eToro's list: until then the stop
stays, the trade stays open and no second sale is sent while the first can still go through."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.broker.etoro_client import EToroClient
from app.broker.etoro_live_backup_stop import STOPS_KEY, check_backup_stops, remember_stop
from app.broker.etoro_live_close_orders import CLOSE_ORDERS_KEY, STUCK_MINUTES, UNCONFIRMED_MINUTES
from app.broker.etoro_live_exit_copy import KILL_SWITCH_KEY, copy_paper_exits
from app.broker.etoro_live_guard import run_live_checks
from app.broker.etoro_live_mirror import HALTED_KEY
from app.broker.etoro_live_scorecard import SCORECARD_KEY, update_scorecard
from app.broker.etoro_rate_limit import EToroRateLimitError
from app.utils.time import utc_now
from tests.conftest import make_settings
from tests.test_etoro_live_backup_stop import _Client, _mirror
from tests.test_etoro_live_exit_copy import _open_trade

ORDERS = "app.broker.etoro_live_close_orders"
WAITING, ENDED = (1, 2, 5, 6, 11, 12), (4, 7, 8, 9, 10)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """The sales' own clock: every guard tick (``_tick``) is a minute later than the last."""

    now = SimpleNamespace(offset=timedelta(0))
    monkeypatch.setattr(f"{ORDERS}.utc_now", lambda: utc_now() + now.offset)
    monkeypatch.setattr("app.broker.etoro_live_backup_stop.CLOSE_RECHECK_SECONDS", 0.0)
    monkeypatch.setattr(f"{ORDERS}.FIRST_LOOK_SECONDS", -1)
    return now


def _tick(clock, step, times=1, minutes=1):
    for _ in range(times):
        clock.offset += timedelta(minutes=minutes)
        step()


class _SlowClient(_Client):
    """Accepts a sale without finishing it: ``settle`` takes the position off the list, ``status``
    is what the order lookup answers (None: the lookup fails)."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.status, self.lookups, self.unreadable = 2, [], False

    def close_position_by_id(self, position_id, instrument_id):
        if self.fail_close:
            raise self.fail_close if isinstance(self.fail_close, Exception) else RuntimeError("eToro 500")
        self.closed.append((position_id, instrument_id))
        return SimpleNamespace(order_id=str(900 + len(self.closed)), status="submitted")

    def fetch_close_order(self, order_id):
        self.lookups.append(order_id)
        if self.status is None:
            raise RuntimeError("Broker request failed with status 403")
        return {"orderID": order_id, "statusID": self.status}

    def fetch_raw_portfolio(self):
        return {} if self.unreadable else super().fetch_raw_portfolio()

    def settle(self):
        self.positions = []


class _Notes:
    def __init__(self):
        self.sent = []

    def send_text(self, text):
        self.sent.append(text)


def _setup(tmp_path, rate=94.0):
    client = _SlowClient(
        rates={"AAPL": rate}, positions=[{"positionID": 7, "instrumentID": 1001, "stopLossRate": 90.0}]
    )
    mirror, logs = _mirror(tmp_path, client)
    mirror.notifier = notes = _Notes()
    mirror.market_open = lambda: True
    paper = {"held": {"AAPL"}, "open": True}
    mirror.paper_reader = lambda: (paper["open"], set(paper["held"]))
    _open_trade(mirror)
    return mirror, client, paper, notes, logs


def _card(mirror):
    return json.loads(mirror.state.get(SCORECARD_KEY))["e1"]


def _stops(mirror):
    return json.loads(mirror.state.get(STOPS_KEY) or "{}")


def _orders(mirror):
    return json.loads(mirror.state.get(CLOSE_ORDERS_KEY) or "{}")


def _paper_exit(mirror, paper):
    """Paper is seen open, then flat twice: the second flat read sends the sale."""

    copy_paper_exits(mirror)
    paper["held"] = set()
    copy_paper_exits(mirror)
    return copy_paper_exits(mirror)


@pytest.mark.parametrize("status", WAITING)
def test_an_accepted_sale_keeps_the_stop_until_the_position_is_gone(tmp_path, status) -> None:
    mirror, client, _, notes, _ = _setup(tmp_path)
    client.status = status
    for _ in range(4):  # still listed: one sale only, and nothing is booked
        assert check_backup_stops(mirror) == [] and update_scorecard(mirror, []) in (0, 1)
        assert client.closed == [(7, 1001)] and "AAPL" in _stops(mirror)
        assert _card(mirror)["status"] == "open"
    assert client.lookups == [901, 901, 901] and notes.sent == [] and not mirror.state.get(HALTED_KEY)
    client.settle()
    closes = check_backup_stops(mirror)
    assert [c["symbol"] for c in closes] == ["AAPL"] and closes[0]["position_ids"] == [7]
    update_scorecard(mirror, closes)
    card = _card(mirror)
    assert (card["status"], card["exit_reason"], card["close_rate"]) == ("closed", "bot_backup_stop", 94.0)
    assert _stops(mirror) == {} and _orders(mirror) == {} and client.closed == [(7, 1001)]
    assert len(notes.sent) == 1 and "backup stop closed AAPL at about 94.00" in notes.sent[0]
    assert check_backup_stops(mirror) in (None, []) and len(notes.sent) == 1  # told once


@pytest.mark.parametrize("status", ENDED)
def test_an_ended_order_with_the_position_still_open_is_sold_again(tmp_path, status) -> None:
    mirror, client, _, _, _ = _setup(tmp_path)
    check_backup_stops(mirror)
    client.status = status
    assert check_backup_stops(mirror) == [] and client.closed == [(7, 1001)] * 2
    assert _orders(mirror)["7"]["order_id"] == "902" and "AAPL" in _stops(mirror)


def test_a_filled_order_gets_a_minute_for_the_list_to_catch_up(tmp_path) -> None:
    mirror, client, _, _, _ = _setup(tmp_path)
    check_backup_stops(mirror)
    client.status = 3
    assert check_backup_stops(mirror) == [] and client.closed == [(7, 1001)]
    check_backup_stops(mirror)  # still listed a minute later: sell what is there
    assert client.closed == [(7, 1001)] * 2


def test_an_unreadable_list_is_never_taken_for_gone(tmp_path) -> None:
    mirror, client, paper, _, _ = _setup(tmp_path, rate=103.0)
    assert _paper_exit(mirror, paper) == [] and client.closed == [(7, 1001)]
    client.unreadable, client.status = True, 4
    assert copy_paper_exits(mirror) == [] and client.closed == [(7, 1001)]
    assert _card(mirror)["status"] == "open" and "AAPL" in _stops(mirror)


def test_the_paper_exit_is_booked_when_the_position_has_gone(tmp_path) -> None:
    mirror, client, paper, notes, _ = _setup(tmp_path, rate=103.0)
    assert _paper_exit(mirror, paper) == []
    assert copy_paper_exits(mirror) == [] and client.closed == [(7, 1001)]
    assert _card(mirror)["status"] == "open" and "AAPL" in _stops(mirror) and notes.sent == []
    client.settle()
    assert [c["symbol"] for c in copy_paper_exits(mirror)] == ["AAPL"]
    assert _card(mirror)["exit_reason"] == "paper_exit" and _card(mirror)["realized_r"] == 0.6
    assert _stops(mirror) == {} and _orders(mirror) == {} and client.closed == [(7, 1001)]
    assert len(notes.sent) == 1 and "because the paper bot exited it" in notes.sent[0]


def test_a_sale_that_finishes_after_the_close_of_the_market_keeps_its_reason(tmp_path) -> None:
    mirror, client, paper, _, _ = _setup(tmp_path, rate=103.0)
    _paper_exit(mirror, paper)
    paper["open"] = False  # the exit copy sleeps; the scorecard sees the position go
    client.settle()
    assert copy_paper_exits(mirror) == [] and update_scorecard(mirror, []) == 1
    assert _card(mirror)["exit_reason"] == "paper_exit" and _orders(mirror) == {}


def test_the_stop_does_not_sell_again_while_the_paper_exit_is_under_way(tmp_path, monkeypatch, clock) -> None:
    mirror, client, paper, _, _ = _setup(tmp_path, rate=103.0)
    _paper_exit(mirror, paper)
    client.rates["AAPL"] = 94.0  # now under the stop
    for _ in range(3):
        run_live_checks(mirror, None)
    assert client.closed == [(7, 1001)]
    client.status = 4  # refused after all: the stop still guards it, and sells, once a tick
    monkeypatch.setattr(f"{ORDERS}.FIRST_LOOK_SECONDS", 30)
    _tick(clock, lambda: run_live_checks(mirror, None))
    assert len(client.closed) == 2 and _orders(mirror)["7"]["why"] == "bot_backup_stop"


def test_an_order_etoro_cannot_find_is_sent_again_after_a_while(tmp_path, clock) -> None:
    mirror, client, _, notes, _ = _setup(tmp_path)
    check_backup_stops(mirror)
    client.status = None
    mirror.market_open = lambda: False
    _tick(clock, lambda: check_backup_stops(mirror), times=600)
    assert client.closed == [(7, 1001)] and notes.sent == []  # it may be queued for the open
    mirror.market_open = lambda: True
    _tick(clock, lambda: check_backup_stops(mirror), times=UNCONFIRMED_MINUTES - 2)
    assert client.closed == [(7, 1001)]  # unknown is not a reason to sell twice at once
    _tick(clock, lambda: check_backup_stops(mirror), times=2)
    assert client.closed == [(7, 1001)] * 2 and "can't say what became of it" in notes.sent[0]


def test_a_slow_order_is_reported_and_then_given_up_on(tmp_path, clock) -> None:
    mirror, client, _, notes, _ = _setup(tmp_path)
    check_backup_stops(mirror)
    _tick(clock, lambda: check_backup_stops(mirror), times=STUCK_MINUTES - 1)
    assert client.closed == [(7, 1001)] and len(notes.sent) == 1
    assert "still open" in notes.sent[0] and "Dubai" in notes.sent[0]
    _tick(clock, lambda: check_backup_stops(mirror), times=2)
    assert client.closed == [(7, 1001)] * 2 and not mirror.state.get(HALTED_KEY)
    _tick(clock, lambda: check_backup_stops(mirror), times=STUCK_MINUTES + 1)
    assert len(client.closed) == 3 and "sale_not_going_through:AAPL" in mirror.state.get(HALTED_KEY)


@pytest.mark.parametrize("status", [4, 3])
def test_sales_that_keep_failing_halt_new_trades_and_are_told_hourly(tmp_path, clock, status) -> None:
    mirror, client, _, notes, _ = _setup(tmp_path)
    client.status = status
    check_backup_stops(mirror)
    _tick(clock, lambda: check_backup_stops(mirror), times=2)
    assert "didn't go through" in notes.sent[0] and "PAPER" not in notes.sent[0]
    _tick(clock, lambda: check_backup_stops(mirror), times=118)
    assert "sale_not_going_through:AAPL" in mirror.state.get(HALTED_KEY) and "AAPL" in _stops(mirror)
    assert 3 <= len(notes.sent) <= 4  # the first, the halt, then once an hour
    assert len(client.closed) > 50  # and it never stops trying to sell


def test_nothing_is_sent_again_while_the_market_is_shut(tmp_path, clock) -> None:
    mirror, client, _, notes, _ = _setup(tmp_path)
    client.status, mirror.market_open = 4, lambda: False
    _tick(clock, lambda: check_backup_stops(mirror), times=600)
    assert client.closed == [(7, 1001)] and notes.sent == [] and "AAPL" in _stops(mirror)
    mirror.market_open = lambda: True
    _tick(clock, lambda: check_backup_stops(mirror))
    assert client.closed == [(7, 1001)] * 2


def test_a_refused_second_sale_keeps_the_first_orders_number(tmp_path, clock) -> None:
    mirror, client, _, _, _ = _setup(tmp_path)
    check_backup_stops(mirror)
    client.status = None
    client.fail_close = RuntimeError("status 400: a close order for this position exists")
    _tick(clock, lambda: check_backup_stops(mirror), times=UNCONFIRMED_MINUTES + 1)
    assert "backup_stop_close_failed:AAPL" in mirror.state.get(HALTED_KEY)
    assert _orders(mirror)["7"]["order_id"] == "901" and "AAPL" in _stops(mirror)
    client.settle()  # the first one fills after all
    assert [c["symbol"] for c in check_backup_stops(mirror)] == ["AAPL"]


def _history(client, *rows):
    client.fetch_trade_history = lambda *a, **k: [{"positionId": 7, **row} for row in rows]


def _opened_days_ago(mirror):
    cards = json.loads(mirror.state.get(SCORECARD_KEY))
    cards["e1"]["opened_at"] = (utc_now() - timedelta(days=5)).isoformat()
    mirror.state.set(SCORECARD_KEY, json.dumps(cards))
    stops = _stops(mirror)
    stops["AAPL"]["recorded_at"] = cards["e1"]["opened_at"]
    mirror.state.set(STOPS_KEY, json.dumps(stops))


def test_a_failed_stop_sale_is_forgotten_when_the_price_recovers(tmp_path, clock) -> None:
    mirror, client, _, notes, _ = _setup(tmp_path)
    _opened_days_ago(mirror)
    client.status = 4
    run_live_checks(mirror, None)
    client.rates["AAPL"] = 97.0  # back above the stop before it was sold again
    _tick(clock, lambda: run_live_checks(mirror, None))
    assert _orders(mirror)["7"]["dead"] and client.closed == [(7, 1001)]
    assert "no longer needed" in notes.sent[0] and len(notes.sent) == 1
    client.rates["AAPL"] = 110.5  # eToro's own target closes it days later
    client.settle()
    _history(client, {"closeRate": 110.0, "units": 10.0, "netProfit": 100.0})
    _tick(clock, lambda: run_live_checks(mirror, None), minutes=2_000)
    assert (_card(mirror)["exit_reason"], _card(mirror)["pnl_usd"]) == ("target", 100.0)
    assert not any("backup stop closed" in note for note in notes.sent)


def test_failures_still_count_when_the_price_moves_around_the_stop(tmp_path, clock) -> None:
    mirror, client, _, notes, _ = _setup(tmp_path)
    client.status = 4
    for _ in range(30):  # under the stop, then over it, minute by minute
        client.rates["AAPL"] = 94.0
        _tick(clock, lambda: check_backup_stops(mirror))
        client.rates["AAPL"] = 96.0
        _tick(clock, lambda: check_backup_stops(mirror))
    assert "sale_not_going_through:AAPL" in mirror.state.get(HALTED_KEY) and 2 <= len(notes.sent) <= 4


def test_a_dead_stop_sale_does_not_make_the_kill_switch_sell(tmp_path, clock) -> None:
    """A safety flatten on paper leaves the real trade alone; only a sale still alive goes on."""

    mirror, client, paper, _, _ = _setup(tmp_path)
    client.status = None  # the lookup is refused
    run_live_checks(mirror, None)  # paper is seen; the stop's sale is accepted, and dies
    client.rates["AAPL"] = 103.0
    _tick(clock, lambda: run_live_checks(mirror, None), times=UNCONFIRMED_MINUTES + 1)
    paper["held"] = set()
    mirror.state.set(KILL_SWITCH_KEY, "true")
    _tick(clock, lambda: run_live_checks(mirror, None), times=4)
    assert client.closed == [(7, 1001)] and _card(mirror)["exit_copy"] == "detached"


def test_a_stuck_order_ages_while_the_price_is_above_the_stop(tmp_path, clock) -> None:
    mirror, client, _, _, _ = _setup(tmp_path)
    check_backup_stops(mirror)
    client.rates["AAPL"] = 97.0
    _tick(clock, lambda: check_backup_stops(mirror), times=STUCK_MINUTES + 1)
    assert client.closed == [(7, 1001)]
    client.rates["AAPL"] = 94.0  # falls again: sold in that very minute
    _tick(clock, lambda: check_backup_stops(mirror))
    assert client.closed == [(7, 1001)] * 2


def test_a_state_that_cannot_be_written_does_not_stop_the_other_stops(tmp_path, clock) -> None:
    mirror, client, _, _, _ = _setup(tmp_path)
    remember_stop(mirror, "ETH", 95.0, 100001)
    client.rates["ETH"] = 100.0
    client.positions.append({"positionID": 9, "instrumentID": 100001})
    check_backup_stops(mirror)  # AAPL's sale is under way
    client.rates.update(AAPL=97.0, ETH=90.0)
    write = mirror.state.set

    def read_only(key, value):
        if key == CLOSE_ORDERS_KEY:
            raise RuntimeError("database is read-only")
        write(key, value)

    mirror.state.set = read_only
    _tick(clock, lambda: check_backup_stops(mirror))
    assert (9, 100001) in client.closed


def test_a_trade_is_booked_from_what_etoro_lists_when_there_is_no_price(tmp_path) -> None:
    mirror, client, _, _, _ = _setup(tmp_path)
    _opened_days_ago(mirror)
    cards = json.loads(mirror.state.get(SCORECARD_KEY))
    cards["e1"]["units"] = 10.0
    mirror.state.set(SCORECARD_KEY, json.dumps(cards))
    client.settle()
    client.rates = {}
    _history(client, {"closeRate": 94.0, "units": 6.0, "netProfit": -36.0})
    assert update_scorecard(mirror, []) == 1
    assert (_card(mirror)["status"], _card(mirror)["close_rate"]) == ("closed", 94.0)


def test_a_late_history_corrects_the_reason_too(tmp_path, clock) -> None:
    mirror, client, _, notes, _ = _setup(tmp_path)
    _opened_days_ago(mirror)
    run_live_checks(mirror, None)
    client.rates["AAPL"] = 110.5
    client.settle()
    _history(client)
    _tick(clock, lambda: run_live_checks(mirror, None))
    assert _card(mirror)["exit_reason"] == "bot_backup_stop" and "is sold" in notes.sent[-1]
    cards = json.loads(mirror.state.get(SCORECARD_KEY))
    cards["e1"]["history_checked_at"] = None
    mirror.state.set(SCORECARD_KEY, json.dumps(cards))
    _history(client, {"closeRate": 110.0, "units": 10.0, "netProfit": 100.0})
    update_scorecard(mirror, [])
    assert (_card(mirror)["exit_reason"], _card(mirror)["pnl_usd"]) == ("target", 100.0)


def test_a_waiting_stop_sale_overtaken_by_the_target_is_booked_at_the_target(tmp_path, clock) -> None:
    mirror, client, _, _, _ = _setup(tmp_path)
    _opened_days_ago(mirror)
    run_live_checks(mirror, None)
    client.rates["AAPL"] = 110.5
    client.settle()
    _history(client, {"closeRate": 110.0, "units": 10.0, "netProfit": 100.0})
    _tick(clock, lambda: run_live_checks(mirror, None))
    assert (_card(mirror)["exit_reason"], _card(mirror)["pnl_usd"]) == ("target", 100.0)


def test_a_position_sold_in_parts_is_booked_as_their_sum(tmp_path) -> None:
    mirror, client, _, _, _ = _setup(tmp_path)
    _opened_days_ago(mirror)
    check_backup_stops(mirror)
    client.settle()
    _history(
        client, {"closeRate": 94.0, "units": 9.0, "netProfit": -54.0},
        {"closeRate": 80.0, "units": 1.0, "netProfit": -20.0},
    )
    cards = json.loads(mirror.state.get(SCORECARD_KEY))
    cards["e1"]["units"] = 10.0
    mirror.state.set(SCORECARD_KEY, json.dumps(cards))
    both = client.fetch_trade_history()
    client.fetch_trade_history = lambda *a, **k: both[:1]  # the second part is listed later
    update_scorecard(mirror, check_backup_stops(mirror))
    cards = json.loads(mirror.state.get(SCORECARD_KEY))
    assert cards["e1"]["close_rate_source"] == "bot_backup_stop"
    cards["e1"]["history_checked_at"] = None
    mirror.state.set(SCORECARD_KEY, json.dumps(cards))
    client.fetch_trade_history = lambda *a, **k: both
    update_scorecard(mirror, [])
    card = _card(mirror)
    assert (card["pnl_usd"], card["etoro_net_profit_usd"], card["exit_reason"]) == (-74.0, -74.0, "bot_backup_stop")


def test_a_row_without_an_id_does_not_stop_the_other_stops(tmp_path) -> None:
    mirror, client, _, _, _ = _setup(tmp_path)
    remember_stop(mirror, "ETH", 95.0, 100001)
    client.rates["ETH"] = 90.0
    client.positions = [{"instrumentID": 1001}, {"positionID": 9, "instrumentID": 100001}]
    check_backup_stops(mirror)
    assert client.closed == [(9, 100001)] and {"AAPL", "ETH"} == set(_stops(mirror))


def test_the_kill_switch_does_not_disown_a_sale_under_way(tmp_path) -> None:
    mirror, client, paper, notes, _ = _setup(tmp_path, rate=103.0)
    _paper_exit(mirror, paper)
    mirror.state.set(KILL_SWITCH_KEY, "true")
    assert copy_paper_exits(mirror) == [] and _card(mirror).get("exit_copy") is None
    client.settle()
    assert copy_paper_exits(mirror) and _card(mirror)["exit_reason"] == "paper_exit"
    assert not any("stays open" in note for note in notes.sent)


def test_a_stop_sale_that_finishes_before_the_exit_copy_runs_keeps_its_reason(tmp_path) -> None:
    mirror, client, paper, notes, _ = _setup(tmp_path)
    copy_paper_exits(mirror)
    paper["held"] = set()
    copy_paper_exits(mirror)
    check_backup_stops(mirror)
    client.settle()
    assert copy_paper_exits(mirror) and _card(mirror)["exit_reason"] == "bot_backup_stop"
    assert "backup stop" in notes.sent[0] and check_backup_stops(mirror) in (None, []) and len(notes.sent) == 1


def test_a_rate_limited_lookup_waits(tmp_path) -> None:
    mirror, client, _, _, _ = _setup(tmp_path)
    check_backup_stops(mirror)

    def limited(_order_id):
        raise EToroRateLimitError("429")

    client.fetch_close_order = limited
    assert check_backup_stops(mirror) == [] and client.closed == [(7, 1001)]
    assert not mirror.state.get(HALTED_KEY)


def test_not_found_for_a_listed_position_is_a_failure(tmp_path) -> None:
    mirror, client, _, _, _ = _setup(tmp_path)
    client.fail_close = RuntimeError("Broker request failed with status 404: position not found")
    assert check_backup_stops(mirror) == [] and "AAPL" in _stops(mirror)
    assert "backup_stop_close_failed:AAPL" in mirror.state.get(HALTED_KEY)


def test_an_old_sale_does_not_name_a_new_trade(tmp_path) -> None:
    """A later trade in the same share, still waiting to open, is not "closed by the stop"."""

    mirror, client, _, notes, _ = _setup(tmp_path)
    check_backup_stops(mirror)
    client.settle()
    mirror.state.set(STOPS_KEY, "{}")
    remember_stop(mirror, "AAPL", 95.0, 1001)
    assert check_backup_stops(mirror) == [] and notes.sent == [] and "AAPL" in _stops(mirror)


def test_the_lookup_asks_etoro_for_that_order(tmp_path, monkeypatch) -> None:
    client = EToroClient(make_settings(
        tmp_path, etoro_api_key="k", etoro_user_key="u", etoro_base_url="https://public-api.etoro.com",
    ))
    calls = []

    def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return {"statusID": 3}

    monkeypatch.setattr(client, "_request", request)
    assert client.fetch_close_order(901) == {"statusID": 3}
    # A block on this address must never pause the price reads the stops live on.
    assert calls == [("GET", "/trading/info/real/close-orders/901", {"cooldown_on_rate_limit": False})]
