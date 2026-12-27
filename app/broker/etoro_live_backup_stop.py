"""Backup stop for eToro LIVE positions (operator decision 2026-10-04).

eToro filled the ETH test with the requested target but set its own stop-loss at
exactly -10% of the fill ($2,428.34) instead of the strategy's $2,581.80 (-4.31%).
The operator chose a backup stop: on every maintenance tick the bot reads a fresh
eToro price and closes a live position itself once the price is at or below the
stop the strategy asked for. eToro's own stop stays as the outer safety net.
Ticks are a few minutes apart, so a fast move can fill below the level.

Mirrored entries record their intended stop under ``STOPS_KEY``; the one-off
crypto test keeps its stop in its own state and calls ``fresh_rate`` directly.
"""

from __future__ import annotations

import json
import logging
import time
from contextlib import nullcontext
from datetime import timedelta
from typing import Any

from app.broker.etoro_live_copy import REAL_MONEY
from app.broker.etoro_rate_limit import EToroRateLimitError
from app.utils.time import utc_now

logger = logging.getLogger(__name__)

STOPS_KEY = "etoro_live:intended_stops"
# eToro's own price per open live position, saved each tick for the scorecard page's live P/L
# (operator 2026-10-07: "it should be based on eToro"). Display only; nothing trades on it.
MARKS_KEY = "etoro_live:marks"
# The live account's positions exactly as eToro reports them (operator 2026-10-07: "show the
# actual eToro trade and P/L"). Display only; nothing trades on it.
POSITIONS_KEY = "etoro_live:positions"
_POSITION_FIELDS = (
    "positionID",
    "instrumentID",
    "isBuy",
    "leverage",
    "units",
    "amount",
    "openRate",
    "openDateTime",
    "stopLossRate",
    "takeProfitRate",
    "totalFees",
    "unrealizedPnL",
    "netProfit",
    "pnL",
    "pnl",
)
# The AlgoBot account's value at eToro's prices, one point a guard tick, for the scorecard's
# live view (operator 2026-11-04: "it should be live ... how the portfolio is growing").
# Display only; nothing trades on it. Points of the current New York date; ``prev_close`` is
# the last value of the previous date, so today's change is the last point less it.
VALUE_KEY = "etoro_live:value_history"
VALUE_MAX_POINTS = 600
UNSEEN_GRACE_MINUTES = 24 * 60  # never-seen entry (e.g. an order queued before the open) ages out
CLOSE_RECHECK_SECONDS = 3.0


def fresh_rate(client: Any, symbol: str) -> float | None:
    """Current eToro rate for ``symbol`` from a fresh search (the client caches its own)."""

    normalized = symbol.upper().strip()
    payload = client._request(
        "GET", "/market-data/search", params={"internalSymbolFull": normalized}
    )
    items = (payload or {}).get("items", []) or []
    exact = next(
        (i for i in items if str(i.get("internalSymbolFull", "")).upper() == normalized), None
    )
    rate = float((exact or {}).get("currentRate") or 0.0)
    return rate if rate > 0 else None


def raise_if_refused(answer: Any) -> None:
    """A close eToro rejects or cancels has sold nothing, or only a part: a failure like any other,
    so the position keeps its stop and the close is tried again (review 2026-12-26)."""

    status = str(getattr(answer, "status", "") or "").lower()
    if status in {"rejected", "cancelled", "partially_filled"}:
        raise RuntimeError(f"eToro answered {status}")


def remember_stop(mirror: Any, symbol: str, stop: float | None, instrument_id: int | None) -> None:
    """Record the strategy's stop for a freshly mirrored entry."""

    if stop is None:
        return
    with _lock(mirror):
        _remember(mirror, symbol, stop, instrument_id)


def forget_stop(mirror: Any, symbol: str) -> None:
    """Drop a recorded stop (its order was refused, so no position exists)."""

    with _lock(mirror):
        stops = _load(mirror)
        if stops.pop(symbol.upper(), None) is not None:
            _save(mirror, stops)


def check_backup_stops(mirror: Any) -> list[dict[str, Any]] | None:
    """Close any mirrored position whose fresh price is at or below its intended stop."""

    with _lock(mirror):
        return _check(mirror)


