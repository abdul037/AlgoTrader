"""A small real-money trial of two unproven daily strategies (operator 2026-12-26: "for real
money, and 2x at least leverage, plan for that"). It never ran: both strategies failed on past
prices the same day, so ``TRIAL_KEYS`` is empty and it copies nothing. It is also OFF unless
``etoro_live_trial_leverage`` is exactly 1 or 2.

The eToro live copy (app/broker/etoro_live_mirror.py) takes only strategies that have passed, and
none has. With the trial on it also copies a paper-only LONG of the keys in ``TRIAL_KEYS``, at 2x
(eToro's Amount is margin: half the position) or, at 1, the same position bought outright.

What it sets aside, for these orders only -- every "it must be proven first" rule of the copy:
the paper-only tag, the pooled evidence bar and its 24-hour streak, the signal's own backtest
check, and the planner's "buy now" label (it needs a score of 85, which a signal failing its own
backtest cannot reach: 0 of 50 plans had it on 2026-12-26). The paper record is kept but read with paper-only trades in it: at least 3 closed longs of
that key with a positive total, so a key that starts losing on paper stops being copied.

What stays: every other rule of the copy (no shorts, no chasing, a stop at most 8% away and a target, 3 trades a day, 9 positions, 4 a group, the daily loss stop,
halts, 100% of equity in positions), the operator's retired strategies and stopped keys, the
backup stop, the exit copy, and the main bot staying on paper.

Its own limits, in AlgoBot's dollars (its $10,000 is virtual; the operator's real money is a copy
at about a tenth):

* at most ``MAX_TRADE_USD`` in one stock and ``MAX_POSITIONS_USD`` in open trial positions, from
  free cash only: it never sells the SPY reserve to pay for a trade;
* one trade loses at most 0.5% of equity at its stop, costs included, and never more than what is
  left of ``LOSS_STOP_USD`` after the results so far and the losses at the stops of its open trades;
* no entry when the company reports earnings within ``EARNINGS_SESSIONS`` sessions, or when that is
  not known, and none when eToro's own price is unknown or over ``MAX_PRICE_DRIFT_PCT`` above plan;
* a permanent stop: once closed results plus open ones reach -``LOSS_STOP_USD`` the trial closes
  its open positions and never opens another (``STOPPED_KEY``, kept in the database: a restart or
  a changed setting does not clear it). A gap past a stop can take it further: a 20% gap in one
  full trade costs about $200 by itself.

The trades are listed in ``LEDGER_KEY``, written BEFORE each order is sent. For the size of the next
trade the sum is cautious: a trade with no known result, or whose order timed out, counts as lost at
its stop. The permanent stop counts only results that are final (eToro's own, or an estimate
``SETTLE_MINUTES`` old), so a price that could not be read never ends the trial. Anything that cannot
be read refuses new trades and stops nothing.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.broker.etoro_live_copy import REAL_MONEY, about, result_line
from app.utils.time import utc_now

# Empty since 2026-12-26: inside_bar_narrow_range_breakout:1d and momentum_breakout:1d failed on past
# prices (-0.008R a trade at 1x, -0.129R at 2x; OPS_LOG), so the switch alone can buy nothing.
TRIAL_KEYS: frozenset[str] = frozenset()
MAX_POSITIONS_USD = 2_000.0
MAX_TRADE_USD = 1_000.0  # one stock: a 20% overnight gap then costs about $200, not $400
LOSS_STOP_USD = 200.0
MIN_TRADE_USD = 200.0  # a smaller position is not worth its costs: the trial then stands still
SPENT_USD = 5.0  # with nothing open and less than this left, no trade fits: the trial is over
COMMISSION_PCT = 0.15  # each way, at least $1; eToro's profit and fee figures leave it out
COST_PCT = 0.35  # opening, closing and spread, % of the position (eToro quotes of 2026-12-26)
NIGHTS_PCT_AT_2X = 0.3  # about ten nights' fees at 2x ($0.29 a night on $1,000)
SETTLE_MINUTES = 30  # an estimated close is final after this: eToro's own figure is in by then
EARNINGS_SESSIONS = 10
MAX_PRICE_DRIFT_PCT = 1.0
NEW_YORK = ZoneInfo("America/New_York")
LEDGER_KEY = "etoro_live:trial"
STOPPED_KEY = "etoro_live:trial_stopped"
EXIT_REASON = "trial_stop"

STOPPED = "etoro_live_trial_stopped"
UNKNOWN = "etoro_live_trial_result_unknown"
NO_LOSS_ROOM = "etoro_live_trial_loss_room"
SIZE_CAP = "etoro_live_trial_size_cap"  # a room, checked by the mirror's _copy_amount
EARNINGS_DUE = "etoro_live_trial_earnings_due"
EARNINGS_UNKNOWN = "etoro_live_trial_earnings_unknown"
NOT_SPY = "etoro_live_trial_not_spy"  # SPY is the idle-cash reserve
PRICE_UNKNOWN = "etoro_live_trial_price_unknown"
PRICE_MOVED = "etoro_live_trial_price_moved"


@dataclass(frozen=True)
class Book:
    """The trial so far. ``realized``: closed results, a trade with none or without a card counted
    as lost at its stop; ``settled``: the final ones alone; ``known``: those and the estimates; ``at_stops``: what its open trades lose
    at their stops (positive); ``open_now``: their result at fresh prices; ``unknown``: a closed
    trade has no result yet; ``unconfirmed``: symbols whose order eToro never confirmed."""

    realized: float = 0.0
    settled: float = 0.0
    known: float = 0.0
    at_stops: float = 0.0
    open_now: float = 0.0
    positions_usd: float = 0.0
    unknown: bool = False
    unconfirmed: tuple[str, ...] = ()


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


def read_book(runtime_state: Any, *, prices_since: datetime | None = None) -> Book | None:
    """The trial's results and open positions, or None when a record cannot be read.
    ``prices_since``: an older price of an open trade is not used."""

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
    realized = settled = known = at_stops = open_now = positions = 0.0
    unknown, unconfirmed = False, []
    for proposal_id, entry in ledger.items():
        size, risk = _positive(_get(entry, "position_usd")), _positive(_get(entry, "risk_usd"))
        if size is None or risk is None:
            return None
        card = _card_of(cards, proposal_id, entry)[1]
        status = _get(card, "status")
        if status == "not_filled":
            continue
        if status == "closed":
            result = _closed_result(card, size)
            unknown = unknown or result is None
            realized += -risk if result is None else result
            known += result or 0.0
            settled += result if result is not None and _is_final(card) else 0.0
        elif status in {"open", "pending_fill"}:
            fees = _fees(snapshot, card)
            positions += size
            at_stops += max(_loss_at_stop(card, size) or risk, 0.0) + fees
            open_now += _open_result(card, size, marks, prices_since) - fees
        else:  # sent, but no card: it may be open and unfollowed
            positions += size
            realized -= risk
            unconfirmed.append(str(entry.get("symbol") or "?"))
    return Book(
        realized=round(realized, 2), settled=round(settled, 2), known=round(known, 2), at_stops=round(at_stops, 2),
        open_now=round(open_now, 2), positions_usd=positions, unknown=unknown,
        unconfirmed=tuple(unconfirmed),
    )


def cost_pct(leverage_used: int) -> float:
    """What a trade is taken to cost, % of the position: at 2x also about ten nights' fees."""

    return COST_PCT + (NIGHTS_PCT_AT_2X if leverage_used > 1 else 0.0)


