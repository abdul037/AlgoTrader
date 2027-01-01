"""The AlgoBot Live Scorecard, served by the bot itself (operator 2026-11-07: "I need the
AlgoBot Live Scorecard to be deployed somewhere for Live").

The scorecard page (``scorecard_page.html``, the same file published as the claude.ai artifact)
reads its data through the operator's claude.ai Supabase connector, so it only worked inside
claude.ai. Served here, it polls ``GET /scorecard/data`` instead, which runs the page's own SQL
(extracted from the page, so there is one copy of it) on the bot's Postgres database in a
read-only transaction and returns ``{"d": ...}``; results are cached for ``CACHE_SECONDS``.

Real-money figures, so both routes need ``?key=`` equal to the ``SCORECARD_TOKEN`` setting
(constant-time compare). Without a token configured both routes answer 404: off by default.
Read-only: no route here changes anything.

The routes of candidates 2, 3 and 4 (fund trend, earnings drift, turn of the month) closed on
2027-01-01: they read Yahoo, and their studies are finished (app/research/ keeps the calculations).
``GET /scorecard/minute-prices`` (2026-12-27) hands out one past month of SPY's or QQQ's minute prices for
candidate 14, whose study runs outside the bot (app/research/minute_prices.py).
"""

from __future__ import annotations

import hmac
import json
import logging
import re
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response

router = APIRouter(tags=["scorecard"])
logger = logging.getLogger(__name__)

PAGE_PATH = Path(__file__).with_name("scorecard_page.html")
CACHE_SECONDS = 10.0
STATEMENT_TIMEOUT_MS = 20_000
_HEAD = (
    '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
    '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
    '<meta name="robots" content="noindex, nofollow">\n'
)
_SQL_EXPR = re.compile(r'const SQL = ((?:"(?:[^"\\]|\\.)*"\s*\+?\s*)+);')
_JS_STRING = re.compile(r'"((?:[^"\\]|\\.)*)"')
_cache_lock = threading.Lock()
_cache: dict[str, Any] = {"at": 0.0, "body": None}
_minutes_lock = threading.Lock()


@lru_cache(maxsize=1)
def page_html() -> str:
    """The scorecard page with a standard document head (the artifact host adds its own)."""

    return _HEAD + PAGE_PATH.read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def scorecard_sql() -> str:
    """The page's own query: its ``const SQL = "..." + "...";`` literals joined and unescaped."""

    match = _SQL_EXPR.search(PAGE_PATH.read_text(encoding="utf-8"))
    if match is None:
        raise RuntimeError("scorecard page has no SQL")
    return "".join(json.loads(f'"{part}"') for part in _JS_STRING.findall(match.group(1)))


def _token(request: Request) -> str:
    settings = getattr(request.app.state, "settings", None)
    return str(getattr(settings, "scorecard_token", "") or "")


def _authorized(request: Request, key: str) -> bool | None:
    """None: the scorecard is off (no token configured); else whether ``key`` matches."""

    token = _token(request)
    if not token:
        return None
    return hmac.compare_digest(key.encode("utf-8"), token.encode("utf-8"))


