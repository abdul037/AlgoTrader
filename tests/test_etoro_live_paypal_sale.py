"""The operator's one PayPal sale (2026-12-27): REAL money, never at a loss, then into SPY."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import app.broker.etoro_live_backup_stop as backup_stop
import app.broker.etoro_live_paypal_sale as sale
import app.broker.etoro_live_spy_reserve as reserve
from app.broker.etoro_live_backup_stop import MARKS_KEY, STOPS_KEY
from app.broker.etoro_live_close_orders import CLOSE_ORDERS_KEY
from app.broker.etoro_live_guard import run_live_checks
from app.broker.etoro_live_mirror import HALTED_KEY
from app.broker.etoro_live_scorecard import SCORECARD_KEY, update_scorecard
from app.utils.time import utc_now
from tests.test_etoro_live_spy_reserve import THURSDAY_10AM_NY, _Etoro, _mirror, _spy

PYPL_ID = 1484
UNITS = 18.112691
CARD = {
    "symbol": "PYPL", "strategy_name": "ema_trend_stack", "timeframe": "1d", "status": "open",
    "open_rate": 54.84, "stop_loss": 51.855, "take_profit": 61.82, "units": UNITS, "leverage": 1,
    "notional_usd": 993.3, "amount_usd": 993.3, "position_ids": [sale.POSITION_ID],
    "instrument_id": PYPL_ID, "exit_copy": "detached", "opened_at": "2026-10-08T17:01:13+00:00",
}


class _Account(_Etoro):
    """The live account holding PayPal, with eToro's bid and ask."""

    def __init__(self, bid=58.10, **kw):
        self.accept_only = kw.pop("accept_only", False)
        positions = kw.pop("positions", [])
        super().__init__(positions=[*positions, {
            "positionID": sale.POSITION_ID, "instrumentID": PYPL_ID, "amount": 993.3, "units": UNITS,
            "openRate": 54.84, "isBuy": True, "stopLossRate": 51.86, "takeProfitRate": 61.82,
        }], **kw)
        self.bid, self.ask_over, self.age, self.quotes = bid, 0.03, 0, 0

    def _request(self, method, path, *, params=None, json_body=None, cooldown_on_rate_limit=True):
        assert path == "/market-data/instruments/rates" and cooldown_on_rate_limit is False
        self.quotes += 1
        if self.bid is None:
            raise RuntimeError("timeout")
        at = (sale.utc_now() - timedelta(seconds=self.age)).isoformat().replace("+00:00", "Z")
        return {"rates": [{"instrumentID": PYPL_ID, "bid": self.bid, "ask": self.bid + self.ask_over, "date": at}]}

    def close_position_by_id(self, position_id, instrument_id, *, units_to_deduct=None):
        if self.fail_close:
            raise self.fail_close
        self.closes.append((position_id, instrument_id, units_to_deduct))
        if not self.accept_only:
            self.settle_sale()
        return SimpleNamespace(order_id="77", status="submitted")

    def settle_sale(self):
        self.positions = [p for p in self.positions if p["positionID"] != sale.POSITION_ID]
        self.credit += UNITS * self.bid

    def fetch_close_order(self, order_id):
        return {"statusID": 1}


@pytest.fixture(autouse=True)
def _ten_in_new_york(monkeypatch):
    monkeypatch.setattr(sale, "utc_now", lambda: THURSDAY_10AM_NY)


def _service(tmp_path, client, *, mark=58.10, card=None, **kw):
    service = _mirror(tmp_path, client, **kw)
    service.state.set(SCORECARD_KEY, json.dumps({"1607730762": {**CARD, **(card or {})}}))
    service.state.set(STOPS_KEY, json.dumps({"PYPL": {"stop": 51.855, "instrument_id": PYPL_ID, "seen": True}}))
    service.state.set(MARKS_KEY, json.dumps({"PYPL": {"rate": mark, "at": utc_now().isoformat()}}))
    service.notifier = SimpleNamespace(sent=[], send_text=lambda text: service.notifier.sent.append(text))
    return service


def _card(service):
    return json.loads(service.state.get(SCORECARD_KEY))["1607730762"]


def test_the_price_covers_what_the_operator_paid_and_both_fees() -> None:
    units, paid = (0.893909, 0.905908), 0.893909 * 60.42 + 0.905908 * 54.84
    back = sum(units) * sale.SELL_AT
    assert back - paid - 0.0015 * (paid + back) > 0.30  # dollars of their own


