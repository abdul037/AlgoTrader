"""Run the real-money trial's own trades on past prices (app/research/trial_trades.py).

RESEARCH ONLY, run by hand; the bot never imports or runs this.

    python scripts/research_trial_trades.py test      --dir PRICES --out OUT
    python scripts/research_trial_trades.py held-back --dir PRICES --out OUT

PRICES is candidate 12's gathering (``manifest.json`` and ``raw``); its SHA-256 must be in OPS_LOG
and the code committed. Each period is run once. The held-back period is read only when the test
period passed and its report's SHA-256 is in OPS_LOG. No price is printed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.research import trial_trades, wide_universe  # noqa: E402
from scripts.research_wide_universe import default_settings  # noqa: E402

LOG = ROOT / "OPS_LOG.md"
MARKET = "SPY"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _frame(directory: Path, symbol: str, period: str) -> Any:
    manifest = json.loads((directory / "manifest.json").read_text())
    body = (directory / "raw" / f"{symbol}.json").read_bytes()
    if hashlib.sha256(body).hexdigest() != manifest["files"][symbol]:
        raise ValueError(f"{symbol}'s prices are not the ones in the manifest")
    test = period == wide_universe.TEST
    gathered = datetime.fromtimestamp(manifest["end"], UTC).date()
    return wide_universe.bars_from_chart(
        json.loads(body), today=min(gathered, date.today()),
        until=wide_universe.HELD_BACK_FROM if test else None,
        judged_from=None if test else wide_universe.HELD_BACK_FROM,
    )[0]


def _one(directory: str, symbol: str, period: str) -> tuple[str, Any]:
    try:
        folder = Path(directory)
        spy = _frame(folder, MARKET, period).set_index("date")
        frame = _frame(folder, symbol, period)
        return symbol, trial_trades.run_stock(frame, period, symbol=symbol, settings=default_settings(), spy=spy)
    except wide_universe.Unreadable as exc:
        return symbol, f"left out: {exc}"


def run(directory: Path, period: str, workers: int) -> dict[str, Any]:
    names = [s for s in json.loads((directory / "manifest.json").read_text())["files"] if s != MARKET]
    results: dict[str, Any] = {}
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for done in [pool.submit(_one, str(directory), name, period) for name in sorted(names)]:
            symbol, result = done.result()
            results[symbol] = result
    out = trial_trades.report({s: r for s, r in results.items() if isinstance(r, dict)}, period)
    out["no_run"] = sorted(s for s, r in results.items() if r is None)
    out["left_out"] = {s: r for s, r in results.items() if isinstance(r, str)}
    return {"report": out, "trades": [t for r in results.values() if isinstance(r, dict) for t in r["trial"]]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=["test", "held-back"])
    parser.add_argument("--dir", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    git = ["git", "-C", str(ROOT)]
    if subprocess.run([*git, "status", "--porcelain", "app", "scripts"], capture_output=True, text=True, check=True).stdout.strip():
        print("refused: code not committed")
        return 8
    if _sha(args.dir / "manifest.json") not in LOG.read_text():
        print("refused: the manifest's SHA-256 is not in OPS_LOG.md")
        return 9
    period = wide_universe.TEST if args.step == "test" else wide_universe.HELD_BACK
    target, tested = args.out / f"trial_{period}.json", args.out / f"trial_{wide_universe.TEST}.json"
    if target.exists():
        print(f"refused: {target.name} exists; a period is run once")
        return 4
    if args.step == "held-back":
        if not tested.exists() or _sha(tested) not in LOG.read_text():
            print("refused: log the test period's report first")
            return 2
        if not json.loads(tested.read_text())["report"]["mark"]["passed"]:
            print("refused: the test period failed, so the held-back years stay unread")
            return 3
    began = time.monotonic()
    result = run(args.dir, period, args.workers)
    result["code"] = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    args.out.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(result, sort_keys=True))
    print(json.dumps(result["report"], indent=1))
    print(f"{time.monotonic() - began:.0f} s; sha256 of the saved report: {_sha(target)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
