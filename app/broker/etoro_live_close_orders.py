"""Follow a real-money sale until the position has really gone (team meeting 2026-12-27).

eToro answers a close with "accepted", which is not "sold": the order can still wait, be
rejected, cancelled or fill in part. The bot used to drop its backup stop and book the trade
closed on that answer, so a sale that never went through left a real position nobody watched.

``sell`` sends the sale, saves the order's number under ``CLOSE_ORDERS_KEY`` and says True only
once the positions have left eToro's own list. Until then the caller keeps the stop and the trade
stays open. While the order still waits no second sale is sent; when it has ended and the position
is still there, what remains is sold. A close names one position, so it can never sell more than
is held. The saved order also carries why the bot sold, for the scorecard.

Every caller holds the mirror's lock.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from app.broker.etoro_live_copy import REAL_MONEY
from app.utils.time import utc_now

CLOSE_ORDERS_KEY = "etoro_live:close_orders"
# An order eToro cannot tell us about is taken as lost after this long; a slow one is reported.
UNCONFIRMED_MINUTES = 15
FIRST_LOOK_SECONDS = 30  # the stop and the exit copy run seconds apart: one of them sells, not both
KEEP_DAYS = 4  # a sale queued on Friday can fill on a Monday or Tuesday
_WAITING = {1, 2, 5, 6, 11, 12}  # received, placed, filling, being cancelled, waiting for the market
_ENDED = {4, 7, 8, 9, 10}  # rejected, cancelled, expired, or only a part sold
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
    orders = _load(mirror)
    # The orders are read before the list, so the list is always the newer of the two.
    ended = {i: _has_ended(mirror, i, orders[str(i)]) for i in ids if str(i) in orders}
    if ended:
        listed = _listed(mirror.client)
        if listed is None:
            return False
        ids = [i for i in ids if i in listed]
    sent, refused = False, None
    for position_id in ids:
        if ended.get(position_id) is False:
            continue
        drop(mirror, [position_id])
        try:
            answer = mirror.client.close_position_by_id(position_id, int(instrument_id))
            raise_if_refused(answer)
        except Exception as exc:  # noqa: BLE001 - "not found" is settled by the list below
            if not any(marker in str(exc).lower() for marker in _GONE_MARKERS):
                raise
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


def asked(mirror: Any, position_ids: Any) -> dict[str, Any] | None:
    """The bot's own recent sale of any of these positions, or None."""

    orders, since = _load(mirror), _cutoff()
    for position_id in position_ids or []:
        order = orders.get(str(position_id))
        if order and str(order.get("sent_at") or "") > since:
            return order
    return None


def asked_for(mirror: Any, instrument_id: int, *, why: str, since: str) -> dict[str, Any] | None:
    """The bot's sale of this instrument for this reason, sent at ``since`` or later, with the ids
    of the positions it sold; or None."""

    found = {
        position_id: order for position_id, order in _load(mirror).items()
        if order.get("instrument_id") == int(instrument_id) and order.get("why") == why
        and str(order.get("sent_at") or "") >= since
    }
    if not found:
        return None
    return {**next(iter(found.values())), "position_ids": [int(i) for i in found]}


def drop(mirror: Any, position_ids: Any) -> None:
    orders = _load(mirror)
    kept = {k: v for k, v in orders.items() if k not in {str(i) for i in position_ids or []}}
    if len(kept) != len(orders):
        _save(mirror, kept)


def _has_ended(mirror: Any, position_id: int, order: dict[str, Any]) -> bool:
    """Whether nothing more can come of this order, so what is left may be sold again."""

    if str(order.get("sent_at") or "") > (utc_now() - timedelta(seconds=FIRST_LOOK_SECONDS)).isoformat():
        return False
    try:
        status = int(mirror.client.fetch_close_order(int(order["order_id"]))["statusID"])
    except Exception:  # noqa: BLE001 - no number, no answer or not a status: unknown
        status = 0
    if status in _ENDED:
        mirror.logs.log(
            "etoro_live_close_ended", {"position_id": position_id, "status_id": status, **order}
        )
        return True
    if status == _FILLED:  # all of it was sold: give eToro's list a minute to say so too
        if order.get("filled_seen"):
            return True
        _put(mirror, position_id, {**order, "filled_seen": True})
        return False
    late = str(order.get("sent_at") or "") < (
        utc_now() - timedelta(minutes=UNCONFIRMED_MINUTES)
    ).isoformat()
    if not late or _market_shut(mirror):
        return False
    lost = status not in _WAITING
    if not order.get("told"):
        _put(mirror, position_id, {**order, "told": True})
        mirror._notify(
            f"{REAL_MONEY} eToro accepted the sale of {order.get('symbol')} at "
            f"{_clock(order.get('sent_at'))} but it is still open. "
            + ("eToro can't say what became of the order, so I'm sending it again. " if lost else "")
            + "Its stop stays in place and I check every minute."
        )
    mirror.logs.log(
        "etoro_live_close_unconfirmed", {"position_id": position_id, "status_id": status, **order}
    )
    return lost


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
