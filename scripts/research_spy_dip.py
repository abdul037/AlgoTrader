"""Run the SPY dip-buying study (roadmap stage 3, candidate 8; app/research/spy_dip.py).

Research only, offline. Steps:

* ``fetch`` (once): SPY's whole daily history with dividends from Yahoo's chart answer
  (``app/research/yahoo_chart.py``), saved with its SHA-256 (no price printed);
* ``test`` (once): the test period's figures, saved with the prices' SHA-256; prints the saved
  report's SHA-256, which goes into OPS_LOG with the figures;
* ``held-back`` (once): refused until that SHA-256 is in OPS_LOG and unless the prices are the
  ones the report names; run as of the report's own time, so its months are the logged ones.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.research import spy_dip  # noqa: E402
from app.research.yahoo_chart import CHART_URL, frame_from_chart  # noqa: E402

LOG = ROOT / "OPS_LOG.md"
PRICES = "spy_daily.csv"
TEST_REPORT = "report_test.json"
HELD_BACK_REPORT = "report_held_back.json"
HELD_BACK_TO = "2026-11"


def code_state() -> dict[str, object]:
    """The commit the study runs on and whether the tree has changes (both reports carry it)."""

    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=False)
    dirty = subprocess.run(["git", "status", "--porcelain", "app", "scripts"], cwd=ROOT, capture_output=True, text=True, check=False)
    return {"commit": head.stdout.strip(), "clean": head.returncode == 0 and dirty.returncode == 0 and not dirty.stdout.strip()}


def same_study_code(commit: str) -> bool:
    """Whether the study's code (everything under ``app/``) is the same now as at ``commit``:
    commits that change only OPS_LOG, as logging the test figures does, leave it the same."""

    diff = subprocess.run(["git", "diff", "--quiet", commit, "HEAD", "--", "app"], cwd=ROOT, check=False)
    return diff.returncode == 0


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fetch(directory: Path) -> int:
    if (directory / PRICES).exists():
        print(f"refused: {PRICES} exists; the prices are fetched once")
        return 6
    directory.mkdir(parents=True, exist_ok=True)
    url = CHART_URL.format(symbol=spy_dip.SYMBOL, end=int(datetime.now(UTC).timestamp()))
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=60) as response:
        body = response.read()
    (directory / "spy_chart.json").write_bytes(body)
    frame, empty, factor = frame_from_chart(body)
    frame.to_csv(directory / PRICES, index=False)
    print(json.dumps({"rows": len(frame), "dropped": empty, "dividend_factor_first_bar": round(factor, 4),
                      "first": str(frame["timestamp"].min().date()), "last": str(frame["timestamp"].max().date()),
                      "sha256": _sha(directory / PRICES)}))
    return 0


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
    args = parser.parse_args()
    if args.step == "fetch":
        return fetch(args.dir)
    prices = _sha(args.dir / PRICES)
    code = code_state()
    if not code["clean"]:
        print("refused: the study's code has changes not committed")
        return 8
    if prices not in LOG.read_text():
        print("refused: the prices' SHA-256 is not in OPS_LOG.md; log it in full first")
        return 9
    if args.step == "test":
        if (args.dir / TEST_REPORT).exists():
            print(f"refused: {TEST_REPORT} exists; the test period is run once")
            return 4
        result = spy_dip.study(_daily(args.dir), now=datetime.now(UTC))
        result["prices_sha256"] = prices
        result["code"] = code
        path = _save(args.dir, TEST_REPORT, result)
        print(json.dumps(result, indent=1, default=str))
        print(f"prices sha256 {prices}")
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
    if not same_study_code(str((test_saved.get("code") or {}).get("commit"))):
        print("refused: the study's code is not the code the test-period report was made by")
        return 10
    now = datetime.fromisoformat(test_saved["computed_at"])
    result = spy_dip.study(_daily(args.dir), now=now, include_held_back=True)
    result["prices_sha256"] = prices
    result["code"] = code
    if result["versions"]["next_open"]["held_back"]["to"] != HELD_BACK_TO:
        print(f"refused: the held-back period does not end {HELD_BACK_TO}")
        return 11
    for name, version in result["versions"].items():
        if json.loads(json.dumps(version["test"], default=str)) != test_saved["versions"][name]["test"]:
            print(f"refused: the {name} test figures differ from the logged report")
            return 3
    path = _save(args.dir, HELD_BACK_REPORT, result)
    print(json.dumps(result, indent=1, default=str))
    print(f"sha256 of the saved report: {_sha(path)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
