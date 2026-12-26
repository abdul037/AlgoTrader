"""A small real-money trial of two unproven daily strategies (operator 2026-12-26: "for real
money, and 2x at least leverage, plan for that"). OFF unless ``etoro_live_trial_leverage`` is
exactly 1 or 2; any other value is off.

The eToro live copy (app/broker/etoro_live_mirror.py) takes only strategies that have passed, and
none has. With the trial on it also copies a paper-only LONG of the keys in ``TRIAL_KEYS``, at 2x
(eToro's Amount is margin: half the position) or, at 1, the same position bought outright.

What it sets aside, for these orders only -- every "it must be proven first" rule of the copy:
the paper-only tag, the pooled evidence bar and its 24-hour streak, and the signal's own backtest
check. The paper record is kept but read with paper-only trades in it: at least 3 closed longs of
that key with a positive total, so a key that starts losing on paper stops being copied.

What stays: every other rule of the copy (no shorts, the planner's buy-now label, no chasing, a
stop at most 8% away and a target, 3 trades a day, 9 positions, 4 a group, the daily loss stop,
halts, 100% of equity in positions), the operator's retired strategies and stopped keys, the
backup stop, the exit copy, and the main bot staying on paper.

Its own limits, in AlgoBot's dollars (its $10,000 is virtual; the operator's real money is a copy
at about a tenth):

* at most ``MAX_POSITIONS_USD`` in open trial positions ($1,000 of cash at 2x), from free cash
  only: it never sells the SPY reserve to pay for a trade;
* one trade loses at most 0.5% of equity at its stop, and never more than what is left of
  ``LOSS_STOP_USD`` after the results so far and the losses at the stops of its open trades;
* a permanent stop: once closed results plus open ones reach -``LOSS_STOP_USD`` the trial closes
  its open positions and never opens another (``STOPPED_KEY``, kept in the database: a restart or
  a changed setting does not clear it). A gap past a stop can take it somewhat further.

The trades are listed in ``LEDGER_KEY``, written BEFORE each order is sent. A trade whose order
timed out has no scorecard card: it counts as lost at its stop and as still open. Anything that
cannot be read refuses new trades and stops nothing.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from app.broker.etoro_live_copy import REAL_MONEY, about, result_line
from app.utils.time import utc_now

TRIAL_KEYS = frozenset({"inside_bar_narrow_range_breakout:1d", "momentum_breakout:1d"})
MAX_POSITIONS_USD = 2_000.0
LOSS_STOP_USD = 200.0
MIN_TRADE_USD = 200.0  # a smaller position is not worth its costs: the trial then stands still
COST_PCT = 0.35  # opening, closing and spread, % of the position (eToro quotes of 2026-12-26)
LEDGER_KEY = "etoro_live:trial"
STOPPED_KEY = "etoro_live:trial_stopped"
EXIT_REASON = "trial_stop"

STOPPED = "etoro_live_trial_stopped"
UNKNOWN = "etoro_live_trial_result_unknown"
NO_LOSS_ROOM = "etoro_live_trial_loss_room"
SIZE_CAP = "etoro_live_trial_size_cap"  # a room, checked by the mirror's _copy_amount


@dataclass(frozen=True)
class Book:
    """The trial so far. ``realized``: closed results; ``at_stops``: what its open trades lose at
    their stops (positive); ``open_now``: their result at fresh prices; ``unknown``: a closed
    trade has no result yet."""

    realized: float = 0.0
    at_stops: float = 0.0
    open_now: float = 0.0
    positions_usd: float = 0.0
    unknown: bool = False


def leverage(settings: Any) -> int:
    """1 or 2 when the trial is on, else 0."""

    value = getattr(settings, "etoro_live_trial_leverage", 0)
    return value if type(value) is int and value in (1, 2) else 0


def order_leverage(settings: Any, order: Any) -> int:
    """The leverage the trial copies ``order`` at, or 0 when the order is not the trial's: only a
    paper-only long of a trial key (a copyable order goes the ordinary way, at 1x)."""

    from app.broker.etoro_live_paper_record import record_key
    from app.performance.paper_only import is_paper_only
    from app.risk.short_side import order_opens_short, side_value

    metadata = getattr(order, "metadata", None)
    if not leverage(settings) or not is_paper_only(metadata) or order_opens_short(order):
        return 0
    key = record_key(getattr(order, "strategy_name", None), metadata.get("timeframe"))
    return leverage(settings) if side_value(order.side) == "buy" and key in TRIAL_KEYS else 0


def practice_records(repository: Any) -> dict[str, tuple[int, float]] | None:
    """The paper record of the trial's keys: closed longs, paper-only ones included."""

    from app.broker.etoro_live_paper_record import RECORD_ROWS, paper_records
    from app.risk.short_side import metadata_is_short, side_value

    if repository is None:
        return None
    try:
        longs = [
            trade
            for trade in repository.list(limit=RECORD_ROWS)
            if side_value(getattr(trade, "side", "")) != "sell"
            and not metadata_is_short(getattr(trade, "payload", None))
        ]
        return paper_records(longs, include_paper_only=True)
    except Exception:  # noqa: BLE001 - an unreadable ledger refuses the copy
        return None


