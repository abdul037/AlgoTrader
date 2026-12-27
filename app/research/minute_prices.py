"""One past month of SPY's or QQQ's one-minute prices, from Alpaca -- RESEARCH ONLY.

For roadmap stage 3, candidate 14 (the index within the day, both ways): the free index prices had
too many gaps for a test, and the bot's own Alpaca account can read every exchange's trades from
2016 on, with volume. ``GET /scorecard/minute-prices`` hands out one month at a time; the study itself
runs outside the bot.

Only finished months, only SPY and QQQ, only the regular session (09:30 to 16:00 New York), prices as
traded (no adjustment), and never while the market is open or about to be: the bot's own price requests
share the account's limit. It reads no database, places no order and nothing in the bot reads its answer.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from app.utils import market_calendar

SYMBOLS = ("SPY", "QQQ")
FIRST_MONTH = "2016-01"
QUIET_BEFORE_OPEN = timedelta(hours=1)
COLUMNS = ("minute", "open", "high", "low", "close", "volume", "vwap")
_NEW_YORK = ZoneInfo("America/New_York")
_OPEN, _CLOSE = time(9, 30), time(16, 0)


def month_bounds(month: str, now: datetime) -> tuple[datetime, datetime]:
    """The month's first moment and the next one's, New York time. A ValueError says what is wrong."""

    try:
        first = datetime.strptime(month, "%Y-%m").date()
    except ValueError:
        raise ValueError("month must look like 2016-01") from None
    if month != first.strftime("%Y-%m") or month < FIRST_MONTH:
        raise ValueError(f"month must look like 2016-01 and not be before {FIRST_MONTH}")
    after = (first + timedelta(days=32)).replace(day=1)
    if after > now.astimezone(_NEW_YORK).date():
        raise ValueError("only finished months")
    return tuple(datetime.combine(day, time(0), _NEW_YORK) for day in (first, after))  # type: ignore[return-value]


def market_busy(now: datetime) -> bool:
    """Whether the market is open, or opens within ``QUIET_BEFORE_OPEN``."""

    return market_calendar.is_session_open(now) or market_calendar.is_session_open(now + QUIET_BEFORE_OPEN)


def session_minutes(bars: pd.DataFrame) -> pd.DataFrame:
    """The regular session's minutes, in New York time, oldest first."""

    if bars.empty:
        return pd.DataFrame(columns=list(COLUMNS))
    frame = bars.copy()
    stamps = pd.to_datetime(frame["timestamp"], utc=True).dt.tz_convert(_NEW_YORK)
    frame["minute"] = stamps.dt.strftime("%Y-%m-%d %H:%M")
    if "vwap" not in frame.columns:
        frame["vwap"] = float("nan")
    inside = (stamps.dt.time >= _OPEN) & (stamps.dt.time < _CLOSE)
    return frame.loc[inside, list(COLUMNS)].sort_values("minute").reset_index(drop=True)


def fetch_month(client: Any, symbol: str, month: str, now: datetime) -> pd.DataFrame:
    """One finished month of ``symbol`` from every exchange (Alpaca's SIP feed), as traded."""

    from alpaca.data.enums import Adjustment, DataFeed
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame

    from app.broker.alpaca_client import _bars_to_frame

    if symbol not in SYMBOLS:
        raise ValueError(f"symbol must be one of {', '.join(SYMBOLS)}")
    start, end = month_bounds(month, now)
    request = StockBarsRequest(
        symbol_or_symbols=symbol,
        timeframe=TimeFrame.Minute,
        start=start,
        end=end - timedelta(seconds=1),
        feed=DataFeed.SIP,
        adjustment=Adjustment.RAW,
    )
    return session_minutes(_bars_to_frame(client.data_client.get_stock_bars(request), symbol))

