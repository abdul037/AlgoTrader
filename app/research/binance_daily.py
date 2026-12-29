"""Daily bars from Binance's public files (data.binance.vision), for research only.

Its dataset terms (4.1, 4.2) allow personal backtesting by script and personal trading with one's
own money, and forbid passing the data on: the files are kept outside the repository, and nothing
here prints a price. Plain requests under a plain name, one after the other.
"""

from __future__ import annotations

import csv
import hashlib
import io
import time
import urllib.request
import zipfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pandas as pd

BASE = "https://data.binance.vision/data/spot/monthly/klines/{s}/1d/{s}-1d-{m}.zip"
AGENT = "personal-research-script"
PAUSE_SECONDS = 0.2
MICROSECONDS_FROM = 10**14  # opening times are in ms up to 2024-12-31, in microseconds after


def months(first: str, last: str) -> list[str]:
    return [str(p) for p in pd.period_range(first, last, freq="M")]


def _read(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": AGENT})
    with urllib.request.urlopen(request, timeout=40) as response:
        return response.read()


def download(symbol: str, first: str, last: str, directory: Path) -> int:
    """Fetch the months not held yet, each checked against its published SHA-256."""
    directory.mkdir(parents=True, exist_ok=True)
    fetched = 0
    for month in months(first, last):
        target = directory / f"{symbol}-1d-{month}.zip"
        if target.exists():
            continue
        url = BASE.format(s=symbol, m=month)
        body = _read(url)
        expected = _read(url + ".CHECKSUM").decode().split()[0]
        if hashlib.sha256(body).hexdigest() != expected:
            raise ValueError(f"{symbol} {month}: the file does not match its checksum")
        target.write_bytes(body)
        fetched += 1
        time.sleep(PAUSE_SECONDS)
    return fetched


def opening_day(stamp: int) -> date:
    seconds = stamp / (1_000_000 if stamp >= MICROSECONDS_FROM else 1_000)
    opened = datetime.fromtimestamp(seconds, UTC)
    if (opened.hour, opened.minute, opened.second) != (0, 0, 0):
        raise ValueError(f"a daily bar opens at {opened.isoformat()}, not at midnight UTC")
    return opened.date()


def parse(body: bytes) -> list[tuple[date, float, float, float, float]]:
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        (name,) = archive.namelist()
        text = archive.read(name).decode()
    rows = []
    for row in csv.reader(io.StringIO(text)):
        if not row or not row[0].strip().isdigit():
            continue  # a header line
        rows.append((opening_day(int(row[0])), *(float(x) for x in row[1:5])))
    return rows


def load(symbol: str, first: str, last: str, directory: Path, *, gaps: bool = False) -> pd.DataFrame:
    """Every day from the first bar to the end of ``last``, or an error. With ``gaps`` a missing day
    is left out (never filled) and the study decides whether too many are missing."""
    rows = []
    for month in months(first, last):
        part = parse((directory / f"{symbol}-1d-{month}.zip").read_bytes())
        if not part or any(day.strftime("%Y-%m") != month for day, *_ in part):
            raise ValueError(f"{symbol} {month}: empty, or a day of another month")
        rows += part
    table = pd.DataFrame(rows, columns=["day", "open", "high", "low", "close"]).set_index("day")
    days = list(table.index)
    end = (pd.Period(last, freq="M") + 1).start_time.date() - timedelta(days=1)
    expected = [d.date() for d in pd.date_range(days[0], end)]
    if days != (sorted(set(days)) if gaps else expected):
        raise ValueError(f"{symbol}: {len(set(expected) - set(days))} days missing, or days repeated or out of order")
    body = table[["open", "close"]]
    if (table <= 0).any().any() or (table["high"] < body.max(axis=1)).any() or (table["low"] > body.min(axis=1)).any():
        raise ValueError(f"{symbol}: a price is not above zero, or outside its day's range")
    return table
