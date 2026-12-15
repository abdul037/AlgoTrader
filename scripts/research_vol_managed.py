"""Run the volatility-managed SPY study (roadmap stage 3, candidate 6; app/research/vol_managed.py).

Research only, offline. Steps:

* ``fetch``: SPY's whole daily history with dividends through the bot's Yahoo loader, saved
  with its SHA-256 (no price printed);
* ``test``: the test period's figures for both versions, saved with the prices file's SHA-256
  (never over an earlier report); prints the saved report's SHA-256, which goes into OPS_LOG
  with the figures;
* ``held-back``: refused until that SHA-256 is in OPS_LOG and unless the prices file is the
  one the report names; run as of the report's own time, so its months are the logged ones.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.research import vol_managed  # noqa: E402

LOG = ROOT / "OPS_LOG.md"
PRICES = "spy_daily.csv"
TEST_REPORT = "report_test.json"
HELD_BACK_REPORT = "report_held_back.json"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


CHART_URL = (
    "https://query2.finance.yahoo.com/v8/finance/chart/{symbol}?period1=0&period2={end}"
    "&interval=1d&events=div%2Csplits&includeAdjustedClose=true"
)


def _from_chart(directory: Path) -> pd.DataFrame:
    """The same Yahoo history from its chart answer (candidate 5's source), when the loader is
    refused: the close is the close with dividends (``adjclose``), the rest scaled to it."""

    import urllib.request

    url = CHART_URL.format(symbol=vol_managed.SYMBOL, end=int(datetime.now(UTC).timestamp()))
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=60) as response:
        body = response.read()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "spy_chart.json").write_bytes(body)
    result = json.loads(body)["chart"]["result"][0]
    if result["meta"].get("dataGranularity") != "1d":
        raise ValueError(f"not daily bars: {result['meta'].get('dataGranularity')}")
    quote = result["indicators"]["quote"][0]
    adjusted = result["indicators"]["adjclose"][0]["adjclose"]
    frame = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(result["timestamp"], unit="s", utc=True),
            "open": quote["open"], "high": quote["high"], "low": quote["low"], "close": quote["close"],
            "volume": quote["volume"], "adjclose": adjusted,
        }
    )
    empty = int(frame[["close", "adjclose"]].isna().any(axis=1).sum())
    print(f"rows with no close dropped: {empty}")
    frame = frame.dropna(subset=["close", "adjclose"])
    scale = frame["adjclose"] / frame["close"]
    for column in ("open", "high", "low"):
        frame[column] = frame[column] * scale
    frame["close"] = frame["adjclose"]
    return frame.drop(columns=["adjclose"]).reset_index(drop=True)


def fetch(directory: Path, source: str) -> None:
    if source == "chart":
        frame = _from_chart(directory)
    else:
        from app.data.yfinance_loader import load_yfinance_history

        frame = load_yfinance_history(vol_managed.SYMBOL, period="max", interval="1d", auto_adjust=True)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / PRICES
    frame.to_csv(path, index=False)
    stamps = pd.to_datetime(frame["timestamp"], utc=True)
    print(json.dumps({"rows": len(frame), "first": str(stamps.min().date()), "last": str(stamps.max().date()),
                      "sha256": _sha(path)}))


def _daily(directory: Path) -> pd.DataFrame:
    frame = pd.read_csv(directory / PRICES)
    frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True)
    return frame


def _save(directory: Path, name: str, result: dict) -> Path:
    path = directory / name
    path.write_text(json.dumps(result, indent=1, sort_keys=True, default=str))
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=["fetch", "test", "held-back"])
    parser.add_argument("--dir", required=True, type=Path)
    parser.add_argument("--source", choices=["loader", "chart"], default="loader")
    args = parser.parse_args()
    if args.step == "fetch":
        fetch(args.dir, args.source)
        return 0
    prices = _sha(args.dir / PRICES)
    if args.step == "test":
        if (args.dir / TEST_REPORT).exists():
            print(f"refused: {TEST_REPORT} exists; the test period is run once")
            return 4
        result = vol_managed.study(_daily(args.dir), now=datetime.now(UTC))
        result["prices_sha256"] = prices
        path = _save(args.dir, TEST_REPORT, result)
        print(json.dumps(result, indent=1, default=str))
        print(f"prices sha256 {prices}")
        print(f"sha256 of the saved report: {_sha(path)}")
        return 0
    saved = args.dir / TEST_REPORT
    if not saved.exists() or _sha(saved) not in LOG.read_text():
        print("refused: the test-period report's SHA-256 is not in OPS_LOG.md; log its figures first")
        return 2
    test_saved = json.loads(saved.read_text())
    if test_saved.get("prices_sha256") != prices:
        print("refused: the prices file is not the one the test-period report was made from")
        return 5
    now = datetime.fromisoformat(test_saved["computed_at"])
    result = vol_managed.study(_daily(args.dir), now=now, include_held_back=True)
    result["prices_sha256"] = prices
    for name, version in result["versions"].items():
        if json.loads(json.dumps(version["test"], default=str)) != test_saved["versions"][name]["test"]:
            print(f"refused: version {name}'s test figures differ from the logged report")
            return 3
    path = _save(args.dir, HELD_BACK_REPORT, result)
    print(json.dumps(result, indent=1, default=str))
    print(f"sha256 of the saved report: {_sha(path)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