def _remember(mirror: Any, symbol: str, stop: float, instrument_id: int | None) -> None:
    stops = _load(mirror)
    stops[symbol.upper()] = {
        "stop": float(stop),
        "instrument_id": instrument_id,
        "recorded_at": utc_now().isoformat(),
    }
    _save(mirror, stops)


def portfolio_positions(raw: Any) -> list[dict[str, Any]] | None:
    """Positions from a raw eToro portfolio read, or None when the read is not a
    well-formed portfolio (empty body, no ``clientPortfolio``, no ``credit``, positions
    not a list). Callers must change nothing on None (review 2026-10-05)."""

    portfolio = raw.get("clientPortfolio") if isinstance(raw, dict) else None
    if not isinstance(portfolio, dict) or portfolio.get("credit") is None:
        return None
    positions = portfolio.get("positions")
    return positions if isinstance(positions, list) else None


def _check(mirror: Any) -> list[dict[str, Any]] | None:
    from app.broker.etoro_live_close_orders import asked, asked_for, follow_unwanted, sell
    from app.broker.etoro_live_mirror import client_problem

    from app.broker.etoro_live_spy_reserve import RESERVE_SYMBOL, reserve_instrument_id

    stops = _load(mirror)
    spy_id = reserve_instrument_id(mirror.settings, mirror.state)  # the SPY reserve: priced too
    if (not stops and spy_id is None) or client_problem(mirror.client):
        return None
    client = mirror.client
    raw = client.fetch_raw_portfolio()
    positions = portfolio_positions(raw)
    if positions is None:
        return None  # malformed/empty read: keep every stop, try again next tick
    _save_positions(mirror, raw, positions, stops, spy_id)
    grace = (utc_now() - timedelta(minutes=UNSEEN_GRACE_MINUTES)).isoformat()
    closed: list[dict[str, Any]] = []
    remaining: dict[str, Any] = {}
    marks: dict[str, Any] = {}
    for symbol, info in stops.items():
        instrument_id = info.get("instrument_id")
        if not instrument_id:
            try:
                instrument_id = int(client._search_instrument(symbol)["instrument_id"])
                info["instrument_id"] = instrument_id
            except Exception:  # noqa: BLE001 - try again next tick
                remaining[symbol] = info
                continue
        held = [p for p in positions if int(p.get("instrumentID") or 0) == int(instrument_id)]
        if not held:
            # Seen before and now gone -> closed at eToro: drop. Never seen -> it may still be
            # a pending order (queued before the open): keep it until it ages out.
            if not info.get("seen") and str(info.get("recorded_at") or "") > grace:
                remaining[symbol] = info
            order = info.get("seen") and asked_for(
                mirror, int(instrument_id), why="bot_backup_stop", since=str(info.get("recorded_at") or "")
            )
            if order:  # sold by this stop on an earlier tick, and gone from eToro's list now
                try:  # what it sold at is nearer to the price now than to the one it was sent at
                    rate = fresh_rate(client, symbol)
                except Exception:  # noqa: BLE001
                    rate = None
                closed.append(_report_closed(mirror, {
                    "symbol": symbol, "rate": rate or order.get("rate"), "stop": info["stop"],
                    "position_ids": order["position_ids"],
                }))
            continue
        info["seen"] = True
        try:
            rate = fresh_rate(client, symbol)
        except Exception:  # noqa: BLE001 - eToro's own stop still protects it
            rate = None
        if rate is not None:
            marks[symbol] = {"rate": rate, "at": utc_now().isoformat()}
        if rate is None or rate > float(info["stop"]):
            remaining[symbol] = info
            if rate is not None:  # above its stop: a sale sent earlier is no longer wanted
                ids = [p["positionID"] for p in held if p.get("positionID")]
                try:
                    follow_unwanted(mirror, ids, symbol=symbol, why="bot_backup_stop")
                except Exception as exc:  # noqa: BLE001 - the other shares' stops come first
                    logger.warning("Following the sale of %s failed: %s", symbol, exc)
            continue
        record = {"symbol": symbol, "rate": rate, "stop": info["stop"], "position_ids": []}
        try:
            record["position_ids"] = ids = [int(position["positionID"]) for position in held]
            if not sell(
                mirror, symbol=symbol, instrument_id=int(instrument_id), position_ids=ids,
                why="bot_backup_stop", rate=rate,
            ):
                remaining[symbol] = info  # accepted, not sold yet: the stop stays until it is
                continue
            if asked(mirror, ids) is None:  # gone, and not by a sale of this container
                record["closed_elsewhere"] = True
        except Exception as exc:  # noqa: BLE001 - stop new risk, ask for a manual close
            if isinstance(exc, EToroRateLimitError):  # nothing was sent; retry next tick
                remaining[symbol] = info
                mirror.logs.log(
                    "etoro_live_backup_stop_rate_limited", {**record, "error": str(exc)}
                )
                continue
            if _still_open(client, int(instrument_id)):
                remaining[symbol] = info
                mirror.logs.log(
                    "etoro_live_backup_stop_close_failed", {**record, "error": str(exc)}
                )
                mirror._halt(f"backup_stop_close_failed:{symbol}:{exc}")
                continue
            record["closed_elsewhere"] = True  # e.g. the old container closed it
        closed.append(_report_closed(mirror, record))
    # Merge, don't overwrite: another container (deploy overlap) or the execution thread may
    # have recorded a stop since the snapshot. Drop only what this pass closed or aged out.
    current = _load(mirror)
    for symbol in set(stops) - set(remaining):
        current.pop(symbol, None)
    for symbol, info in remaining.items():
        if symbol in current:
            for field in ("instrument_id", "seen"):
                if info.get(field):
                    current[symbol][field] = info[field]
    _save(mirror, current)
    spy_held = spy_id is not None and any(_instrument(p) == spy_id for p in positions)
    if spy_held:
        try:
            spy_rate = fresh_rate(client, RESERVE_SYMBOL)
        except Exception:  # noqa: BLE001 - display only; the next tick tries again
            spy_rate = None
        if spy_rate is not None:
            marks[RESERVE_SYMBOL] = {"rate": spy_rate, "at": utc_now().isoformat()}
    _save_marks(mirror, marks, held_symbols=set(remaining) | ({RESERVE_SYMBOL} if spy_held else set()))
    _save_value(mirror, raw, positions, stops, spy_id, marks)
    return closed


