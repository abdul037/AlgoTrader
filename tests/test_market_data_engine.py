from __future__ import annotations

import re
from pathlib import Path

import pandas as pd
import pytest

from app.data.engine import MarketDataEngine
from app.live_signal_schema import MarketQuote
from tests.conftest import make_settings


class FakeAlpaca:
    """Daily bars and, with ``quotes``, a live quote; the first ``fails`` bar requests fail."""

    def __init__(self, *, fails: int = 0, quotes: bool = False) -> None:
        self.calls = 0
        self.fails = fails
        self.quotes = quotes

    def get_quote(self, symbol: str) -> MarketQuote:
        if not self.quotes:
            raise RuntimeError("no quote")
        return MarketQuote(symbol=symbol, bid=100.4, ask=100.6, last_execution=100.5, source="alpaca")

    def get_bars(self, symbol: str, *, timeframe: str, start, end, **kwargs):
        self.calls += 1
        if self.calls <= self.fails:
            raise RuntimeError("temporary provider outage")
        timestamps = pd.date_range("2026-01-01", periods=30, freq="1D", tz="UTC")
        return pd.DataFrame(
            {
                "timestamp": timestamps,
                "open": [100.0] * 30,
                "high": [101.0] * 30,
                "low": [99.0] * 30,
                "close": [100.5] * 30,
                "volume": [1_000_000] * 30,
            }
        )


class FakeEtoroClient:
    def __init__(self, *, fail_history: bool = False) -> None:
        self.fail_history = fail_history
        self.candle_calls: list[tuple[str, str, int]] = []
        self.rate_calls: list[list[str]] = []

    def get_candles(self, symbol: str, *, candles_count: int = 250, direction: str = "desc", interval: str = "OneDay"):
        self.candle_calls.append((symbol, interval, candles_count))
        if self.fail_history:
            raise RuntimeError("eToro candles unavailable")
        timestamps = pd.date_range("2026-01-01 14:30", periods=60, freq="5min", tz="UTC")
        return pd.DataFrame(
            {
                "timestamp": timestamps,
                "open": [100.0] * 60,
                "high": [101.0] * 60,
                "low": [99.0] * 60,
                "close": [100.5] * 60,
                "volume": [1_000_000] * 60,
            }
        )

    def get_rates(self, symbols: list[str]):
        self.rate_calls.append(list(symbols))
        return {
            symbol.upper(): MarketQuote(
                symbol=symbol.upper(),
                bid=100.4,
                ask=100.6,
                last_execution=100.5,
                source="etoro",
            )
            for symbol in symbols
        }


def _engine(tmp_path, *, alpaca=None, etoro=None, primary="alpaca", fallback="none", **settings) -> MarketDataEngine:
    return MarketDataEngine(
        make_settings(
            tmp_path,
            primary_market_data_provider=primary,
            fallback_market_data_provider=fallback,
            market_data_retry_backoff_seconds=0,
            market_data_cache_dir=str(tmp_path / "cache"),
            **settings,
        ),
        alpaca_provider=alpaca,
        etoro_client=etoro,
    )


def test_market_data_engine_write_cache_false_reads_the_cache_but_never_stores(tmp_path) -> None:
    """Shadow readers (review 10-19): a fresh cached frame is still served, a fetched one is
    never stored (it would be a live scan's input); every other caller stores as before."""

    alpaca = FakeAlpaca()
    engine = _engine(tmp_path, alpaca=alpaca)
    cached = tmp_path / "cache" / "alpaca" / "1d" / "NVDA.csv"

    engine.get_history("NVDA", timeframe="1d", bars=20, write_cache=False)
    assert alpaca.calls == 1 and not cached.exists()
    engine.get_history("NVDA", timeframe="1d", bars=20)  # the default: fetched and stored
    assert alpaca.calls == 2 and cached.exists()
    frame = engine.get_history("NVDA", timeframe="1d", bars=20, write_cache=False)
    assert alpaca.calls == 2 and frame.attrs["from_cache"] is True


def test_market_data_engine_quote_from_history_honours_write_cache(tmp_path) -> None:
    alpaca = FakeAlpaca()
    engine = _engine(tmp_path, alpaca=alpaca)
    cached = tmp_path / "cache" / "alpaca" / "1d" / "NVDA.csv"

    quote = engine.get_quote("NVDA", timeframe="1d", force_refresh=True, write_cache=False)
    assert quote.quote_derived_from_history and alpaca.calls == 1 and not cached.exists()
    engine.get_quote("NVDA", timeframe="1d", force_refresh=True)
    assert alpaca.calls == 2 and cached.exists()


