"""Run the sector-fund rotation study (roadmap stage 3, candidate 7; app/research/sector_rotation.py).

Research only, offline. Steps:

* ``fetch``: the ten funds' whole daily histories with dividends from Yahoo's chart answer
  (candidates 5 and 6's route), one file a fund and a manifest of their SHA-256 (no price
  printed);
* ``test``: the test period's figures, saved with the manifest's SHA-256 (never over an earlier
  report); prints the saved report's SHA-256, which goes into OPS_LOG with the figures;
* ``held-back``: refused until that SHA-256 is in OPS_LOG and unless the prices are the ones the
  report names; run as of the report's own time, so its months are the logged ones.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.research import sector_rotation  # noqa: E402

LOG = ROOT / "OPS_LOG.md"
SYMBOLS = (sector_rotation.BENCHMARK, *sector_rotation.FUNDS)
MANIFEST = "manifest.json"
TEST_REPORT = "report_test.json"
HELD_BACK_REPORT = "report_held_back.json"
CHART_URL = (
    "https://query2.finance.yahoo.com/v8/finance/chart/{symbol}?period1=0&period2={end}"
    "&interval=1d&events=div%2Csplits&includeAdjustedClose=true"
)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


DIVIDENDS_IN_BELOW = 0.95  # the first bar's adjclose over close: decades of dividends are far below


def frame_from_chart(body: bytes) -> tuple[pd.DataFrame, int, float]:
    """A fund's daily bars from Yahoo's chart answer, the close taken as the close with
    dividends (``adjclose``) and the rest scaled to it; how many empty rows were dropped; and
    the first bar's adjclose over close, which shows the dividends are in (the review of 12-15)."""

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
    empty = int(frame[["close", "adjclose"]].isna().any(axis=1).sum())
    frame = frame.dropna(subset=["close", "adjclose"])
    scale = frame["adjclose"] / frame["close"]
    factor = float(scale.iloc[0])
    if factor >= DIVIDENDS_IN_BELOW:
        raise ValueError(f"the close with dividends is {factor:.3f} of the close on the first bar: no dividends in it")
    for column in ("open", "high", "low"):
        frame[column] = frame[column] * scale
    frame["close"] = frame["adjclose"]
    return frame.drop(columns=["adjclose"]).reset_index(drop=True), empty, factor


def fetch(directory: Path) -> int:
    if (directory / MANIFEST).exists():
        print(f"refused: {MANIFEST} exists; the prices are fetched once")
        return 6
    directory.mkdir(parents=True, exist_ok=True)
    end = int(datetime.now(UTC).timestamp())
    manifest = {}
    for symbol in SYMBOLS:
        request = urllib.request.Request(CHART_URL.format(symbol=symbol, end=end), headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=60) as response:
            body = response.read()
        (directory / f"{symbol}.json").write_bytes(body)
        frame, empty, factor = frame_from_chart(body)
        path = directory / f"{symbol}.csv"
        frame.to_csv(path, index=False)
        manifest[symbol] = {
            "rows": len(frame), "dropped": empty, "dividend_factor_first_bar": round(factor, 4),
            "first": str(frame["timestamp"].min().date()),
            "last": str(frame["timestamp"].max().date()), "sha256": _sha(path),
        }
        print(symbol, json.dumps(manifest[symbol]))
        time.sleep(1.5)
    (directory / MANIFEST).write_text(json.dumps(manifest, indent=1, sort_keys=True))
    print(f"manifest sha256 {_sha(directory / MANIFEST)}")
    return 0


def _daily(directory: Path) -> dict[str, pd.DataFrame]:
    manifest = json.loads((directory / MANIFEST).read_text())
    out = {}
    for symbol in SYMBOLS:
        path = directory / f"{symbol}.csv"
        if _sha(path) != manifest[symbol]["sha256"]:
            raise ValueError(f"{symbol}'s prices are not the ones in the manifest")
        frame = pd.read_csv(path)
        frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True)
        out[symbol] = frame
    return out


def _save(directory: Path, name: str, result: dict) -> Path:
    path = directory / name
    path.write_text(json.dumps(result, indent=1, sort_keys=True, default=str))
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=["fetch", "test", "held-back"])
    parser.add_argument("--dir", required=True, type=Path)
    args = parser.parse_args()
    if args.step == "fetch":
        return fetch(args.dir)
    prices = _sha(args.dir / MANIFEST)
    if args.step == "test":
        if (args.dir / TEST_REPORT).exists():
            print(f"refused: {TEST_REPORT} exists; the test period is run once")
            return 4
        result = sector_rotation.study(_daily(args.dir), now=datetime.now(UTC))
        result["prices_sha256"] = prices
        path = _save(args.dir, TEST_REPORT, result)
        print(json.dumps(result, indent=1, default=str))
        print(f"prices (manifest) sha256 {prices}")
        print(f"sha256 of the saved report: {_sha(path)}")
        return 0
    if (args.dir / HELD_BACK_REPORT).exists():
        print(f"refused: {HELD_BACK_REPORT} exists; the held-back period is read once")
        return 7
    saved = args.dir / TEST_REPORT
    if not saved.exists() or _sha(saved) not in LOG.read_text():
        print("refused: the test-period report's SHA-256 is not in OPS_LOG.md; log its figures first")
        return 2
    test_saved = json.loads(saved.read_text())
    if test_saved.get("prices_sha256") != prices:
        print("refused: the prices are not the ones the test-period report was made from")
        return 5
    now = datetime.fromisoformat(test_saved["computed_at"])
    result = sector_rotation.study(_daily(args.dir), now=now, include_held_back=True)
    result["prices_sha256"] = prices
    if json.loads(json.dumps(result["test"], default=str)) != test_saved["test"]:
        print("refused: the test figures differ from the logged report")
        return 3
    path = _save(args.dir, HELD_BACK_REPORT, result)
    print(json.dumps(result, indent=1, default=str))
    print(f"sha256 of the saved report: {_sha(path)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