def _report_closed(mirror: Any, record: dict[str, Any]) -> dict[str, Any]:
    mirror.logs.log("etoro_live_backup_stop_closed", record)
    symbol, rate, stop = record["symbol"], float(record["rate"] or 0.0), float(record["stop"])
    if rate > stop:  # it waited, and the price moved: eToro's own target may have been first
        text = f"{symbol} is sold; the price is about {rate:,.2f} now. Its backup stop ({stop:,.2f}) had asked for the sale."
    else:
        text = f"the bot's backup stop closed {symbol} at about {rate:,.2f} (stop {stop:,.2f})."
    mirror._notify(f"{REAL_MONEY} {text}")
    return record


def _instrument(position: Any) -> int:
    try:
        return int(position.get("instrumentID") or 0) if isinstance(position, dict) else 0
    except (TypeError, ValueError):
        return 0


def _save_value(
    mirror: Any, raw: dict[str, Any], positions: list[Any], stops: dict[str, Any],
    spy_id: int | None, marks: dict[str, Any],
) -> None:
    """Append the account's value now (cash + each position at this tick's eToro price, or at
    cost when it has none) to ``VALUE_KEY``; never raises into the guard."""

    try:
        from zoneinfo import ZoneInfo

        credit = float((raw.get("clientPortfolio") or {}).get("credit"))
        by_id = {int(info["instrument_id"]): symbol for symbol, info in stops.items() if info.get("instrument_id")}
        if spy_id is not None:
            by_id[int(spy_id)] = "SPY"
        value = credit
        for position in positions:
            if not isinstance(position, dict):
                continue
            mark = marks.get(by_id.get(_instrument(position), ""))
            units, amount = float(position.get("units") or 0.0), float(position.get("amount") or 0.0)
            leveraged, opened = float(position.get("leverage") or 1) > 1, float(position.get("openRate") or 0.0)
            if not mark or units <= 0 or (leveraged and opened <= 0):
                value += amount
            elif leveraged:  # eToro's amount is the margin: units x price would add the loan
                value += amount + units * (float(mark["rate"]) - opened)
            else:
                value += units * float(mark["rate"])
        now = utc_now()
        day = now.astimezone(ZoneInfo("America/New_York")).date().isoformat()
        try:
            history = json.loads(mirror.state.get(VALUE_KEY) or "{}")
        except (TypeError, ValueError):
            history = {}
        history = history if isinstance(history, dict) else {}
        points = history.get("points") if isinstance(history.get("points"), list) else []
        if history.get("day") != day:
            prev = points[-1][1] if points else history.get("prev_close")
            history, points = {"day": day, "prev_close": prev}, []
        points.append([now.isoformat(), round(value, 2)])
        history["points"] = points[-VALUE_MAX_POINTS:]
        mirror.state.set(VALUE_KEY, json.dumps(history))
    except Exception:  # noqa: BLE001 - display data only
        return