def test_market_data_engine_retries_transient_provider_failure(tmp_path) -> None:
    alpaca = FakeAlpaca(fails=1)
    engine = _engine(tmp_path, alpaca=alpaca, market_data_retry_attempts=2)

    frame = engine.get_history("NVDA", timeframe="1d", bars=20, force_refresh=True)

    assert alpaca.calls == 2
    assert len(frame) == 20
    assert frame.attrs["provider"] == "alpaca"


@pytest.mark.parametrize("fallback", ["yfinance", "Yahoo", "none", ""])
def test_yahoo_is_never_a_source_whatever_the_settings_say(tmp_path, fallback) -> None:
    """Taken out 2027-01-01. Railway still names it as the fallback: that is ignored."""

    down = FakeAlpaca(fails=99)
    engine = _engine(tmp_path, alpaca=down, fallback=fallback, market_data_retry_attempts=1)
    assert engine._provider_order("1d", "alpaca") == ["alpaca"]
    for timeframe in ("1d", "5m", "1w"):
        with pytest.raises(RuntimeError, match="Errors: alpaca: temporary provider outage$"):
            engine.get_history("NVDA", timeframe=timeframe, bars=20, force_refresh=True)
    with pytest.raises(RuntimeError, match="Failed to load history"):  # no price: no invented quote
        engine.get_quote("NVDA", timeframe="1d", provider="alpaca", force_refresh=True)
    for name in ("yfinance", "yahoo"):  # asked for by name, e.g. in a manual backtest request
        with pytest.raises(RuntimeError, match="Not a price source"):
            engine.get_history("NVDA", timeframe="1d", bars=20, provider=name)
    for primary in ("yfinance", "none", "", "auto"):  # a main source that is none: the broker's own
        auto = _engine(tmp_path, primary=primary, fallback=fallback)  # no keys, no client
        assert auto._resolve_provider("1d", None) == auto._resolve_quote_provider(None) == "alpaca"
    with pytest.raises(RuntimeError, match="credentials are not configured"):
        auto.get_history("NVDA", timeframe="1d", bars=20)


def test_nothing_in_the_bot_imports_or_asks_yahoo() -> None:
    root = Path(__file__).resolve().parents[1]
    for path in (root / "app").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"^\s*(import|from)\s+yfinance", text, flags=re.M), path
        assert "finance.yahoo" not in text, path
    for name in ("requirements.txt", "pyproject.toml"):
        assert "yfinance" not in (root / name).read_text(encoding="utf-8"), name


def test_a_weekly_history_comes_from_alpaca(tmp_path) -> None:
    """Until 2027-01-01 Alpaca had none here and every weekly bar was Yahoo's; the daily
    strategies' score reads the weekly trend (app/intelligence/market_regime.py)."""

    alpaca = FakeAlpaca()
    frame = _engine(tmp_path, alpaca=alpaca).get_history("NVDA", timeframe="1w", bars=20)
    assert alpaca.calls == 1 and frame.attrs["provider"] == "alpaca" and frame.attrs["used_fallback"] is False


def test_market_data_engine_auto_prefers_etoro_intraday_history(tmp_path) -> None:
    etoro, alpaca = FakeEtoroClient(), FakeAlpaca()
    engine = _engine(tmp_path, alpaca=alpaca, etoro=etoro, primary="auto", fallback="alpaca", market_data_retry_attempts=1)

    frame = engine.get_history("NVDA", timeframe="5m", bars=20, force_refresh=True)

    assert etoro.candle_calls == [("NVDA", "FiveMinutes", 50)]
    assert alpaca.calls == 0
    assert frame.attrs["provider"] == "etoro"
    assert frame.attrs["used_fallback"] is False


def test_market_data_engine_supports_weekly_etoro_history(tmp_path) -> None:
    etoro = FakeEtoroClient()
    engine = _engine(tmp_path, etoro=etoro, primary="auto", market_data_retry_attempts=1)

    frame = engine.get_history("NVDA", timeframe="weekly", bars=20, force_refresh=True)

    assert etoro.candle_calls == [("NVDA", "OneWeek", 50)]
    assert frame.attrs["provider"] == "etoro"


