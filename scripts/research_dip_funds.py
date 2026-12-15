"""Run the dip rule on six index funds (roadmap stage 3, candidate 9; app/research/dip_funds.py).

Research only, offline. Steps, each once:

* ``fetch``: the six funds' whole daily histories with dividends from Yahoo's chart answer
  (``app/research/yahoo_chart.py``), one file a fund and a manifest of their SHA-256 (no price
  printed);
* ``test``: refused unless the manifest's SHA-256 is in OPS_LOG and the code is committed; the
  test period's figures, saved with the manifest's SHA-256 and the commit; prints the saved
  report's SHA-256, which goes into OPS_LOG with the figures;
* ``held-back``: refused until that SHA-256 is in OPS_LOG, unless the prices are the ones the
  report names and the study's code under ``app/`` is unchanged since the report's commit; run
  as of the report's own time, and refused unless its period ends ``HELD_BACK_TO``.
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

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.research import dip_funds  # noqa: E402
from app.research.yahoo_chart import CHART_URL, frame_from_chart  # noqa: E402

LOG = ROOT / "OPS_LOG.md"
MANIFEST = "manifest.json"
TEST_REPORT = "report_test.json"
HELD_BACK_REPORT = "report_held_back.json"
HELD_BACK_TO = "2026-11"
COMPANION = "SPY"  # for the shown comparison with SPY only


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def code_state() -> dict[str, object]:
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=False)
    dirty = subprocess.run(["git", "status", "--porcelain", "app", "scripts"], cwd=ROOT, capture_output=True, text=True, check=False)
    return {"commit": head.stdout.strip(), "clean": head.returncode == 0 and dirty.returncode == 0 and not dirty.stdout.strip()}


def same_study_code(commit: str) -> bool:
    diff = subprocess.run(["git", "diff", "--quiet", commit, "HEAD", "--", "app"], cwd=ROOT, check=False)
    return diff.returncode == 0


def fetch(directory: Path) -> int:
    if (directory / MANIFEST).exists():
        print(f"refused: {MANIFEST} exists; the prices are fetched once")
        return 6
    directory.mkdir(parents=True, exist_ok=True)
    end = int(datetime.now(UTC).timestamp())
    manifest = {}
    for fund in (*dip_funds.FUNDS, COMPANION):
        request = urllib.request.Request(CHART_URL.format(symbol=fund, end=end), headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=60) as response:
            body = response.read()
        (directory / f"{fund}.json").write_bytes(body)
        frame, empty, factor = frame_from_chart(body)
        frame.to_csv(directory / f"{fund}.csv", index=False)
        manifest[fund] = {
            "rows": len(frame), "dropped": empty, "dividend_factor_first_bar": round(factor, 4),
            "first": str(frame["timestamp"].min().date()), "last": str(frame["timestamp"].max().date()),
            "sha256": _sha(directory / f"{fund}.csv"),
        }
        print(fund, json.dumps(manifest[fund]))
        time.sleep(1.5)
    (directory / MANIFEST).write_text(json.dumps(manifest, indent=1, sort_keys=True))
    print(f"manifest sha256 {_sha(directory / MANIFEST)}")
    return 0


def _daily(directory: Path) -> dict[str, pd.DataFrame]:
    manifest = json.loads((directory / MANIFEST).read_text())
    out = {}
    for fund in (*dip_funds.FUNDS, COMPANION):
        path = directory / f"{fund}.csv"
        if _sha(path) != manifest[fund]["sha256"]:
            raise ValueError(f"{fund}'s prices are not the ones in the manifest")
        frame = pd.read_csv(path)
        frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True)
        out[fund] = frame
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
    code = code_state()
    if not code["clean"]:
        print("refused: the study's code has changes not committed")
        return 8
    if prices not in LOG.read_text():
        print("refused: the manifest's SHA-256 is not in OPS_LOG.md; log it in full first")
        return 9
    if args.step == "test":
        if (args.dir / TEST_REPORT).exists():
            print(f"refused: {TEST_REPORT} exists; the test period is run once")
            return 4
        daily = _daily(args.dir)
        spy = daily.pop(COMPANION)
        result = dip_funds.study(daily, now=datetime.now(UTC), spy=spy)
        if any(entry["held_back"]["to"] != HELD_BACK_TO for entry in result["funds"].values()):
            print(f"refused: the held-back period would not end {HELD_BACK_TO}")
            return 11
        result["prices_sha256"] = prices
        result["code"] = code
        path = _save(args.dir, TEST_REPORT, result)
        print(json.dumps(result, indent=1, default=str))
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
    daily = _daily(args.dir)
    spy = daily.pop(COMPANION)
    result = dip_funds.study(daily, now=now, include_held_back=True, spy=spy)
    result["prices_sha256"] = prices
    result["code"] = code
    for fund, entry in result["funds"].items():
        if entry["held_back"]["to"] != HELD_BACK_TO:
            print(f"refused: {fund}'s held-back period does not end {HELD_BACK_TO}")
            return 11
        if json.loads(json.dumps(entry["test"], default=str)) != test_saved["funds"][fund]["test"]:
            print(f"refused: {fund}'s test figures differ from the logged report")
            return 3
    path = _save(args.dir, HELD_BACK_REPORT, result)
    print(json.dumps(result, indent=1, default=str))
    print(f"sha256 of the saved report: {_sha(path)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
