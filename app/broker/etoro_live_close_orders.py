"""Follow a real-money sale until the position has really gone (team meeting 2026-12-27).

eToro answers a close with "accepted", which is not "sold": the order can still wait, be
rejected, cancelled or fill in part. The bot used to drop its backup stop and book the trade
closed on that answer, so a sale that never went through left a real position nobody watched.

``sell`` sends the sale, saves the order's number under ``CLOSE_ORDERS_KEY`` and says True only
once the positions have left eToro's own list. Until then the caller keeps the stop and the trade
stays open. While the order still waits no second sale is sent; when it has ended and the position
is still there, what remains is sold. A close names one position, so it can never sell more than
is held. The saved order also carries why the bot sold, for the scorecard. Two sales in a row that
come to nothing halt new trades, and the operator is told at most once an hour.

Every caller holds the mirror's lock.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from app.broker.etoro_live_copy import REAL_MONEY
from app.utils.time import utc_now

CLOSE_ORDERS_KEY = "etoro_live:close_orders"
# Counted in market time: an order queued overnight is not late.
UNCONFIRMED_MINUTES = 15  # an order eToro cannot tell us about is taken as lost; a slow one reported
STUCK_MINUTES = 60  # a slow one is given up on
FIRST_LOOK_SECONDS = 30  # the stop and the exit copy run seconds apart: one of them sells, not both
NOTICE_MINUTES = 60
KEEP_DAYS = 4  # a sale queued on Friday can fill on a Monday or Tuesday
_WAITING = {1, 2, 5, 6, 11, 12}  # received, placed, filling, being cancelled, waiting for the market
_ENDED = {
    4: "rejected it",
    7: "cancelled it",
    8: "let it expire",
    9: "sold only a part",
    10: "sold only a part",
}
_FILLED = 3
_GONE_MARKERS = ("not found", "does not exist", "already closed")


def sell(
    mirror: Any, *, symbol: str, instrument_id: int, position_ids: list[Any], why: str,
    rate: float | None = None,
) -> bool:
    """Sell these positions; True once none of them is on eToro's list. False: accepted, not gone
    yet (or unknown), so keep the stop and ask again next tick. Raises when eToro refuses."""

    from app.broker.etoro_live_backup_stop import raise_if_refused

    ids = [int(i) for i in position_ids]
    before = {i: order for i in ids if (order := _load(mirror).get(str(i)))}
    # The orders are read before the list, so the list is always the newer of the two.
    ended = {i: _ended(mirror, i, order) for i, order in before.items() if not order.get("dead")}
    if before:
        listed = _listed(mirror.client)
        if listed is None:
            return False
        ids = [i for i in ids if i in listed]
    sent, refused = False, None
    for position_id in ids:
        failed = 0
        if position_id in before:
            what = ended.get(position_id)
            dead = before[position_id].get("dead")  # told already, by ``follow_unwanted``
            if (what is None and not dead) or _market_shut(mirror):  # nothing sells before the open
                continue
            failed = int(before[position_id].get("failed") or 0)
            if what is not None:
                failed = _sale_failed(mirror, position_id, symbol, what)
        try:
            answer = mirror.client.close_position_by_id(position_id, int(instrument_id))
            raise_if_refused(answer)
        except Exception as exc:  # noqa: BLE001 - "not found" is settled by the list below
            if not any(marker in str(exc).lower() for marker in _GONE_MARKERS):
                raise  # an earlier order's number is kept: it may be why this one is refused
            refused, sent = exc, True
            continue
        sent = True
        order = {
            "order_id": str(getattr(answer, "order_id", "") or ""),
            "symbol": symbol,
            "instrument_id": int(instrument_id),
            "why": why,
            "rate": rate,
            "sent_at": utc_now().isoformat(),
            "failed": failed,
        }
        _put(mirror, position_id, order)
        mirror.logs.log("etoro_live_close_sent", {"position_id": position_id, **order})
    if not sent:
        return not ids
    listed = _listed(mirror.client)
    if listed is None:
        return False
    if refused is not None and any(i in listed for i in ids):
        raise refused
    return not any(i in listed for i in ids)


def first_notice(mirror: Any, symbol: str) -> bool:
    """Whether to tell the operator: once per ``NOTICE_MINUTES`` for a symbol, not at every
    retry (in this process's memory)."""

    told = mirror.__dict__.setdefault("_close_failures_told", {})
    last, now = told.get(symbol), utc_now()
    if last is not None and now - last < timedelta(minutes=NOTICE_MINUTES):
        return False
    told[symbol] = now
    return True


def asked(mirror: Any, position_ids: Any) -> dict[str, Any] | None:
    """The bot's own recent sale of any of these positions that can still go through, or None."""

    orders, since = _load(mirror), _cutoff()
    for position_id in position_ids or []:
        order = orders.get(str(position_id))
        if order and not order.get("dead") and str(order.get("sent_at") or "") > since:
            return order
    return None


def asked_for(mirror: Any, instrument_id: int, *, why: str, since: str) -> dict[str, Any] | None:
    """The bot's sale of this instrument for this reason, sent at ``since`` or later, with the ids
    of the positions it sold; or None."""

    found = {
        position_id: order for position_id, order in _load(mirror).items()
        if order.get("instrument_id") == int(instrument_id) and order.get("why") == why
        and str(order.get("sent_at") or "") >= since and not order.get("dead")
    }
    if not found:
        return None
    return {**next(iter(found.values())), "position_ids": [int(i) for i in found]}


def drop(mirror: Any, position_ids: Any) -> None:
    orders = _load(mirror)
    kept = {k: v for k, v in orders.items() if k not in {str(i) for i in position_ids or []}}
    if len(kept) != len(orders):
        _save(mirror, kept)


def follow_unwanted(mirror: Any, position_ids: Any, *, symbol: str, why: str) -> None:
    """Follow a sale for ``why`` that is no longer wanted (the price is back above the stop, or
    paper holds the share again). When it comes to nothing the operator is told and it is marked
    dead: whatever closes the position later is not taken for it, and its failures still count."""

    orders = _load(mirror)
    for position_id in position_ids:
        order = orders.get(str(position_id))
        if not order or order.get("why") != why or order.get("dead"):
            continue
        what = _ended(mirror, int(position_id), order)
        if what is not None:
            _sale_failed(mirror, int(position_id), symbol, what, wanted=False)
            _put(mirror, int(position_id), {**_load(mirror)[str(position_id)], "dead": True})


def _status(mirror: Any, order: dict[str, Any]) -> int:
    """eToro's status for the order; 0 when it has no number, no answer or no status."""

    try:
        return int(mirror.client.fetch_close_order(int(order["order_id"]))["statusID"])
    except Exception:  # noqa: BLE001
        return 0


def _ended(mirror: Any, position_id: int, order: dict[str, Any]) -> str | None:
    """What became of an order that will sell nothing more, or None while it still can."""

    now = utc_now()
    if str(order.get("sent_at") or "") > (now - timedelta(seconds=FIRST_LOOK_SECONDS)).isoformat():
        return None
    status = _status(mirror, order)
    if status in _ENDED:
        return _ENDED[status]
    if status == _FILLED:  # all of it was sold: give eToro's list a minute to say so too
        if order.get("filled_seen"):
            return "says it is sold, but still lists it"
        _put(mirror, position_id, {**order, "filled_seen": True})
        return None
    seconds = float(order.get("open_seconds") or 0.0)
    if not _market_shut(mirror):  # a gap longer than two minutes was not all market time
        seconds += min(_since(order.get("looked_at") or order.get("sent_at"), now), 120.0)
    order = {**order, "open_seconds": seconds, "looked_at": now.isoformat()}
    waited = seconds / 60.0
    slow = waited >= UNCONFIRMED_MINUTES and not order.get("told")
    _put(mirror, position_id, {**order, "told": bool(order.get("told")) or slow})
    if status not in _WAITING:
        return "can't say what became of it" if waited >= UNCONFIRMED_MINUTES else None
    if waited >= STUCK_MINUTES:
        return "has not finished it in an hour"
    if slow:
        mirror._notify(
            f"{REAL_MONEY} eToro accepted the sale of {order.get('symbol')} at "
            f"{_clock(order.get('sent_at'))} but it is still open. Its stop stays in place and I "
            "check every minute."
        )
    return None


def _sale_failed(
    mirror: Any, position_id: int, symbol: str, what: str, *, wanted: bool = True
) -> int:
    """Tell the operator that a sale came to nothing (hourly), and from the second one in a row
    on halt new trades. Returns how many have failed in a row."""

    order = _load(mirror).get(str(position_id)) or {}
    failed = int(order.get("failed") or 0) + 1
    # Counted from here again: if the next sale is refused too, this order is asked about first.
    _put(mirror, position_id, {**order, "failed": failed, "open_seconds": 0.0})
    mirror.logs.log("etoro_live_close_ended", {"position_id": position_id, "what": what, **order})
    first = first_notice(mirror, symbol)
    if failed >= 2:
        mirror._halt(f"sale_not_going_through:{symbol}: eToro {what}", tell=first or failed == 2)
    elif first:
        mirror._notify(
            f"{REAL_MONEY} the sale of {symbol} didn't go through: eToro {what}. "
            "Its stop stays in place"
            + (" and I'm selling what is left now." if wanted else "; the sale is no longer needed.")
        )
    return failed


def _listed(client: Any) -> set[int] | None:
    """The position ids on eToro's own list now, or None when it cannot be read."""

    from app.broker.etoro_live_backup_stop import portfolio_positions

    try:
        positions = portfolio_positions(client.fetch_raw_portfolio())
        return None if positions is None else {int(p["positionID"]) for p in positions}
    except Exception:  # noqa: BLE001 - unknown is never "gone"
        return None


def _market_shut(mirror: Any) -> bool:
    """True only when the clock says so: a queued order is not late, and is not sent twice."""

    read = getattr(mirror, "market_open", None)
    try:
        return read is not None and not read()
    except Exception:  # noqa: BLE001
        return False


def _since(moment: Any, now: datetime) -> float:
    try:
        return max((now - datetime.fromisoformat(str(moment))).total_seconds(), 0.0)
    except (TypeError, ValueError):
        return 0.0


def _clock(sent_at: Any) -> str:
    try:
        moment = datetime.fromisoformat(str(sent_at))
    except ValueError:
        return "an earlier time"
    return f"{moment + timedelta(hours=4):%H:%M} Dubai ({moment:%H:%M} UTC)"


def _cutoff() -> str:
    return (utc_now() - timedelta(days=KEEP_DAYS)).isoformat()


def _put(mirror: Any, position_id: int, order: dict[str, Any]) -> None:
    since = _cutoff()
    orders = {k: v for k, v in _load(mirror).items() if str(v.get("sent_at") or "") > since}
    orders[str(position_id)] = order
    _save(mirror, orders)


def _load(mirror: Any) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(mirror.state.get(CLOSE_ORDERS_KEY) or "{}")
    except (TypeError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def _save(mirror: Any, orders: dict[str, Any]) -> None:
    mirror.state.set(CLOSE_ORDERS_KEY, json.dumps(orders))