def _save_positions(
    mirror: Any, raw: dict[str, Any], positions: list[Any], stops: dict[str, Any],
    spy_id: int | None = None,
) -> None:
    """Snapshot eToro's own view of the live positions; never raises into the guard."""

    try:
        by_id = {
            str(info.get("instrument_id")): symbol
            for symbol, info in stops.items()
            if info.get("instrument_id")
        }
        if spy_id is not None:
            by_id[str(spy_id)] = "SPY"
        rows = []
        for position in positions:
            if not isinstance(position, dict):
                continue
            row = {k: position[k] for k in _POSITION_FIELDS if k in position}
            row["symbol"] = by_id.get(str(position.get("instrumentID")), "")
            rows.append(row)
        portfolio = raw.get("clientPortfolio") or {}
        snapshot = {
            "at": utc_now().isoformat(),
            "credit": portfolio.get("credit"),
            "positions": rows,
        }
        mirror.state.set(POSITIONS_KEY, json.dumps(snapshot))
    except Exception:  # noqa: BLE001 - display data only
        return


def _save_marks(mirror: Any, marks: dict[str, Any], *, held_symbols: set[str]) -> None:
    """Keep the latest eToro price per symbol still held; never raises into the guard."""

    try:
        current = json.loads(mirror.state.get(MARKS_KEY) or "{}")
        current = current if isinstance(current, dict) else {}
        current = {k: v for k, v in current.items() if k in held_symbols or k in marks}
        current.update(marks)
        mirror.state.set(MARKS_KEY, json.dumps(current))
    except Exception:  # noqa: BLE001 - display data only
        return


def _still_open(client: Any, instrument_id: int) -> bool:
    """After a failed close: is a position in ``instrument_id`` still open?

    Fails closed: an error or a malformed/partial portfolio read counts as "still open",
    so the stop is kept and the operator is alerted. If it still looks open, re-read once
    after ``CLOSE_RECHECK_SECONDS`` -- during a deploy overlap the other container's close
    may still be pending.
    """

    for attempt in range(2):
        if attempt:
            time.sleep(CLOSE_RECHECK_SECONDS)
        try:
            raw = client.fetch_raw_portfolio()
            portfolio = raw.get("clientPortfolio") if isinstance(raw, dict) else None
            positions = portfolio.get("positions") if isinstance(portfolio, dict) else None
            if not isinstance(positions, list):
                continue  # unknown: treat as open unless the re-read is clean
            if not any(int(p.get("instrumentID") or 0) == instrument_id for p in positions):
                return False
        except Exception:  # noqa: BLE001 - unknown: assume it is still open
            continue
    return True


def _lock(mirror: Any) -> Any:
    return getattr(mirror, "lock", None) or nullcontext()


def _load(mirror: Any) -> dict[str, Any]:
    try:
        value = json.loads(mirror.state.get(STOPS_KEY) or "{}")
    except (TypeError, ValueError):
        value = {}
    return value if isinstance(value, dict) else {}


def _save(mirror: Any, stops: dict[str, Any]) -> None:
    mirror.state.set(STOPS_KEY, json.dumps(stops))
