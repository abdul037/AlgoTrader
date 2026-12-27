"""One past month of SPY's or QQQ's minute prices for candidate 14 (app/research/minute_prices.py)."""

from __future__ import annotations

import io
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

import app.dashboard.scorecard as scorecard
import app.utils.time as clock
from app.research.minute_prices import fetch_month, market_busy, month_bounds, session_minutes
from tests.test_scorecard_route import _client

SUNDAY = datetime(2026, 12, 27, 9, 30, tzinfo=UTC)
URL = "/scorecard/minute-prices"
GOOD = {"key": "k", "symbol": "SPY", "month": "2026-11"}


def _bars(*stamps: str) -> pd.DataFrame:
    rows = [{"timestamp": pd.Timestamp(stamp, tz="UTC"), "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5,
             "volume": 10, "vwap": 1.2} for stamp in stamps]
    return pd.DataFrame(rows)


class _Data:
    """Alpaca's price client: keeps what it was asked and touches nothing else."""

    def __init__(self, frame: pd.DataFrame | None = None, error: Exception | None = None) -> None:
        self.asked: list = []
        self.frame, self.error = frame, error

    def get_stock_bars(self, request):
        self.asked.append(request)
        if self.error is not None:
            raise self.error
        frame = self.frame.assign(symbol=request.symbol_or_symbols).set_index(["symbol", "timestamp"])
        return SimpleNamespace(df=frame)


def _served(tmp_path: Path, monkeypatch, data: _Data, now: datetime = SUNDAY):
    client = _client(tmp_path, scorecard_token="k")
    client.app.state.alpaca_client = SimpleNamespace(data_client=data)  # no trading side at all
    monkeypatch.setattr(clock, "utc_now", lambda: now)
    return client


def test_only_the_regular_session_in_new_york_time_summer_and_winter() -> None:
    frame = session_minutes(_bars("2026-07-01 20:00", "2026-07-01 19:59", "2026-07-01 13:30", "2026-07-01 13:29",
                                  "2026-12-01 14:29", "2026-12-01 14:30", "2026-12-01 20:59", "2026-12-01 21:00"))
    assert list(frame["minute"]) == ["2026-07-01 09:30", "2026-07-01 15:59", "2026-12-01 09:30", "2026-12-01 15:59"]
    assert list(frame.columns) == ["minute", "open", "high", "low", "close", "volume", "vwap"]
    assert session_minutes(_bars()).empty


def test_every_exchange_as_traded_and_the_whole_month() -> None:
    data = _Data(_bars("2026-11-02 14:30"))
    assert len(fetch_month(SimpleNamespace(data_client=data), "QQQ", "2026-11", SUNDAY)) == 1
    (asked,) = data.asked
    assert (asked.symbol_or_symbols, asked.feed.value, asked.adjustment.value) == ("QQQ", "sip", "raw")
    assert asked.timeframe.value == "1Min"
    first, after = month_bounds("2026-11", SUNDAY)
    assert (first.isoformat(), after.isoformat()) == ("2026-11-01T00:00:00-04:00", "2026-12-01T00:00:00-05:00")
    assert pd.Timestamp(asked.start) == pd.Timestamp("2026-11-01 04:00")
    assert pd.Timestamp(asked.end) == pd.Timestamp("2026-12-01 04:59:59")


@pytest.mark.parametrize("month", ["2015-12", "2026-12", "2027-01", "2026-1", "november", "", "2026-11-01"])
def test_only_finished_months_from_2016(month: str) -> None:
    with pytest.raises(ValueError):
        month_bounds(month, SUNDAY)


def test_the_month_ends_in_new_york_not_in_utc() -> None:
    with pytest.raises(ValueError):
        month_bounds("2026-12", datetime(2027, 1, 1, 4, 59, tzinfo=UTC))
    assert month_bounds("2026-12", datetime(2027, 1, 1, 5, 0, tzinfo=UTC))


@pytest.mark.parametrize(("moment", "busy"), [
    (datetime(2026, 12, 28, 13, 29, tzinfo=UTC), False), (datetime(2026, 12, 28, 13, 30, tzinfo=UTC), True),
    (datetime(2026, 12, 28, 20, 59, tzinfo=UTC), True), (datetime(2026, 12, 28, 21, 0, tzinfo=UTC), False),
    (SUNDAY, False), (datetime(2026, 12, 25, 15, 0, tzinfo=UTC), False),
])
def test_quiet_an_hour_before_the_open_to_the_close(moment: datetime, busy: bool) -> None:
    assert market_busy(moment) is busy


def test_the_page_gives_the_month_and_needs_the_key(tmp_path: Path, monkeypatch) -> None:
    data = _Data(_bars("2026-11-02 14:30", "2026-11-02 14:31", "2026-11-02 21:00"))
    client = _served(tmp_path, monkeypatch, data)
    assert client.get(URL, params={**GOOD, "key": "wrong"}).status_code == 403
    assert data.asked == []
    answer = client.get(URL, params=GOOD)
    assert answer.status_code == 200 and answer.headers["cache-control"] == "no-store"
    frame = pd.read_csv(io.StringIO(answer.text))
    assert list(frame["minute"]) == ["2026-11-02 09:30", "2026-11-02 09:31"] and len(data.asked) == 1


def test_off_without_a_key_or_an_account(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "off").mkdir()
    assert _client(tmp_path / "off").get(URL, params=GOOD).status_code == 404
    client = _served(tmp_path, monkeypatch, _Data())
    client.app.state.alpaca_client = None
    assert client.get(URL, params=GOOD).status_code == 503


def test_it_refuses_what_it_should_without_asking_alpaca(tmp_path: Path, monkeypatch) -> None:
    data = _Data(_bars("2026-11-02 14:30"))
    client = _served(tmp_path, monkeypatch, data)
    assert client.get(URL, params={**GOOD, "symbol": "NVDA"}).status_code == 422
    assert client.get(URL, params={**GOOD, "month": "2026-12"}).status_code == 422
    assert scorecard._minutes_lock.acquire(blocking=False)
    try:
        assert client.get(URL, params=GOOD).status_code == 409
    finally:
        scorecard._minutes_lock.release()
    monkeypatch.setattr(clock, "utc_now", lambda: datetime(2026, 12, 28, 15, 0, tzinfo=UTC))
    assert client.get(URL, params=GOOD).status_code == 409
    assert data.asked == []


def test_a_failure_names_only_its_kind_and_frees_the_lock(tmp_path: Path, monkeypatch) -> None:
    client = _served(tmp_path, monkeypatch, _Data(error=RuntimeError("key PK123 refused")))
    answer = client.get(URL, params=GOOD)
    assert answer.status_code == 502 and answer.json() == {"error": "RuntimeError"}
    assert not scorecard._minutes_lock.locked()