def read_book(runtime_state: Any) -> Book | None:
    """The trial's results and open positions, or None when a record cannot be read."""

    from app.broker.etoro_live_backup_stop import MARKS_KEY, POSITIONS_KEY
    from app.broker.etoro_live_scorecard import SCORECARD_KEY

    try:
        ledger, cards, marks, snapshot = (
            json.loads(runtime_state.get(key) or "{}")
            for key in (LEDGER_KEY, SCORECARD_KEY, MARKS_KEY, POSITIONS_KEY)
        )
    except (TypeError, ValueError):
        return None
    if not all(isinstance(record, dict) for record in (ledger, cards, marks, snapshot)):
        return None
    realized = at_stops = open_now = positions = 0.0
    unknown = False
    for entry in ledger.values():
        size, risk = _positive(_get(entry, "position_usd")), _positive(_get(entry, "risk_usd"))
        if size is None or risk is None:
            return None
        card = cards.get(str(entry.get("order_id") or ""))
        status = _get(card, "status")
        if status == "not_filled":
            continue
        if status == "closed":
            result = _closed_result(card)
            unknown = unknown or result is None
            realized += -risk if result is None else result
        elif status in {"open", "pending_fill"}:
            fees = _fees(snapshot, card)
            positions += size
            at_stops += max(_loss_at_stop(card, size) or risk, 0.0) + fees
            open_now += _open_result(card, size, marks) - fees
        else:  # sent, but no card: it may be open and unfollowed
            positions += size
            realized -= risk
    return Book(round(realized, 2), round(at_stops, 2), round(open_now, 2), positions, unknown)


def stake(book: Book, base: float | None, stop_pct: float | None) -> float | None:
    """The position to open: the copy's own size (``base``: 0.5% of equity at the stop), within
    the trial's size and what is left of its loss budget. None when unsized or too small."""

    if base is None or stop_pct is None or not stop_pct > 0:
        return None
    left = LOSS_STOP_USD + min(book.realized, 0.0) - book.at_stops
    amount = round(min(base, MAX_POSITIONS_USD, left * 100.0 / (stop_pct + COST_PCT)), 2)
    return amount if math.isfinite(amount) and amount >= MIN_TRADE_USD else None


def summary(settings: Any, runtime_state: Any) -> dict[str, Any]:
    """The trial's status for the page and the daily report (AlgoBot dollars; display only)."""

    try:
        trades = len(_ledger(runtime_state))
    except (TypeError, ValueError):
        trades = None
    book = read_book(runtime_state)
    return {
        "leverage": leverage(settings),
        "stopped": bool(runtime_state.get(STOPPED_KEY)),
        "trades": trades,
        "result_usd": None if book is None else round(book.realized + book.open_now, 2),
        "limit_usd": LOSS_STOP_USD,
    }


