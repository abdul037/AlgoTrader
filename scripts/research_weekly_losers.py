"""Run candidate 12 (roadmap stage 3; app/research/weekly_losers.py).

Research only, offline. Steps and guards as for candidates 10 and 11:

* ``fetch``: SPY's and the stocks' daily histories from Yahoo's chart answer, kept as they came,
  and a manifest of their SHA-256 (no price printed). It can be resumed until every stock is in or
  has failed ``MAX_TRIES`` times; then it is finished and refused;
* ``check``: whether every period's prices can be read, before the test; counts and dates only;
* ``test``: refused unless the manifest is finished, its SHA-256 is in OPS_LOG and the code is
  committed; prints the saved report's SHA-256, which goes into OPS_LOG with the figures;
* ``held-back``: refused until that SHA-256 is in OPS_LOG, unless the prices and the study's code
  are the ones the report was made with, and unless its test figures come out the same.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.research import weekly_losers, wide_universe  # noqa: E402

CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?period1={start}&period2={end}&interval=1d&events=div%2Csplits"
LOG = ROOT / "OPS_LOG.md"
MANIFEST = "manifest.json"
TEST_REPORT = "report_test.json"
HELD_BACK_REPORT = "report_held_back.json"
RUNNER = "scripts/research_weekly_losers.py"
PAUSE_SECONDS = 1.0
MAX_TRIES = 3


def symbols() -> list[str]:
    return [weekly_losers.BENCHMARK, *wide_universe.outside_stocks()]


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def code_state() -> dict[str, object]:
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=False)
    dirty = subprocess.run(["git", "status", "--porcelain", "app", "scripts"], cwd=ROOT, capture_output=True, text=True, check=False)
    return {"commit": head.stdout.strip(), "clean": head.returncode == 0 and dirty.returncode == 0 and not dirty.stdout.strip()}


def same_study_code(commit: str) -> bool:
    diff = subprocess.run(["git", "diff", "--quiet", commit, "HEAD", "--", "app", RUNNER], cwd=ROOT, check=False)
    return diff.returncode == 0


def fetch(directory: Path) -> int:
    path = directory / MANIFEST
    now = datetime.now(UTC)
    manifest = json.loads(path.read_text()) if path.exists() else {
        "end": int(datetime(now.year, now.month, now.day, tzinfo=UTC).timestamp()), "files": {}, "tries": {}, "finished": False,
    }
    if manifest["finished"]:
        print("refused: the prices are fetched once, and the manifest is finished")
        return 6
    (directory / "raw").mkdir(parents=True, exist_ok=True)
    first = wide_universe.FIRST_BAR
    start = int(datetime(first.year, first.month, first.day, tzinfo=UTC).timestamp())
    for _ in range(MAX_TRIES):
        for symbol in symbols():
            tries = manifest["tries"].get(symbol, 0)
            if symbol in manifest["files"] or tries >= MAX_TRIES:
                continue
            manifest["tries"][symbol] = tries + 1
            url = CHART_URL.format(symbol=wide_universe.yahoo_symbol(symbol), start=start, end=manifest["end"])
            try:
                request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(request, timeout=40) as response:
                    body = response.read()
                if not (json.loads(body).get("chart") or {}).get("result"):
                    raise ValueError("no result in the answer")
            except Exception as exc:  # noqa: BLE001 - whatever went wrong, it is one failed try
                print(f"{symbol}: failed ({type(exc).__name__}), try {tries + 1}", flush=True)
            else:
                (directory / "raw" / f"{symbol}.json").write_bytes(body)
                manifest["files"][symbol] = hashlib.sha256(body).hexdigest()
            path.write_text(json.dumps(manifest, indent=1, sort_keys=True))
            time.sleep(PAUSE_SECONDS)
    missing = [symbol for symbol in symbols() if symbol not in manifest["files"]]
    manifest["finished"] = True
    path.write_text(json.dumps(manifest, indent=1, sort_keys=True))
    print(f"held {len(manifest['files'])} of {len(symbols())}; not found: {missing}")
    print(f"manifest sha256 {_sha(path)}")
    return 0


def _payloads(directory: Path) -> dict[str, dict]:
    manifest = json.loads((directory / MANIFEST).read_text())
    if not manifest["finished"]:
        raise ValueError("the fetch is not finished")
    out = {}
    for symbol in symbols():
        if symbol not in manifest["files"]:
            continue
        body = (directory / "raw" / f"{symbol}.json").read_bytes()
        if hashlib.sha256(body).hexdigest() != manifest["files"][symbol]:
            raise ValueError(f"{symbol}'s prices are not the ones in the manifest")
        out[symbol] = json.loads(body)
    return out


def _save(directory: Path, name: str, result: dict) -> None:
    path = directory / name
    path.write_text(json.dumps(result, indent=1, sort_keys=True, default=str))
    shown = {k: {a: b for a, b in v.items() if a != "every_trade_pct"} if isinstance(v, dict) else v for k, v in result.items()}
    print(json.dumps(shown, indent=1, default=str))  # the trades are in the file
    print(f"sha256 of the saved report: {_sha(path)}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=["fetch", "check", "test", "held-back"])
    parser.add_argument("--dir", required=True, type=Path)
    args = parser.parse_args()
    if args.step == "fetch":
        return fetch(args.dir)
    if args.step == "check":
        print(json.dumps(weekly_losers.check(_payloads(args.dir), now=datetime.now(UTC)), indent=1))
        return 0
    prices, code = _sha(args.dir / MANIFEST), code_state()
    if not code["clean"]:
        print("refused: the study's code has changes not committed")
        return 8
    if prices not in LOG.read_text():
        print("refused: the manifest's SHA-256 is not in OPS_LOG.md; log it in full first")
        return 9
    made_by = {"prices_sha256": prices, "code": code}
    if args.step == "test":
        if (args.dir / TEST_REPORT).exists():
            print(f"refused: {TEST_REPORT} exists; the test period is run once")
            return 4
        _save(args.dir, TEST_REPORT, {**weekly_losers.study(_payloads(args.dir), now=datetime.now(UTC)), **made_by})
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
    if not same_study_code(str((test_saved.get("code") or {}).get("commit"))):
        print("refused: the study's code is not the code the test-period report was made by")
        return 10
    now = datetime.fromisoformat(test_saved["computed_at"])
    result = weekly_losers.study(_payloads(args.dir), now=now, include_held_back=True)
    if json.loads(json.dumps(result["test"], default=str)) != test_saved["test"]:
        print("refused: the test figures differ from the logged report")
        return 3
    _save(args.dir, HELD_BACK_REPORT, {**result, **made_by})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