def test_market_data_engine_falls_back_to_alpaca_when_etoro_history_fails(tmp_path) -> None:
    etoro, alpaca = FakeEtoroClient(fail_history=True), FakeAlpaca()
    engine = _engine(tmp_path, alpaca=alpaca, etoro=etoro, primary="auto", fallback="alpaca", market_data_retry_attempts=1)

    frame = engine.get_history("NVDA", timeframe="5m", bars=20, force_refresh=True)

    assert etoro.candle_calls == [("NVDA", "FiveMinutes", 50)]
    assert alpaca.calls == 1
    assert frame.attrs["provider"] == "alpaca"
    assert frame.attrs["used_fallback"] is True


def test_market_data_engine_auto_uses_etoro_live_quote_for_intraday(tmp_path) -> None:
    etoro = FakeEtoroClient()
    engine = _engine(tmp_path, etoro=etoro, primary="auto")

    quote = engine.get_quote("NVDA", timeframe="1m", force_refresh=True)

    assert etoro.rate_calls == [["NVDA"]]
    assert quote.source == "etoro"
    assert quote.quote_derived_from_history is False


def test_market_data_engine_rejects_unsupported_timeframe(tmp_path) -> None:
    engine = _engine(tmp_path, etoro=FakeEtoroClient())

    with pytest.raises(ValueError, match="Unsupported timeframe"):
        engine.get_history("NVDA", timeframe="2m", bars=20, force_refresh=True)


def test_market_data_engine_auto_prefers_alpaca_when_credentials_present(tmp_path) -> None:
    keys = {"alpaca_api_key": "PKtestkey", "alpaca_secret_key": "secrettestkey"}
    engine = _engine(tmp_path, alpaca=FakeAlpaca(quotes=True), primary="auto", fallback="yfinance", **keys)

    assert engine._resolve_provider("1d", None) == "alpaca"
    quote = engine.get_quote("NVDA")  # a direct quote, not one derived from history
    assert quote.source == "alpaca" and quote.quote_derived_from_history is False


def test_only_the_backtest_fetch_counts_sessions_and_live_windows_are_unchanged() -> None:
    def calendar_days(timeframe: str, bars: int, **kwargs) -> int:
        start, end = MarketDataEngine._history_window(timeframe, bars, **kwargs)
        return (end - start).days

    # The batch backtest's 120-day minute walk-forward asks for ~85.7 sessions of bars; counted
    # as calendar days they fetched 90 (~64 sessions, ~10 folds instead of ~13). 126 days = 18
    # weeks = 90 weekdays, enough for the 86 sessions plus holidays (2026-10-20).
    for timeframe, bars in (("1m", 33429), ("5m", 6686), ("10m", 3343), ("15m", 2229)):
        assert calendar_days(timeframe, bars, sessions=True) == 126, timeframe
        assert calendar_days(timeframe, bars) == 90, timeframe  # as at 1046d29
    # Live scan windows are exactly the 1046d29 ones, so live frames and indicators are too.
    live = (("1m", 360), ("5m", 320), ("10m", 320), ("15m", 300), ("1h", 300), ("1d", 500), ("1w", 520))
    assert [calendar_days(tf, bars) for tf, bars in live] == [5, 9, 13, 16, 80, 1500, 3640]


class RecordingAlpacaProvider:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def get_bars(self, symbol: str, *, timeframe: str, start, end, **kwargs):
        self.calls.append({"days": (end - start).days, **kwargs})
        stamps = pd.date_range(end - pd.Timedelta(days=1), periods=30, freq="5min")
        return pd.DataFrame(
            {"timestamp": stamps, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}
        )


def test_backtest_fetch_refetches_and_stores_nothing_while_live_fetches_are_unchanged(tmp_path) -> None:
    alpaca = RecordingAlpacaProvider()
    engine = MarketDataEngine(
        make_settings(
            tmp_path,
            primary_market_data_provider="alpaca",
            fallback_market_data_provider="none",
            market_data_cache_dir=str(tmp_path / "cache"),
        ),
        alpaca_provider=alpaca,
    )
    cache = tmp_path / "cache"

    engine.get_history("AAPL", timeframe="5m", bars=6686, backtest=True)
    # Stored nowhere: no CSV a live scan would read, no parquet file per pass.
    assert alpaca.calls == [{"days": 126, "cache": False}]
    assert not list(cache.rglob("*.csv"))

    engine.get_history("AAPL", timeframe="5m", bars=320)  # a live scan, exactly as before
    assert alpaca.calls[-1] == {"days": 9}
    assert [path.name for path in cache.rglob("*.csv")] == ["AAPL.csv"]
    engine.get_history("AAPL", timeframe="5m", bars=6686, backtest=True)  # never reads the cache
    assert len(alpaca.calls) == 3