def test_it_sells_after_two_passes_at_the_price_and_books_it(tmp_path) -> None:
    client = _Account()
    service = _service(tmp_path, client)
    assert sale.sell_without_a_loss(service) == [] and client.closes == []  # one pass: wait
    assert sale.sell_without_a_loss(service) == ["PYPL"]
    assert client.closes == [(sale.POSITION_ID, PYPL_ID, None)]  # the whole position, once
    card = _card(service)
    assert (card["status"], card["exit_reason"], card["close_rate"]) == ("closed", "operator_sale", 58.10)
    assert card["pnl_usd"] > 0 and "PYPL" not in json.loads(service.state.get(STOPS_KEY))
    assert "Your share: about $105" in service.notifier.sent[-1]
    assert sale.sell_without_a_loss(service) == [] and len(client.closes) == 1


@pytest.mark.parametrize("bid", [57.99, 57.18, 51.00])
def test_it_never_sells_below_the_price(tmp_path, bid) -> None:
    client = _Account(bid=bid)
    service = _service(tmp_path, client)  # the backup stop's own price looks high enough
    for _ in range(4):
        sale.sell_without_a_loss(service)
    assert client.closes == [] and _card(service)["status"] == "open"


def test_a_dip_between_two_passes_starts_the_count_again(tmp_path) -> None:
    client = _Account()
    service = _service(tmp_path, client)
    for bid in (58.10, 57.90, 58.10):
        client.bid = bid
        sale.sell_without_a_loss(service)
    assert client.closes == []


@pytest.mark.parametrize("odd", [{"bid": None}, {"age": 60}, {"age": 600}, {"ask_over": 0.60}, {"ask_over": -0.10}])
def test_an_unread_old_thin_or_crossed_price_sells_nothing(tmp_path, odd) -> None:
    client = _Account()
    for name, value in odd.items():
        setattr(client, name, value)
    service = _service(tmp_path, client)
    for _ in range(4):
        assert sale.sell_without_a_loss(service) == []
    assert client.closes == []


def test_nothing_while_the_market_is_shut_or_the_clock_is_unknown(tmp_path) -> None:
    client = _Account()
    service = _service(tmp_path, client, open_=False)
    for clock in (service.market_open, None):
        service.market_open = clock
        for _ in range(3):
            assert sale.sell_without_a_loss(service) == []
    assert client.closes == [] and client.quotes == 0


@pytest.mark.parametrize("minute", ["14:30", "14:44", "20:45", "20:59"])  # UTC: 09:30 to 15:59 New York
def test_not_on_the_first_prices_of_the_day_nor_so_late_it_could_wait_overnight(tmp_path, monkeypatch, minute) -> None:
    client = _Account()
    service = _service(tmp_path, client)
    now = datetime.fromisoformat(f"2026-11-05T{minute}:00+00:00")
    monkeypatch.setattr(sale, "utc_now", lambda: now)
    for _ in range(3):
        assert sale.sell_without_a_loss(service) == []
    assert client.closes == [] and client.quotes == 0


def test_a_pass_late_one_day_does_not_count_the_next_morning(tmp_path, monkeypatch) -> None:
    client = _Account()
    service = _service(tmp_path, client)
    for now in (
        datetime(2026, 11, 5, 20, 44, tzinfo=timezone.utc),  # 15:44: one good price
        datetime(2026, 11, 5, 20, 45, tzinfo=timezone.utc),  # the hours end
        datetime(2026, 11, 6, 14, 45, tzinfo=timezone.utc),  # the next morning: the first again
    ):
        monkeypatch.setattr(sale, "utc_now", lambda now=now: now)
        assert sale.sell_without_a_loss(service) == []
    assert client.closes == []


def test_far_below_the_price_it_asks_etoro_nothing(tmp_path) -> None:
    client = _Account(bid=57.18)
    service = _service(tmp_path, client, mark=57.18)
    assert sale.sell_without_a_loss(service) == [] and client.quotes == 0


@pytest.mark.parametrize("card", [{"position_ids": [999]}, {"position_ids": [sale.POSITION_ID, 999]}, {"status": "closed"}])
def test_only_that_one_open_position_is_ever_sold(tmp_path, card) -> None:
    client = _Account()
    service = _service(tmp_path, client, card=card)
    for _ in range(3):
        assert sale.sell_without_a_loss(service) == []
    assert client.closes == []


