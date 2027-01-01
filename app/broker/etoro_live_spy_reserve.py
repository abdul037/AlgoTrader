"""AlgoBot's idle cash held in SPY (operator 2026-11-04: "SPY A, and buy SPY today").

The live copies used about a third of the AlgoBot account and the rest sat in cash earning
nothing; the research (docs/research/defensive_trend_study.md) found plain buy-and-hold SPY
beat every rule tested. Version A, the operator's choice: keep the idle cash in one SPY
position, always held, and sell just enough of it whenever a copy needs the cash.

* Top-up: once per New York trading day, between 09:45 and 15:45 New York while the market is
  open (Alpaca's clock, so holidays buy nothing), buy SPY with the cash above
  ``CASH_BUFFER_USD`` (kept free so the day's first copies need no sale) and the mirror's
  ``CASH_RESERVE_USD``. The holding never goes above ``HARD_MAX_RESERVE_PCT`` of equity nor
  above ``HARD_MAX_RESERVE_USD``, both at cost, and a top-up under ``MIN_TOPUP_USD`` is skipped.
  The day is written before the order (write-ahead), so a timeout can never buy twice in one day.
  The three limits are the operator's choice of 2026-12-27 ("i want it to be invested"): about
  $180 more of their own money in SPY and about $120 kept free. That pays for a copy of up to
  ``CASH_BUFFER_USD``; a larger one (a stop closer than about 4.5%) needs SPY lots in profit.
  Once PayPal is sold without a loss (``etoro_live_paypal_sale``) the dollar limit rises by what it
  brought in and the other one to ``AFTER_PAYPAL_PCT``; the cash kept free stays the same.
* Release: a copy that needs more than the free cash first sells SPY units worth the shortfall
  plus ``RELEASE_MARGIN_PCT`` (a partial close; the whole lot when under ``MIN_LEFT_USD`` would
  be left), then waits up to ``RELEASE_WAIT_SECONDS`` for eToro's cash to show it. A failed sale,
  or cash not seen in that time, refuses that copy only (no halt); the paper trade is never touched.
* Never at a loss (operator 2026-12-26: "skip the trade, never sell SPY at a loss"): only a lot whose
  price is ``NO_LOSS_MARGIN_PCT`` above its own purchase price may be sold, and more on a small sale,
  where eToro's smallest fee weighs more. A copy that would need more than those lots is skipped and
  the operator is told; paper trades it as usual. A price that cannot be read counts as a loss. SPY
  itself is never copied as a trade, whose stop would sell these lots too.
* The holding has no stop or target (version A: always held), so reconcile's close of a
  position without a stop skips SPY. It counts toward neither the 9-position cap nor the group
  cap, but it does count toward the 100%-of-equity exposure cap, where a copy's room is credited
  with ``SELLABLE_HAIRCUT`` of its cost (what the bot can count on selling it for).
* SPY is known here by eToro's own number for it (``SPY_INSTRUMENT_ID``, 2027-01-01), not only by the
  looked-up name or the number the database remembers: with an empty database and a failed name
  lookup, reconcile would else have seen a nameless position without a stop and sold it at any price.
* Your copy follows: eToro copies AlgoBot's SPY buys and sales in proportion (about a tenth of AlgoBot).

``etoro_live_spy_reserve_enabled`` off stops top-ups and sales and gives SPY back to reconcile's
unprotected-position close, which sells each lot in market hours once it is in profit and keeps it
until then
(operator 2026-12-26: "leave SPY as it is and sell for profit only").
"""

from __future__ import annotations

import json
import math
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from app.broker.etoro_live_copy import REAL_MONEY, about
from app.utils.time import utc_now

RESERVE_SYMBOL = "SPY"
RESERVE_KEY = "etoro_live:spy_reserve"
SPY_INSTRUMENT_ID = 3000  # eToro's number for SPY, as AlgoBot's own positions carry it
CASH_BUFFER_USD = 1_100.0  # what one copy may spend with no SPY sold (operator 2026-12-27)
HARD_MAX_RESERVE_PCT = 80.0
HARD_MAX_RESERVE_USD = 7_770.0  # at cost; cash that another sale frees does not follow into SPY,
AFTER_PAYPAL_PCT = 90.0  # but PayPal's does (operator 2026-12-27: "Move PayPal to SPY")
MIN_TOPUP_USD = 50.0
SELLABLE_HAIRCUT = 0.9
RELEASE_MARGIN_PCT = 1.0
MIN_LEFT_USD = 20.0
NO_LOSS_MARGIN_PCT = 0.35  # both commissions (0.15% each way) and the spread
MIN_FEE_USD = 1.0  # eToro's smallest commission, each way
AT_A_LOSS = "etoro_live_spy_would_sell_at_a_loss"  # not a room reason: paper decides for itself
CASH_LATE = "etoro_live_spy_sold_but_cash_not_seen"  # the copy is skipped; the next top-up buys SPY back
RELEASE_WAIT_SECONDS = 15.0
RELEASE_POLL_SECONDS = 3.0
_NEW_YORK = ZoneInfo("America/New_York")
WINDOW_START = (9, 45)
WINDOW_END = (15, 45)


