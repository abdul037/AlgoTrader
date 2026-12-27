"""One sale the operator asked for: PayPal, once it can be sold without a loss, then into SPY
(operator 2026-12-27: "Move PayPal to SPY").

It is about one eToro position, AlgoBot's PayPal of 2026-10-08, and nothing else. The operator's
copy of it is two lots, bought at 60.42 and 54.84: 57.61 on average, about 57.78 with eToro's 0.15%
each way. ``SELL_AT`` is a little above that, so their own money comes back whole. (New money in the
copy would buy a third lot and move that average: read it again then.)

* Sells only while the US market is open, between 09:45 and 15:45 New York (the reserve's hours): not
  on the first prices of a report morning, and not so late that the order could wait past the close
  and fill at the next open (review 2026-12-27).
* Sells only when eToro's own selling price (the bid, read now) is at ``SELL_AT`` or more on
  ``READS_TO_SELL`` guard passes in a row on the same day. A price that is old, missing or odd is no
  price, and one quote can never count for two passes (``MAX_PRICE_AGE_SECONDS`` is under a minute).
* The sale is followed like every other one (``etoro_live_close_orders``): the stop stays until the
  position has left eToro's list, and an order is never sent twice.
* Until then PayPal keeps its stop and its target at eToro; the stop can still sell at a loss.
* The money then goes into SPY: ``freed_usd`` lifts the reserve's two limits by what this sale, or
  eToro's own target, brought in. A sale at the stop lifts nothing.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from app.broker.etoro_live_copy import REAL_MONEY, about
from app.utils.time import utc_now

SYMBOL = "PYPL"
POSITION_ID = 3601582576
SELL_AT = 58.00
READS_TO_SELL = 2
MAX_PRICE_AGE_SECONDS = 55  # the guard passes once a minute
MAX_SPREAD_PCT = 0.5  # a wider quote is a thin one: the sale could fill well under it
EXIT_REASON = "operator_sale"
READS_KEY = "etoro_live:paypal_sale_reads"


def sell_without_a_loss(mirror: Any) -> list[str]:
    """Guard step: sell the position once it is due. Returns the symbols sold."""

    from app.broker.etoro_live_backup_stop import _lock, forget_stop
    from app.broker.etoro_live_close_orders import drop, follow_unwanted
    from app.broker.etoro_live_exit_copy import _close
    from app.broker.etoro_live_mirror import client_problem
    from app.broker.etoro_live_scorecard import _load, _mark_closed, _save
    from app.broker.etoro_live_spy_reserve import in_window

    with _lock(mirror):
        key, card = _card(_load(mirror))
        if card is None or card.get("status") != "open":
            return []
        if not in_window(utc_now())[0]:
            _start_again(mirror)
            return []
        market_open = getattr(mirror, "market_open", None)
        if client_problem(mirror.client) or market_open is None or not market_open():
            return []
        bid = _bid(mirror, int(card.get("instrument_id") or 0)) if _near(mirror) else None
        if bid is None or bid < SELL_AT:
            _start_again(mirror)
            follow_unwanted(mirror, card["position_ids"], symbol=SYMBOL, why=EXIT_REASON)
            return []
        reads = int(mirror.state.get(READS_KEY) or 0) + 1
        mirror.state.set(READS_KEY, str(reads))
        if reads < READS_TO_SELL:
            return []
        if _close(mirror, card, SYMBOL, why="as you asked", reason=EXIT_REASON) is None:
            return []  # refused, or accepted and not gone yet: the next pass follows it up
        _mark_closed(card, bid, EXIT_REASON)
        cards = _load(mirror)
        cards[key] = card
        _save(mirror, cards)
        forget_stop(mirror, SYMBOL)
        drop(mirror, card["position_ids"])
        mirror.logs.log("etoro_live_paypal_sold", {"symbol": SYMBOL, "bid": bid, "pnl_usd": card.get("pnl_usd")})
        mirror._notify(
            f"{REAL_MONEY} sold {SYMBOL} at about {bid:,.2f}, a little above what you paid. Your share: "
            f"{about((_num(card.get('units')) or 0.0) * bid)}. It goes into SPY at the next purchase."
        )
        return [SYMBOL]


def _start_again(mirror: Any) -> None:
    if mirror.state.get(READS_KEY) not in (None, "", "0"):
        mirror.state.set(READS_KEY, "0")


def freed_usd(runtime_state: Any) -> float:
    """What the sale (or eToro's own target) brought in, for the SPY reserve; 0 until then, and 0
    when the position went any other way."""

    from app.broker.etoro_live_scorecard import SCORECARD_KEY

    try:
        _, card = _card(json.loads(runtime_state.get(SCORECARD_KEY) or "{}"))
    except (AttributeError, TypeError, ValueError):
        return 0.0
    if card is None or card.get("status") != "closed" or card.get("exit_reason") not in {EXIT_REASON, "target"}:
        return 0.0
    return round((_num(card.get("units")) or 0.0) * (_num(card.get("close_rate")) or SELL_AT), 2)


def _card(cards: Any) -> tuple[str | None, dict[str, Any] | None]:
    for key, card in (cards if isinstance(cards, dict) else {}).items():
        if isinstance(card, dict) and [str(i) for i in card.get("position_ids") or []] == [str(POSITION_ID)]:
            return key, card
    return None, None


def _near(mirror: Any) -> bool:
    """Whether the price the backup stop read seconds ago is worth asking for the bid (one more
    request a minute only then)."""

    from app.broker.etoro_live_backup_stop import MARKS_KEY

    try:
        mark = json.loads(mirror.state.get(MARKS_KEY) or "{}")[SYMBOL]
        return float(mark["rate"]) >= SELL_AT * 0.995
    except (KeyError, TypeError, ValueError):
        return False


def _bid(mirror: Any, instrument_id: int) -> float | None:
    """eToro's selling price now, or None when it cannot be trusted."""

    from app.broker.etoro_live_overnight_alert import _when

    try:
        payload = mirror.client._request(
            "GET", "/market-data/instruments/rates", params={"instrumentIds": str(instrument_id)},
            cooldown_on_rate_limit=False,  # a cooldown would hold up the backup stops too
        )
        row = next(r for r in payload["rates"] if int(r["instrumentID"]) == instrument_id)
    except Exception as exc:  # noqa: BLE001 - no price, no sale; the next pass asks again
        mirror.logs.log("etoro_live_paypal_price_unread", {"error": str(exc)[:200]})
        return None
    bid, ask, at = _num(row.get("bid")), _num(row.get("ask")), _when(row.get("date"))
    if bid is None or ask is None or at is None or not bid <= ask <= bid * (1 + MAX_SPREAD_PCT / 100.0):
        return None
    return bid if utc_now() - at <= timedelta(seconds=MAX_PRICE_AGE_SECONDS) else None


def _num(value: Any) -> float | None:
    from app.broker.etoro_live_spy_reserve import _num as number

    found = number(value)
    return found if found is not None and found > 0 else None
