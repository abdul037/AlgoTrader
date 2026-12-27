"""A real-money sale is followed until the position has left eToro's list: until then the stop
stays, the trade stays open and no second sale is sent while the first can still go through."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.broker.etoro_client import EToroClient
from app.broker.etoro_live_backup_stop import STOPS_KEY, check_backup_stops, remember_stop
from app.broker.etoro_live_close_orders import CLOSE_ORDERS_KEY, UNCONFIRMED_MINUTES
from app.broker.etoro_live_exit_copy import copy_paper_exits
from app.broker.etoro_live_guard import run_live_checks
from app.broker.etoro_live_mirror import HALTED_KEY
from app.broker.etoro_live_scorecard import SCORECARD_KEY, update_scorecard
from app.broker.etoro_rate_limit import EToroRateLimitError
from app.utils.time import utc_now
from tests.conftest import make_settings
from tests.test_etoro_live_backup_stop import _Client, _mirror
from tests.test_etoro_live_exit_copy import _open_trade

WAITING, ENDED = (1, 2, 5, 6, 11, 12), (4, 7, 8, 9, 10)


@pytest.fixture(autouse=True)
def _ticks_are_a_minute_apart(monkeypatch):
    monkeypatch.setattr("app.broker.etoro_live_close_orders.FIRST_LOOK_SECONDS", -1)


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


def _age(mirror, minutes):
    orders = _orders(mirror)
    for order in orders.values():
        order["sent_at"] = (utc_now() - timedelta(minutes=minutes)).isoformat()
    mirror.state.set(CLOSE_ORDERS_KEY, json.dumps(orders))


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


def test_the_stop_does_not_sell_again_while_the_paper_exit_is_under_way(tmp_path, monkeypatch) -> None:
    mirror, client, paper, _, _ = _setup(tmp_path, rate=103.0)
    _paper_exit(mirror, paper)
    client.rates["AAPL"] = 94.0  # now under the stop
    for _ in range(3):
        run_live_checks(mirror, None)
    assert client.closed == [(7, 1001)]
    client.status = 4  # refused after all: the stop still guards it, and sells, once a tick
    monkeypatch.setattr("app.broker.etoro_live_close_orders.FIRST_LOOK_SECONDS", 30)
    _age(mirror, 1)
    run_live_checks(mirror, None)
    assert len(client.closed) == 2 and _orders(mirror)["7"]["why"] == "bot_backup_stop"


def test_an_order_etoro_cannot_find_is_sent_again_after_a_while(tmp_path) -> None:
    mirror, client, _, notes, _ = _setup(tmp_path)
    check_backup_stops(mirror)
    client.status = None
    check_backup_stops(mirror)
    assert client.closed == [(7, 1001)]  # unknown is not a reason to sell twice at once
    _age(mirror, UNCONFIRMED_MINUTES + 1)
    mirror.market_open = lambda: False
    check_backup_stops(mirror)
    assert client.closed == [(7, 1001)] and notes.sent == []  # it may be queued for the open
    mirror.market_open = lambda: True
    check_backup_stops(mirror)
    assert client.closed == [(7, 1001)] * 2 and "sending it again" in notes.sent[0]


def test_a_slow_order_is_reported_once_and_not_sent_twice(tmp_path) -> None:
    mirror, client, _, notes, _ = _setup(tmp_path)
    check_backup_stops(mirror)
    _age(mirror, UNCONFIRMED_MINUTES + 1)
    for _ in range(3):
        check_backup_stops(mirror)
    assert client.closed == [(7, 1001)] and len(notes.sent) == 1
    assert "still open" in notes.sent[0] and "again" not in notes.sent[0] and "Dubai" in notes.sent[0]


def test_a_rate_limited_lookup_waits(tmp_path) -> None:
    mirror, client, _, _, _ = _setup(tmp_path)
    check_backup_stops(mirror)

    def limited(_order_id):
        raise EToroRateLimitError("429")

    client.fetch_close_order = limited
    assert check_backup_stops(mirror) == [] and client.closed == [(7, 1001)]
    assert not mirror.state.get(HALTED_KEY)


def test_not_found_for_a_listed_position_is_a_failure(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("app.broker.etoro_live_backup_stop.CLOSE_RECHECK_SECONDS", 0.0)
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
    monkeypatch.setattr(client, "_request", lambda method, path, **_: calls.append((method, path)) or {"statusID": 3})
    assert client.fetch_close_order(901) == {"statusID": 3}
    assert calls == [("GET", "/trading/info/real/close-orders/901")]