class ReserveError(RuntimeError):
    """The SPY sale a copy needed could not be made; that copy is refused."""


def enabled(settings: Any) -> bool:
    return bool(getattr(settings, "etoro_live_spy_reserve_enabled", False))


def is_reserve_symbol(settings: Any, symbol: Any) -> bool:
    return enabled(settings) and str(symbol or "").upper() == RESERVE_SYMBOL


def reserve_instrument_id(settings: Any, runtime_state: Any) -> int | None:
    """SPY's eToro instrument id (None when off). Reconcile names positions by it, so a failed
    symbol lookup (which leaves the raw id as the name) can never make the stop-less SPY look
    like an unprotected trade to be closed."""

    return _instrument_id(load(runtime_state)) if enabled(settings) else None


def _instrument_id(reserve: dict[str, Any]) -> int:
    """The id stored with the reserve, else the one in the code: never unknown."""

    known = _num(reserve.get("instrument_id"))
    return int(known) if known and known > 0 else SPY_INSTRUMENT_ID


def position_symbol(position: Any, spy_id: int | None) -> str:
    """A portfolio position's symbol. SPY's own id is always named SPY, reserve on or off: under its raw
    id the "already open" check would miss it and a copy's stop could later sell the older lots too."""

    instrument_id = getattr(position, "instrument_id", None)
    if instrument_id == SPY_INSTRUMENT_ID or (spy_id is not None and instrument_id == spy_id):
        return RESERVE_SYMBOL
    return str(getattr(position, "symbol", "") or "").upper()


def counted_symbols(settings: Any, held: list[str]) -> list[str]:
    """The open symbols the position and group caps count: the SPY reserve is not a trade."""

    return [s for s in held if not is_reserve_symbol(settings, s)]


def in_profit(position: Any, rate: float | None, units: float | None = None) -> bool:
    """Whether selling this SPY lot, or ``units`` of it, at ``rate`` leaves a gain after its costs."""

    opened = _num(position.get("openRate")) if isinstance(position, dict) else None
    units = _num(position.get("units")) if units is None and isinstance(position, dict) else units
    if opened is None or opened <= 0 or rate is None or not units or units <= 0:
        return False
    if rate < opened * (1 + NO_LOSS_MARGIN_PCT / 100.0):
        return False
    return units * (rate - opened) >= 2 * MIN_FEE_USD  # bought and sold


def keeps_at_a_loss(mirror: Any, position: Any, symbol: str) -> bool:
    """Whether this position is a SPY lot that would sell at a loss now, by its name or its eToro id,
    whatever the database remembers, reserve on or off. A price that cannot be read keeps it, and so does a shut
    market: that sale would fill at the next open, wherever it is."""

    from app.broker.etoro_live_backup_stop import fresh_rate

    spy_ids = (SPY_INSTRUMENT_ID, _instrument_id(load(mirror.state)))
    if symbol != RESERVE_SYMBOL and _num(position.get("instrumentID")) not in spy_ids:
        return False
    market_open = getattr(mirror, "market_open", None)
    try:
        if market_open is None or not market_open():
            return True
        return not in_profit(position, _num(fresh_rate(mirror.client, RESERVE_SYMBOL)))
    except Exception:  # noqa: BLE001 - unknown is never sold
        return True


