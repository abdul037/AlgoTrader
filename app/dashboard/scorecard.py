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

``GET /scorecard/fund-trend`` (2026-12-11) is research behind the same key: the fund
trend-following study of app/research/fund_trend.py, computed on request in this process from
Yahoo daily history. It reads and writes no database and nothing reads its answer.
``GET /scorecard/turn-of-month`` and ``GET /scorecard/earnings-drift`` are the same kind of
thing for candidates 4 and 3 (app/research/turn_of_month.py, app/research/earnings_drift.py).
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
from fastapi.responses import HTMLResponse, JSONResponse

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
FUND_PRICES_SECONDS = 6 * 3600.0
_fund_lock = threading.Lock()
_fund_prices: dict[str, Any] = {"at": 0.0, "daily": None}
_spy_prices: dict[str, Any] = {"at": 0.0, "daily": None}
EARNINGS_FETCH_SECONDS = 150.0
EARNINGS_FAILURE_STREAK = 3
EARNINGS_PAUSE_SECONDS = 1.0
EARNINGS_STUDY_SECONDS = 24 * 3600.0  # the study does not answer from a set older than this
_earnings_lock = threading.Lock()
_earnings_data: dict[str, Any] = {
    "began": 0.0, "at": 0.0, "as_of": None, "universe": [], "prices": {}, "reports": {}, "failed": {}, "pending": [],
}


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
            body = {"d": _run(db)}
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


@router.get("/scorecard/fund-trend", include_in_schema=False)
def scorecard_fund_trend(request: Request, key: str = "", held_back: str = "", refresh: str = "") -> JSONResponse:
    """Research only (roadmap stage 3, candidate 2): the fund trend-following study. Computed
    here on request, off the scheduler and the trading tick, from the ten funds' daily history
    (fetched from Yahoo and kept in memory for ``FUND_PRICES_SECONDS``; ``refresh=1`` fetches
    again). No database, no stored state, no setting. The held-back period's figures come only
    with ``held_back=1``."""

    allowed = _authorized(request, key)
    if allowed is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    if not allowed:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        from app.research.fund_trend import fetch_daily, study
        from app.utils.time import utc_now

        with _fund_lock:
            stale = time.monotonic() - _fund_prices["at"] >= FUND_PRICES_SECONDS
            if refresh == "1" or stale or _fund_prices["daily"] is None:
                _fund_prices.update(daily=fetch_daily(_fund_loader()), at=time.monotonic())
            daily = _fund_prices["daily"]
        if held_back == "1":  # the held-back period is meant to be read once: leave a trace
            logger.info("fund_trend held-back period read")
        body = {"d": study(daily, now=utc_now(), include_held_back=held_back == "1")}
        return JSONResponse(body, headers={"Cache-Control": "no-store"})
    except Exception as exc:  # noqa: BLE001 - research: a failure says so and changes nothing
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"[:300]}, status_code=502)


def _fund_loader() -> Any:
    from app.data.yfinance_loader import load_yfinance_history

    return load_yfinance_history


def _refused(request: Request, key: str) -> JSONResponse | None:
    allowed = _authorized(request, key)
    if allowed is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    if not allowed:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    return None


@router.get("/scorecard/turn-of-month", include_in_schema=False)
def scorecard_turn_of_month(request: Request, key: str = "", held_back: str = "", refresh: str = "") -> JSONResponse:
    """Research only (roadmap stage 3, candidate 4): the turn-of-the-month study on SPY
    (app/research/turn_of_month.py). As the fund study: computed on request in this thread from
    Yahoo daily history kept in memory, no database, no stored state; the held-back period's
    figures only with ``held_back=1``."""

    refused = _refused(request, key)
    if refused is not None:
        return refused
    try:
        from app.research.turn_of_month import SYMBOL, study
        from app.utils.time import utc_now

        with _fund_lock:
            stale = time.monotonic() - _spy_prices["at"] >= FUND_PRICES_SECONDS
            if refresh == "1" or stale or _spy_prices["daily"] is None:
                daily = _fund_loader()(SYMBOL, period="max", interval="1d", auto_adjust=True)
                _spy_prices.update(daily=daily, at=time.monotonic())
            daily = _spy_prices["daily"]
        if held_back == "1":
            logger.info("turn_of_month held-back period read")
        body = {"d": study(daily, now=utc_now(), include_held_back=held_back == "1")}
        return JSONResponse(body, headers={"Cache-Control": "no-store"})
    except Exception as exc:  # noqa: BLE001 - research: a failure says so and changes nothing
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"[:300]}, status_code=502)