def blockers(runtime_state: Any, book: Book | None) -> list[str]:
    """Why the trial may open nothing at all."""

    if runtime_state.get(STOPPED_KEY):
        return [STOPPED]
    return [UNKNOWN] if book is None or book.unknown else []


def record_intent(mirror: Any, proposal: Any, position_usd: float) -> None:
    """Write-ahead: the trade is in the ledger, at its loss at the stop, before it is sent."""

    from app.broker.etoro_live_mirror import stop_distance_pct

    order = proposal.order
    stop_pct = stop_distance_pct(order.proposed_price, order.stop_loss) or 100.0
    ledger = _ledger(mirror.state)
    ledger[str(proposal.id)] = {
        "symbol": order.symbol.upper(),
        "strategy_name": order.strategy_name,
        "position_usd": round(float(position_usd), 2),
        "risk_usd": round(float(position_usd) * (stop_pct + COST_PCT) / 100.0, 2),
        "at": utc_now().isoformat(),
    }
    mirror.state.set(LEDGER_KEY, json.dumps(ledger))


def drop_intent(mirror: Any, proposal: Any) -> None:
    """The order was refused or never sent: it is no trade."""

    ledger = _ledger(mirror.state)
    if ledger.pop(str(proposal.id), None) is not None:
        mirror.state.set(LEDGER_KEY, json.dumps(ledger))


def attach_order(mirror: Any, proposal: Any, order_id: Any) -> None:
    """Link the ledger's trade to its scorecard card (keyed by eToro's order id, else ours)."""

    ledger = _ledger(mirror.state)
    entry = ledger.get(str(proposal.id))
    if isinstance(entry, dict):
        entry["order_id"] = str(order_id or proposal.id)
        mirror.state.set(LEDGER_KEY, json.dumps(ledger))


def check_stop(mirror: Any) -> list[str]:
    """Guard step: stop the trial for good at -``LOSS_STOP_USD`` and close what it holds, then
    keep trying until nothing of it is open. Runs whatever the setting says, so switching the
    trial off never leaves its open trades without this stop. Returns the symbols closed."""

    from app.broker.etoro_live_backup_stop import _lock
    from app.broker.etoro_live_mirror import client_problem

    if not mirror.state.get(LEDGER_KEY):
        return []
    with _lock(mirror):
        stopped = bool(mirror.state.get(STOPPED_KEY))
        if not stopped:
            book = read_book(mirror.state)
            if book is None or book.realized + min(book.open_now, 0.0) > -LOSS_STOP_USD:
                return []
            # Closed losses alone are final. An open one counts only at a regular-hours price: a
            # thin quote outside the session must not end the trial.
            if book.realized > -LOSS_STOP_USD and not _market_open(mirror):
                return []
            total = round(book.realized + min(book.open_now, 0.0), 2)
            mirror.state.set(
                STOPPED_KEY, json.dumps({"at": utc_now().isoformat(), "result_usd": total})
            )
            mirror.logs.log("etoro_live_trial_stopped", {"result_usd": total})
            mirror._notify(
                f"{REAL_MONEY} the trial has stopped for good: it reached its loss limit. Your share "
                f"of the loss: {about(-total)}. Its open trades are being closed; it opens no more."
            )
        if client_problem(mirror.client) or not _open_cards(mirror) or not _market_open(mirror):
            return []
        return _close_all(mirror)