@router.get("/scorecard", response_class=HTMLResponse, include_in_schema=False)
def scorecard_page(request: Request, key: str = "") -> HTMLResponse:
    if not _authorized(request, key):
        return HTMLResponse("Not found", status_code=404)
    return HTMLResponse(page_html(), headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@router.get("/scorecard/data", include_in_schema=False)
def scorecard_data(request: Request, key: str = "") -> JSONResponse:
    allowed = _authorized(request, key)
    if allowed is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    if not allowed:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    db = request.app.state.db
    if getattr(db, "is_sqlite", True) or getattr(db, "_engine", None) is None:
        return JSONResponse({"error": "the scorecard needs the Postgres database"}, status_code=503)
    with _cache_lock:
        if _cache["body"] is not None and time.monotonic() - _cache["at"] < CACHE_SECONDS:
            return JSONResponse(_cache["body"], headers={"Cache-Control": "no-store"})
        try:
            body = {"d": _with_trial(_run(db), request)}
        except Exception as exc:  # noqa: BLE001 - the page shows "couldn't refresh" and retries
            return JSONResponse({"error": str(exc)[:200]}, status_code=502)
        _cache.update(at=time.monotonic(), body=body)
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


@router.get("/scorecard/review", include_in_schema=False)
def scorecard_review(request: Request, key: str = "") -> JSONResponse:
    """The strategy review (app/performance/strategy_review.py): each key's pooled expectancy
    with its error range and its day-by-day readings. Read-only, behind the scorecard's key;
    it reads one runtime_state value, so it also answers without Postgres."""

    allowed = _authorized(request, key)
    if allowed is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    if not allowed:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        from app.performance.strategy_review import read_review
        from app.storage.repositories import RuntimeStateRepository

        body = {"d": read_review(RuntimeStateRepository(request.app.state.db))}
    except Exception as exc:  # noqa: BLE001 - a read that fails says so and changes nothing
        return JSONResponse({"error": str(exc)[:200]}, status_code=502)
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


def _refused(request: Request, key: str) -> JSONResponse | None:
    allowed = _authorized(request, key)
    if allowed is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    if not allowed:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    return None


@router.get("/scorecard/minute-prices", include_in_schema=False)
def scorecard_minute_prices(request: Request, key: str = "", symbol: str = "", month: str = "") -> Response:
    """Research only (roadmap stage 3, candidate 14): one finished month of SPY's or QQQ's one-minute
    prices as CSV, from the bot's Alpaca account. One request at a time and never around market hours
    (409), so it cannot get in the way of the bot's own price requests. Nothing is stored."""

    refused = _refused(request, key)
    if refused is not None:
        return refused
    from app.research.minute_prices import fetch_month, market_busy
    from app.utils.time import utc_now

    client = getattr(request.app.state, "alpaca_client", None)
    if client is None:
        return JSONResponse({"error": "no Alpaca account"}, status_code=503)
    now = utc_now()
    if market_busy(now):
        return JSONResponse({"error": "not while the market is open or about to open"}, status_code=409)
    if not _minutes_lock.acquire(blocking=False):
        return JSONResponse({"error": "one month at a time"}, status_code=409)
    try:
        frame = fetch_month(client, symbol, month, now)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)[:200]}, status_code=422)
    except Exception as exc:  # noqa: BLE001 - research: a failure says so and changes nothing
        return JSONResponse({"error": type(exc).__name__}, status_code=502)
    finally:
        _minutes_lock.release()
    return PlainTextResponse(frame.to_csv(index=False), media_type="text/csv", headers={"Cache-Control": "no-store"})


def _with_trial(data: Any, request: Request) -> Any:
    """The page's data plus the real-money trial's status; without it when it cannot be read."""

    from app.broker.etoro_live_trial import summary
    from app.storage.repositories import RuntimeStateRepository

    if not isinstance(data, dict):
        return data
    try:
        state = RuntimeStateRepository(request.app.state.db)
        return {**data, "trial": summary(request.app.state.settings, state)}
    except Exception:  # noqa: BLE001 - display only: the rest of the page still shows
        logger.warning("the trial's status could not be read", exc_info=True)
        return data


def _run(db: Any) -> Any:
    """The page's query in a read-only transaction with a statement timeout, on the driver's own
    cursor with no parameters, so its LIKE '%' patterns are sent as written (through
    SQLAlchemy's exec_driver_sql psycopg 3 read them as placeholders: seen 2026-11-07)."""

    with db._engine.connect() as connection:
        raw = connection.connection  # the pooled DBAPI connection
        cursor = raw.cursor()
        try:
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute(f"SET LOCAL statement_timeout = {int(STATEMENT_TIMEOUT_MS)}")
            cursor.execute(scorecard_sql())
            row = cursor.fetchone()
        finally:
            cursor.close()
            raw.rollback()
    value = row[0] if row is not None else None
    return json.loads(value) if isinstance(value, str) else value