@router.get("/scorecard/earnings-drift", include_in_schema=False)
def scorecard_earnings_drift(request: Request, key: str = "", probe: str = "", held_back: str = "") -> JSONResponse:
    """Research only (roadmap stage 3, candidate 3): the event study of the drift after an
    earnings surprise (app/research/earnings_drift.py), on the bot's own universe.

    ``probe=1`` is the call to make first, and the only one that fetches: it gathers what is
    still missing from Yahoo within a time budget, keeps it in memory, and answers with what
    the source gives in counts and dates only. Without ``probe`` the study is computed from
    what the probe gathered, and only once every stock has been tried, so the test-period call
    and the ``held_back=1`` call see the same set. No database, no stored state."""

    refused = _refused(request, key)
    if refused is not None:
        return refused
    try:
        from app.research import earnings_drift

        data = _earnings_data
        with _earnings_lock:
            if probe == "1":
                _earnings_fetch(request.app.state.settings)
            elif not data["prices"] or data["pending"]:
                waiting = len(data["pending"]) if data["prices"] else "all"
                return JSONResponse(
                    {"error": f"call the probe first: stocks not tried yet: {waiting}"}, status_code=409
                )
            elif time.monotonic() - data["at"] >= EARNINGS_STUDY_SECONDS:
                return JSONResponse({"error": "what the probe gathered is a day old: probe again"}, status_code=409)
            prices, reports, failed = dict(data["prices"]), dict(data["reports"]), dict(data["failed"])
            as_of, extra = data["as_of"], {"universe": list(data["universe"]), "pending": list(data["pending"])}
        if probe == "1":
            body = earnings_drift.coverage(prices, reports, failed, as_of)
        else:
            if held_back == "1":
                logger.info("earnings_drift held-back period read")
            body = earnings_drift.study(prices, reports, failed, now=as_of, include_held_back=held_back == "1")
        return JSONResponse({"d": {**body, **extra}}, headers={"Cache-Control": "no-store"})
    except Exception as exc:  # noqa: BLE001 - research: a failure says so and changes nothing
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"[:300]}, status_code=502)


def _earnings_loader() -> Any:
    from app.data.yfinance_loader import load_yfinance_earnings

    return load_yfinance_earnings


def _throttled(exc: Exception) -> bool:
    text = str(exc).lower()
    return isinstance(exc, TimeoutError) or "too many requests" in text or "rate limit" in text or "429" in text


def _earnings_fetch(settings: Any) -> None:
    """Gather what is not in memory yet: SPY's prices and each universe stock's prices and
    earnings history (one share class a company, no funds). Called with ``_earnings_lock`` held.

    Bounded: a call stops at ``EARNINGS_FETCH_SECONDS``, or after ``EARNINGS_FAILURE_STREAK``
    timeouts or rate-limit answers in a row (Yahoo throttles cloud addresses), with a pause
    between stocks; the next probe goes on from there and tries the failed ones again. A stock
    Yahoo simply has nothing for is recorded and does not stop the fetch. What is gathered is
    one set as of the moment the gathering began (``as_of``): it is dropped and begun again
    when a probe finds it older than ``FUND_PRICES_SECONDS``."""

    from app.research.earnings_drift import BENCHMARK, one_class_a_company
    from app.universe import resolve_universe
    from app.utils.time import utc_now
    from app.workflow.earnings_calendar import reports_earnings

    data = _earnings_data
    if not data["prices"] or time.monotonic() - data["began"] >= FUND_PRICES_SECONDS:
        stocks = one_class_a_company([s.upper() for s in resolve_universe(settings) if reports_earnings(s)])
        data.update(began=time.monotonic(), as_of=utc_now(), universe=stocks, prices={}, reports={}, failed={})
    prices, earnings = _fund_loader(), _earnings_loader()
    started, streak, pending = time.monotonic(), 0, []
    for symbol in [BENCHMARK, *data["universe"]]:
        if symbol in data["prices"] and (symbol == BENCHMARK or symbol in data["reports"]):
            continue
        if streak >= EARNINGS_FAILURE_STREAK or time.monotonic() - started >= EARNINGS_FETCH_SECONDS:
            pending.append(symbol)
            continue
        try:
            if symbol not in data["prices"]:
                frame = prices(symbol.replace(".", "-"), period="max", interval="1d", auto_adjust=True)
                data["prices"][symbol] = frame[["timestamp", "close"]].copy()
            if symbol != BENCHMARK and symbol not in data["reports"]:
                data["reports"][symbol] = earnings(symbol, limit=100)
            data["failed"].pop(symbol, None)
            streak = 0
        except Exception as exc:  # noqa: BLE001 - one stock's failure is recorded, not fatal
            data["failed"][symbol] = f"{type(exc).__name__}: {exc}"[:160]
            streak = streak + 1 if _throttled(exc) else 0
        time.sleep(EARNINGS_PAUSE_SECONDS)
    data.update(pending=pending, at=time.monotonic())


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