def _close_all(mirror: Any) -> list[str]:
    from app.broker.etoro_live_backup_stop import forget_stop, fresh_rate
    from app.broker.etoro_live_exit_copy import _close
    from app.broker.etoro_live_scorecard import _load, _mark_closed, _save

    closed: list[str] = []
    for key, card in _open_cards(mirror).items():
        symbol = str(card.get("symbol") or "").upper()
        if _close(mirror, card, symbol, why="after the trial's loss stop") is None:
            continue  # logged; retried on the next tick
        try:
            rate = fresh_rate(mirror.client, symbol)
        except Exception:  # noqa: BLE001 - closed all the same; eToro's history gives the price
            rate = None
        _mark_closed(card, rate or float(card.get("open_rate") or 0.0), EXIT_REASON)
        if rate is None:
            card.update(close_rate=None, realized_r=None, pnl_usd=None, close_rate_missing=True)
        cards = _load(mirror)
        cards[key] = card
        _save(mirror, cards)
        forget_stop(mirror, symbol)
        mirror.logs.log("etoro_live_trial_closed", {"symbol": symbol, "rate": rate})
        mirror._notify(
            f"{REAL_MONEY} closed {symbol}: the trial reached its loss limit.{result_line(card)}"
        )
        closed.append(symbol)
    return closed


def _open_cards(mirror: Any) -> dict[str, dict[str, Any]]:
    from app.broker.etoro_live_scorecard import _load

    ids = {str(entry.get("order_id") or "") for entry in _ledger(mirror.state).values()}
    return {
        key: card
        for key, card in _load(mirror).items()
        if key in ids and card.get("status") == "open" and card.get("position_ids")
    }


def _market_open(mirror: Any) -> bool:
    """Alpaca's clock; False when it is missing or cannot be read (asked again next tick)."""

    read = getattr(mirror, "market_open", None)
    try:
        return bool(read()) if read is not None else False
    except Exception:  # noqa: BLE001
        return False


def _ledger(runtime_state: Any) -> dict[str, dict[str, Any]]:
    """The trial's trades; raises when unreadable (it must never be overwritten as empty)."""

    ledger = json.loads(runtime_state.get(LEDGER_KEY) or "{}")
    if not isinstance(ledger, dict):
        raise ValueError("the eToro live trial's ledger is not a JSON object")
    return ledger


def _closed_result(card: dict[str, Any]) -> float | None:
    """Profit less fees. eToro's fees are a cost when positive, a dividend when negative; a
    dividend is not counted."""

    for name in ("etoro_net_profit_usd", "pnl_usd"):
        value = _number(card.get(name))
        if value is not None:
            return value - max(_number(card.get("etoro_fees_usd")) or 0.0, 0.0)
    return None


def _loss_at_stop(card: dict[str, Any], size: float) -> float | None:
    entry = _positive(card.get("open_rate")) or _positive(card.get("signal_price"))
    stop = _positive(card.get("stop_loss"))
    return size * ((1.0 - stop / entry) + COST_PCT / 100.0) if entry and stop else None


def _open_result(card: dict[str, Any], size: float, marks: dict[str, Any]) -> float:
    """The open trade's result at its latest eToro price; 0 without a fresh one."""

    from app.broker.etoro_live_room import MARK_MAX_AGE_MINUTES

    mark = marks.get(str(card.get("symbol") or "").upper())
    entry, rate = _positive(card.get("open_rate")), _positive(_get(mark, "rate"))
    try:
        seen = datetime.fromisoformat(str(_get(mark, "at")))
        fresh = seen >= utc_now() - timedelta(minutes=MARK_MAX_AGE_MINUTES)
    except (TypeError, ValueError):
        fresh = False
    return size * (rate / entry - 1.0) if entry and rate and fresh else 0.0


def _fees(snapshot: dict[str, Any], card: dict[str, Any]) -> float:
    """What eToro has charged so far on the card's positions (nightly fees at 2x)."""

    ids = {str(i) for i in card.get("position_ids") or []}
    rows = snapshot.get("positions") if isinstance(snapshot.get("positions"), list) else []
    return sum(
        max(_number(row.get("totalFees")) or 0.0, 0.0)
        for row in rows
        if isinstance(row, dict) and str(row.get("positionID")) in ids
    )


def _get(record: Any, name: str) -> Any:
    return record.get(name) if isinstance(record, dict) else None


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _positive(value: Any) -> float | None:
    number = _number(value)
    return number if number is not None and number > 0 else None