def stake(book: Book, base: float | None, stop_pct: float | None, leverage_used: int = 1) -> float | None:
    """The position to open: the copy's own size (``base`` loses 0.5% of equity at the stop, here
    cut so that it does with its costs), within one trade's size and what is left of the loss
    budget. None when unsized or too small."""

    if base is None or stop_pct is None or not stop_pct > 0:
        return None
    left, lost_pct = LOSS_STOP_USD + min(book.realized, 0.0) - book.at_stops, stop_pct + cost_pct(leverage_used)
    amount = round(min(base * stop_pct / lost_pct, MAX_TRADE_USD, left * 100.0 / lost_pct), 2)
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


def blockers(runtime_state: Any, book: Book | None, symbol: str) -> list[str]:
    """Why the trial may not open ``symbol``, or anything at all."""

    from app.broker.etoro_live_spy_reserve import RESERVE_SYMBOL

    if runtime_state.get(STOPPED_KEY):
        return [STOPPED]
    reasons = [UNKNOWN] if book is None or book.unknown else []
    if symbol.upper() == RESERVE_SYMBOL:
        return [*reasons, NOT_SPY]
    earnings = earnings_blocker(runtime_state, symbol)
    return [*reasons, earnings] if earnings else reasons


def earnings_blocker(runtime_state: Any, symbol: str) -> str | None:
    """Earnings inside the holding window, or a date nobody knows (the bot's own earnings record;
    it blocks nothing on paper). Most of a trade's worst losses are gaps after a report."""

    from app.workflow.earnings_calendar import CACHE_KEY, reports_earnings
    from app.workflow.event_risk import assess, next_session

    if not reports_earnings(symbol.upper()):
        return None
    try:
        today = utc_now().astimezone(NEW_YORK).date()
        cached = json.loads(runtime_state.get(CACHE_KEY) or "{}")
        flag = assess(
            cached["symbols"].get(symbol.upper()), signal_day=today, entry_day=next_session(today),
            hold=EARNINGS_SESSIONS, today=today,
        )
    except Exception:  # noqa: BLE001 - an unreadable record is an unknown date
        return EARNINGS_UNKNOWN
    if flag["would_block"]:
        return EARNINGS_DUE
    return None if flag["reason"] == "no_earnings_in_window" and flag["earnings_date"] else EARNINGS_UNKNOWN