def sellable_usd(settings: Any, mirror_state: dict[str, Any], runtime_state: Any) -> float:
    """What a copy's room may count on from the holding: the cost of the lots that are in profit at
    the guard's last eToro price, less the haircut; 0 when off, unknown or priced too long ago."""

    from datetime import timedelta

    from app.broker.etoro_live_backup_stop import MARKS_KEY, POSITIONS_KEY
    from app.broker.etoro_live_room import MARK_MAX_AGE_MINUTES

    whole = holding_usd(settings, mirror_state)
    if whole <= 0:
        return 0.0
    try:
        mark = json.loads(runtime_state.get(MARKS_KEY) or "{}")[RESERVE_SYMBOL]
        if datetime.fromisoformat(mark["at"]) < utc_now() - timedelta(minutes=MARK_MAX_AGE_MINUTES):
            return 0.0
        lots = json.loads(runtime_state.get(POSITIONS_KEY) or "{}")["positions"]
        cost = sum(
            (_num(lot.get("units")) or 0.0) * float(lot["openRate"])
            for lot in lots
            if lot.get("symbol") == RESERVE_SYMBOL and in_profit(lot, _num(mark["rate"]))
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return 0.0
    return round(min(cost * SELLABLE_HAIRCUT, whole), 2)


def holding_usd(settings: Any, mirror_state: dict[str, Any]) -> float:
    """The whole holding: its cost at the last reconcile or top-up (``open_notional``) less the
    haircut, in profit or not; 0 when off or unknown."""

    if not enabled(settings):
        return 0.0
    notional = mirror_state.get("open_notional")
    row = notional.get(RESERVE_SYMBOL) if isinstance(notional, dict) else None
    cost = _num(row.get("cost_usd")) if isinstance(row, dict) else None
    return round(cost * SELLABLE_HAIRCUT, 2) if cost is not None and cost > 0 else 0.0


def in_window(now: datetime) -> tuple[bool, str]:
    """(inside the top-up window on a weekday, the New York date)."""

    ny = now.astimezone(_NEW_YORK)
    start = ny.replace(hour=WINDOW_START[0], minute=WINDOW_START[1], second=0, microsecond=0)
    end = ny.replace(hour=WINDOW_END[0], minute=WINDOW_END[1], second=0, microsecond=0)
    return ny.weekday() < 5 and start <= ny < end, ny.date().isoformat()


def load(runtime_state: Any) -> dict[str, Any]:
    try:
        value = json.loads(runtime_state.get(RESERVE_KEY) or "{}")
    except (TypeError, ValueError):
        value = {}
    return value if isinstance(value, dict) else {}


def _save(runtime_state: Any, value: dict[str, Any]) -> None:
    runtime_state.set(RESERVE_KEY, json.dumps(value))


def _num(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _positions(raw: Any) -> list[dict[str, Any]]:
    portfolio = (raw or {}).get("clientPortfolio") or {} if isinstance(raw, dict) else {}
    return [p for p in portfolio.get("positions") or [] if isinstance(p, dict)]


def _credit(raw: Any) -> float | None:
    portfolio = (raw or {}).get("clientPortfolio") or {} if isinstance(raw, dict) else {}
    return _num(portfolio.get("credit"))


def _held(raw: Any, instrument_id: int) -> list[dict[str, Any]]:
    return [
        p for p in _positions(raw)
        if int(p.get("instrumentID") or 0) == instrument_id and p.get("isBuy", True) is not False
    ]


# -- top-up (guard tick) -------------------------------------------------------
def top_up(mirror: Any) -> dict[str, Any] | None:
    """Buy SPY with the idle cash, at most once a New York trading day; None when not due."""

    settings = mirror.settings
    if not enabled(settings) or not bool(getattr(settings, "etoro_live_mirror_enabled", False)):
        return None
    now = utc_now()
    inside, day = in_window(now)
    if not inside or load(mirror.state).get("last_topup_day") == day:
        return None
    from app.broker.etoro_live_mirror import HALTED_KEY, client_problem

    if mirror.state.get(HALTED_KEY) or client_problem(mirror.client):
        return None
    market_open = getattr(mirror, "market_open", None)
    if market_open is None or not bool(market_open()):  # no clock, a holiday or an early close
        return None
    with mirror.lock:
        reserve = load(mirror.state)
        if reserve.get("last_topup_day") == day:  # another tick or container got here first
            return None
        return _top_up(mirror, reserve, day, now)


def _top_up(mirror: Any, reserve: dict[str, Any], day: str, now: datetime) -> dict[str, Any] | None:
    from app.broker.etoro_live_backup_stop import fresh_rate
    from app.broker.etoro_live_mirror import CASH_RESERVE_USD, account_value_at_cost
    from app.broker.etoro_live_paypal_sale import freed_usd
    from app.broker.etoro_rate_limit import EToroRateLimitError
    from app.models.trade import TradeOrder

    client = mirror.client
    raw = client.fetch_raw_portfolio()
    cash = _credit(raw)
    equity = account_value_at_cost(raw) if cash is not None else None
    if cash is None or equity is None or equity <= 0:
        mirror.logs.log("etoro_live_spy_reserve_skipped", {"reason": "account_unreadable"})
        return None  # nothing written: the next tick tries again
    instrument_id = _instrument_id(reserve)
    resolver = getattr(client, "resolver", None)
    if resolver is not None:
        try:
            resolver.resolve(RESERVE_SYMBOL)
        except ValueError as exc:  # not on the allowed list: the order would be refused
            _save(mirror.state, {**reserve, "instrument_id": instrument_id, "last_topup_day": day})
            mirror.logs.log("etoro_live_spy_reserve_skipped", {"reason": "spy_not_allowed", "error": str(exc)[:160]})
            return None
    held_cost = round(sum(_num(p.get("amount")) or 0.0 for p in _held(raw, instrument_id)), 2)
    freed = freed_usd(mirror.state)
    max_pct = AFTER_PAYPAL_PCT if freed > 0 else HARD_MAX_RESERVE_PCT
    cap_room = min(equity * max_pct / 100.0, HARD_MAX_RESERVE_USD + freed) - held_cost
    cash_room = cash - CASH_BUFFER_USD - CASH_RESERVE_USD
    amount = round(min(cap_room, cash_room), 2)
    summary = {"day": day, "equity": equity, "cash": cash, "held_cost": held_cost, "amount": amount}
    reserve.update(instrument_id=instrument_id, last_topup_day=day, checked_at=now.isoformat())
    if amount < MIN_TOPUP_USD:
        _save(mirror.state, reserve)
        mirror.logs.log("etoro_live_spy_reserve_checked", {**summary, "bought": 0.0})
        return {**summary, "bought": 0.0}
    rate = fresh_rate(client, RESERVE_SYMBOL)
    if not rate or rate <= 0:
        mirror.logs.log("etoro_live_spy_reserve_skipped", {**summary, "reason": "rate_unknown"})
        return None  # nothing written: the next tick tries again
    # Write-ahead: the day, the spend and the holding are saved BEFORE the POST, so a timeout
    # whose order did fill is never bought again today and the copies see the cash as spent.
    _save(mirror.state, {**reserve, "pending": {"amount_usd": amount, "at": now.isoformat()}})
    state = mirror._state()
    before = json.loads(json.dumps(state))
    state["open_symbols"] = sorted(set(state.get("open_symbols") or []) | {RESERVE_SYMBOL})
    notional = state.get("open_notional")
    notional = dict(notional) if isinstance(notional, dict) else {}
    row = dict(notional.get(RESERVE_SYMBOL) or {})
    row["cost_usd"] = round((_num(row.get("cost_usd")) or held_cost) + amount, 2)
    notional[RESERVE_SYMBOL] = row
    state["open_notional"] = notional
    if state.get("last_cash") is not None:
        state["last_cash"] = round(float(state["last_cash"]) - amount, 2)
    mirror._save(state)
    order = TradeOrder(
        symbol=RESERVE_SYMBOL, amount_usd=amount, leverage=1, proposed_price=rate,
        strategy_name="spy_reserve", rationale="idle cash held in SPY (operator 2026-11-04)",
    )
    try:
        response = client.open_market_order_by_amount(order, client_order_id=f"etoro-live:spy-reserve:{day}")
    except Exception as exc:  # noqa: BLE001 - never halts the copies
        refused = isinstance(exc, EToroRateLimitError) or "with status 4" in str(exc)
        if refused:  # never sent or refused: nothing was bought
            mirror._save(before)
        if isinstance(exc, EToroRateLimitError):
            reserve.pop("last_topup_day", None)  # try again on a later tick
        _save(mirror.state, {**reserve, "last_error": str(exc)[:200]})
        mirror.logs.log("etoro_live_spy_reserve_failed", {**summary, "error": str(exc)[:300], "refused": refused})
        return None
    status = str(getattr(response, "status", "") or "").lower()
    if status in {"rejected", "cancelled"}:
        mirror._save(before)
        _save(mirror.state, {**reserve, "last_error": f"order {status}"})
        mirror.logs.log("etoro_live_spy_reserve_failed", {**summary, "status": status})
        return None
    bought = {"amount_usd": amount, "rate": rate, "order_id": getattr(response, "order_id", None), "status": status, "at": now.isoformat()}
    _save(mirror.state, {**reserve, "last_buy": bought})
    mirror.logs.log("etoro_live_spy_reserve_bought", {**summary, **bought})
    mirror._notify(
        f"{REAL_MONEY} bought SPY with idle cash. Your share: {about(amount)}, now {about(held_cost + amount)} in all."
    )
    return {**summary, "bought": amount}


# -- release (inside the mirror's copy, under its lock) -----------------------
def release_for_copy(mirror: Any, state: dict[str, Any], amount: float) -> dict[str, Any]:
    """Sell SPY worth the copy's cash shortfall before it is placed and return the mirror state
    to carry on with. No-op when off, when the free cash suffices or was never read."""

    from app.broker.etoro_live_backup_stop import fresh_rate, raise_if_refused
    from app.broker.etoro_live_mirror import CASH_RESERVE_USD

    if not enabled(mirror.settings):
        return state
    cash = _num(state.get("last_cash"))
    if cash is None:
        return state
    short = round(float(amount) - (cash - CASH_RESERVE_USD), 2)
    if short <= 0:
        return state
    if holding_usd(mirror.settings, state) <= 0:
        raise ReserveError("no_spy_to_sell")
    client = mirror.client
    reserve = load(mirror.state)
    raw = client.fetch_raw_portfolio()
    instrument_id = _instrument_id(reserve)
    held = sorted(_held(raw, instrument_id), key=lambda p: -(_num(p.get("units")) or 0.0))
    rate = fresh_rate(client, RESERVE_SYMBOL)
    if not held or not rate or rate <= 0:
        raise ReserveError("spy_not_held" if not held else "spy_rate_unknown")
    need_units = short * (1 + RELEASE_MARGIN_PCT / 100.0) / rate
    sales: list[tuple[dict[str, Any], float, bool]] = []  # planned whole before anything is sold
    for position in held:
        units = _num(position.get("units")) or 0.0
        if need_units <= 1e-9:
            break
        take = min(units, need_units)
        whole = (units - take) * rate < MIN_LEFT_USD
        take = units if whole else take
        if in_profit(position, rate, take):
            sales.append((position, take, whole))
            need_units -= take
    if need_units > 1e-9:
        raise ReserveError(AT_A_LOSS)  # nothing was sold
    sold: list[dict[str, Any]] = []
    for position, take, whole in sales:
        raise_if_refused(
            client.close_position_by_id(
                int(position["positionID"]), instrument_id, units_to_deduct=None if whole else round(take, 6)
            )
        )
        sold.append({"position_id": position["positionID"], "units": take if whole else round(take, 6), "whole": whole})
    before_credit = _credit(raw)
    confirmed = None
    deadline = time.monotonic() + RELEASE_WAIT_SECONDS
    while time.monotonic() < deadline:
        time.sleep(RELEASE_POLL_SECONDS)
        try:
            credit = _credit(client.fetch_raw_portfolio())
        except Exception:  # noqa: BLE001 - SPY is sold by now: not seen yet, and still recorded below
            credit = None
        if credit is not None and before_credit is not None and credit >= before_credit + short * 0.95:
            confirmed = credit
            break
    value = round(sum(s["units"] for s in sold) * rate, 2)
    if confirmed is not None:
        state["last_cash"] = round(confirmed, 2)
    notional = state.get("open_notional")
    if isinstance(notional, dict) and isinstance(notional.get(RESERVE_SYMBOL), dict):
        row = dict(notional[RESERVE_SYMBOL])
        row["cost_usd"] = round(max((_num(row.get("cost_usd")) or 0.0) - value, 0.0), 2)
        state["open_notional"] = {**notional, RESERVE_SYMBOL: row}
    mirror._save(state)
    event = {"short_usd": short, "sold": sold, "rate": rate, "value_usd": value, "cash_confirmed": confirmed is not None}
    _save(mirror.state, {**reserve, "instrument_id": instrument_id, "last_release": {**event, "at": utc_now().isoformat()}})
    mirror.logs.log("etoro_live_spy_reserve_released", event)
    if confirmed is None:  # an order eToro has no cash for is refused there, and that halts new copies
        mirror._notify(
            f"{REAL_MONEY} sold some SPY in profit to pay for a trade (your share: {about(value)}), but the cash "
            "came too late, so the trade is skipped. SPY is bought again on the next trading day."
        )
        raise ReserveError(CASH_LATE)
    return state