def test_an_accepted_sale_is_not_sent_twice_and_keeps_the_stop_until_it_is_gone(tmp_path) -> None:
    client = _Account(accept_only=True)
    service = _service(tmp_path, client)
    for _ in range(4):
        assert sale.sell_without_a_loss(service) == []
    assert len(client.closes) == 1 and _card(service)["status"] == "open"
    assert "PYPL" in json.loads(service.state.get(STOPS_KEY))
    client.settle_sale()
    assert sale.sell_without_a_loss(service) == ["PYPL"] and len(client.closes) == 1
    assert json.loads(service.state.get(CLOSE_ORDERS_KEY)) == {}


def test_a_sale_that_fills_as_the_price_dips_is_still_booked_as_the_operators(tmp_path, monkeypatch) -> None:
    client = _Account(accept_only=True)
    service = _service(tmp_path, client)
    sale.sell_without_a_loss(service)
    sale.sell_without_a_loss(service)
    client.settle_sale()
    client.bid = 57.90
    client.fetch_trade_history = lambda *a, **k: []
    monkeypatch.setattr(backup_stop, "fresh_rate", lambda c, s: 58.05)
    assert sale.sell_without_a_loss(service) == []
    update_scorecard(service)
    assert (_card(service)["status"], _card(service)["exit_reason"]) == ("closed", "operator_sale")
    assert sale.freed_usd(service.state) == round(UNITS * 58.05, 2)


def test_a_refused_sale_keeps_the_position_and_tries_again(tmp_path) -> None:
    client = _Account(fail_close=RuntimeError("with status 500"))
    service = _service(tmp_path, client)
    for _ in range(3):
        assert sale.sell_without_a_loss(service) == []
    assert _card(service)["status"] == "open" and service.state.get(HALTED_KEY) is None
    client.fail_close = None
    assert sale.sell_without_a_loss(service) == ["PYPL"]


@pytest.mark.parametrize(
    ("card", "freed"),
    [
        ({"status": "open"}, 0.0),
        ({"status": "closed", "exit_reason": "operator_sale", "close_rate": 58.10}, 1052.35),
        ({"status": "closed", "exit_reason": "operator_sale", "close_rate": None}, 1050.54),
        ({"status": "closed", "exit_reason": "target", "close_rate": 61.82}, 1119.73),
        ({"status": "closed", "exit_reason": "stop", "close_rate": 51.86}, 0.0),
        ({"status": "closed", "exit_reason": "bot_backup_stop", "close_rate": 51.80}, 0.0),
    ],
)
def test_only_a_sale_without_a_loss_lifts_the_spy_limits(tmp_path, card, freed) -> None:
    service = _service(tmp_path, _Account(), card=card)
    assert sale.freed_usd(service.state) == freed


def _top_up_after(tmp_path, monkeypatch, **card):
    """The account the day after Monday's top-up, with PayPal gone and its money in cash."""

    monkeypatch.setattr(reserve, "utc_now", lambda: THURSDAY_10AM_NY)
    monkeypatch.setattr(backup_stop, "fresh_rate", lambda client, symbol: 500.0)
    client = _Etoro(credit=1200.0 + 1052.35, positions=[_spy(7767.22)])
    service = _service(tmp_path, client, card={"status": "closed", **card})
    return reserve.top_up(service), client


def test_paypals_money_goes_into_spy_and_the_free_cash_stays(tmp_path, monkeypatch) -> None:
    bought, client = _top_up_after(tmp_path, monkeypatch, exit_reason="operator_sale", close_rate=58.10)
    assert bought["bought"] == 1052.35 and client.credit == 1200.0
    assert client.orders[0].symbol == "SPY"


def test_a_loss_at_the_stop_stays_in_cash(tmp_path, monkeypatch) -> None:
    bought, client = _top_up_after(tmp_path, monkeypatch, exit_reason="stop", close_rate=51.86)
    assert bought["bought"] == 0.0 and client.orders == []


def test_the_guard_runs_the_sale_before_it_buys_spy(tmp_path, monkeypatch) -> None:
    order = []
    monkeypatch.setattr("app.broker.etoro_live_guard.sell_without_a_loss", lambda m: order.append("sale"))
    monkeypatch.setattr("app.broker.etoro_live_guard.top_up", lambda m: order.append("spy"))
    run_live_checks(_service(tmp_path, _Account()), None)
    assert order == ["sale", "spy"]