def price_blocker(mirror: Any, order: Any) -> str | None:
    """Reads eToro's instrument and price before anything is written or sent: a lookup that fails
    then costs nothing, and a price that has left the plan is not bought."""

    from app.broker.etoro_live_backup_stop import fresh_rate

    try:
        mirror.client._search_instrument(order.symbol)  # the order's own lookup, kept by the client
        rate = fresh_rate(mirror.client, order.symbol)
    except Exception:  # noqa: BLE001
        return PRICE_UNKNOWN
    plan, stop = _positive(order.proposed_price), _positive(order.stop_loss)
    if rate is None or plan is None or stop is None:
        return PRICE_UNKNOWN
    return PRICE_MOVED if rate > plan * (1.0 + MAX_PRICE_DRIFT_PCT / 100.0) or rate <= stop else None


def has_open(runtime_state: Any) -> bool:
    """Whether a trial position is, or may be, open (True when it cannot be told)."""

    if not runtime_state.get(LEDGER_KEY):
        return False
    book = read_book(runtime_state)
    return book is None or book.positions_usd > 0


def paper_only_note(settings: Any) -> str:
    """What a paper-only message says about eToro."""

    return "only the small trial may copy it to eToro" if leverage(settings) else "not copied to eToro"


def record_intent(mirror: Any, proposal: Any, position_usd: float, leverage_used: int = 1) -> None:
    """Write-ahead: the trade is in the ledger, at its loss at the stop, before it is sent."""

    from app.broker.etoro_live_mirror import stop_distance_pct

    order = proposal.order
    stop_pct = stop_distance_pct(order.proposed_price, order.stop_loss) or 100.0
    ledger = _ledger(mirror.state)
    ledger[str(proposal.id)] = {
        "symbol": order.symbol.upper(),
        "strategy_name": order.strategy_name,
        "position_usd": round(float(position_usd), 2),
        "risk_usd": round(float(position_usd) * (stop_pct + cost_pct(leverage_used)) / 100.0, 2),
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
            book = read_book(mirror.state, prices_since=_session_open())
            if book is None:
                return []
            idle = not (book.positions_usd or book.unknown)
            limit = LOSS_STOP_USD - (SPENT_USD if idle else 0.0)
            # An estimate never adds to the loss that ends the trial, but a gain not yet final counts.
            closed = max(book.settled, book.known)
            total = round(closed + min(book.open_now, 0.0), 2)
            # Final losses count at any hour. An open one counts only at a price of this session: a
            # thin quote outside it must not end the trial.
            if total > -limit or (closed > -limit and not _market_open(mirror)):
                return []
            mirror.state.set(
                STOPPED_KEY, json.dumps({"at": utc_now().isoformat(), "result_usd": total})
            )
            mirror.logs.log("etoro_live_trial_stopped", {"result_usd": total})
            mirror._notify(
                f"{REAL_MONEY} the trial has stopped for good: it reached its loss limit. Your share "
                f"of the loss: {about(-total)}. Its open trades are being closed; it opens no more."
                + (
                    f" eToro never confirmed the order for {', '.join(book.unconfirmed)}: if it is "
                    "open there, close it by hand."
                    if book.unconfirmed else ""
                )
            )
        if client_problem(mirror.client) or not _open_cards(mirror) or not _market_open(mirror):
            return []
        return _close_all(mirror)


def _close_all(mirror: Any) -> list[str]:
    from app.broker.etoro_live_backup_stop import forget_stop, fresh_rate
    from app.broker.etoro_live_close_orders import drop
    from app.broker.etoro_live_exit_copy import _close
    from app.broker.etoro_live_scorecard import _load, _mark_closed, _save

    closed: list[str] = []
    for key, card in _open_cards(mirror).items():
        symbol = str(card.get("symbol") or "").upper()
        if _close(mirror, card, symbol, why="after the trial's loss stop", reason=EXIT_REASON) is None:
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
        drop(mirror, card.get("position_ids"))
        mirror.logs.log("etoro_live_trial_closed", {"symbol": symbol, "rate": rate})
        mirror._notify(
            f"{REAL_MONEY} closed {symbol}: the trial reached its loss limit.{result_line(card)}"
        )
        closed.append(symbol)
    return closed


def _open_cards(mirror: Any) -> dict[str, dict[str, Any]]:
    from app.broker.etoro_live_scorecard import _load

    cards = _load(mirror)
    own = (_card_of(cards, proposal_id, entry) for proposal_id, entry in _ledger(mirror.state).items())
    return {
        key: card for key, card in own
        if key is not None and card.get("status") == "open" and card.get("position_ids")
    }


def _card_of(cards: dict[str, Any], proposal_id: str, entry: Any) -> tuple[str | None, Any]:
    """The trade's scorecard card: by eToro's order id, else (the link was not saved) by proposal."""

    key = str(_get(entry, "order_id") or "")
    if isinstance(cards.get(key), dict):
        return key, cards[key]
    for key, card in cards.items():
        if proposal_id and str(_get(card, "proposal_id") or "") == str(proposal_id):
            return key, card
    return None, None


def _session_open() -> datetime:
    now = utc_now().astimezone(NEW_YORK)
    return datetime.combine(now.date(), time(9, 30), tzinfo=NEW_YORK)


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


def _closed_result(card: dict[str, Any], size: float) -> float | None:
    """Profit less fees and commissions: the worse of eToro's figure and the price's, since eToro's
    reads as 0 when it is missing. Its fees are a cost when positive, a dividend when negative; a
    dividend is not counted."""

    values = [_number(card.get(name)) for name in ("etoro_net_profit_usd", "pnl_usd")]
    known = [value for value in values if value is not None]
    if not known:
        return None
    return min(known) - max(_number(card.get("etoro_fees_usd")) or 0.0, 0.0) - _commissions(size)


def _commissions(size: float) -> float:
    return 2.0 * max(1.0, size * COMMISSION_PCT / 100.0)


def _is_final(card: dict[str, Any]) -> bool:
    if _number(card.get("etoro_net_profit_usd")) is not None:
        return True
    try:
        seen = datetime.fromisoformat(str(card.get("closed_seen_at") or card.get("exit_copied_at")))
        return seen <= utc_now() - timedelta(minutes=SETTLE_MINUTES)
    except (TypeError, ValueError):
        return False


def _loss_at_stop(card: dict[str, Any], size: float) -> float | None:
    entry = _positive(card.get("open_rate")) or _positive(card.get("signal_price"))
    stop = _positive(card.get("stop_loss"))
    return size * ((1.0 - stop / entry) + COST_PCT / 100.0) if entry and stop else None


def _open_result(
    card: dict[str, Any], size: float, marks: dict[str, Any], since: datetime | None
) -> float:
    """The open trade's result at its latest eToro price, commissions off; 0 without a fresh one."""

    from app.broker.etoro_live_room import MARK_MAX_AGE_MINUTES

    mark = marks.get(str(card.get("symbol") or "").upper())
    entry, rate = _positive(card.get("open_rate")), _positive(_get(mark, "rate"))
    try:
        seen = datetime.fromisoformat(str(_get(mark, "at")))
        fresh = seen >= utc_now() - timedelta(minutes=MARK_MAX_AGE_MINUTES) and (since is None or seen >= since)
    except (TypeError, ValueError):
        fresh = False
    return size * (rate / entry - 1.0) - _commissions(size) if entry and rate and fresh else 0.0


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
