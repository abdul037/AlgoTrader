"""Yahoo's daily chart answer as the studies read it (roadmap stage 3) -- RESEARCH ONLY.

The same conversion as candidate 7's runner (``scripts/research_sector_rotation.py``), here so
later studies share it: the close is Yahoo's close with dividends (``adjclose``) and the open,
high and low are scaled to it; empty rows are dropped and counted; bars must be daily; and the
first bar's adjclose over close must be below ``DIVIDENDS_IN_BELOW``, which shows the dividends
are in it; and that ratio may change only on an ex-dividend date in the answer's own dividend
events (``RATIO_STEP``): a one-day glitch in adjclose moves the whole bar and no range check
sees it (candidate 9's review of 12-15).
"""

from __future__ import annotations

import json

import pandas as pd

CHART_URL = (
    "https://query2.finance.yahoo.com/v8/finance/chart/{symbol}?period1=0&period2={end}"
    "&interval=1d&events=div%2Csplits&includeAdjustedClose=true"
)
DIVIDENDS_IN_BELOW = 0.95
RATIO_STEP = 1e-5


def frame_from_chart(body: bytes, *, pays_dividends: bool = True) -> tuple[pd.DataFrame, int, float]:
    """The bars, how many empty rows were dropped, and the first bar's adjclose over close.
    ``pays_dividends`` false (GLD): the check is reversed, no dividend event and no difference."""

    result = json.loads(body)["chart"]["result"][0]
    if result["meta"].get("dataGranularity") != "1d":
        raise ValueError(f"not daily bars: {result['meta'].get('dataGranularity')}")
    quote = result["indicators"]["quote"][0]
    frame = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(result["timestamp"], unit="s", utc=True),
            "open": quote["open"], "high": quote["high"], "low": quote["low"], "close": quote["close"],
            "volume": quote["volume"], "adjclose": result["indicators"]["adjclose"][0]["adjclose"],
        }
    )
    empty = int(frame[["open", "close", "adjclose"]].isna().any(axis=1).sum())
    frame = frame.dropna(subset=["open", "close", "adjclose"])
    scale = frame["adjclose"] / frame["close"]
    ex_dates = {
        pd.Timestamp(int(event["date"]), unit="s", tz="UTC").tz_convert("America/New_York").date()
        for event in (result.get("events") or {}).get("dividends", {}).values()
    }
    steps = (scale / scale.shift(1) - 1.0).abs() > RATIO_STEP
    days = frame["timestamp"].dt.tz_convert("America/New_York").dt.date
    stray = [str(day) for day, step in zip(days, steps, strict=True) if step and day not in ex_dates]
    if stray:
        raise ValueError(f"adjclose over close changes on {len(stray)} days with no dividend: {', '.join(stray[:10])}")
    factor = float(scale.iloc[0])
    if not pays_dividends:
        if ex_dates or (scale - 1.0).abs().max() > RATIO_STEP:
            raise ValueError("a fund said to pay no dividend has one, or a close with dividends unlike its close")
    elif factor >= DIVIDENDS_IN_BELOW:
        raise ValueError(f"the close with dividends is {factor:.3f} of the close on the first bar: no dividends in it")
    for column in ("open", "high", "low"):
        frame[column] = frame[column] * scale
    frame["close"] = frame["adjclose"]
    return frame.drop(columns=["adjclose"]).reset_index(drop=True), empty, factor


__all__ = ["CHART_URL", "DIVIDENDS_IN_BELOW", "frame_from_chart"]
