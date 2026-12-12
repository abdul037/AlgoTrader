"""Run the wide-universe study (roadmap stage 3, candidate 5; app/research/wide_universe.py).

RESEARCH ONLY, run by hand in a work session; the bot never imports or runs this.

    python scripts/research_wide_universe.py fetch  --dir DIR
    python scripts/research_wide_universe.py run    --dir DIR --period test --group outside
    python scripts/research_wide_universe.py report --dir DIR --group outside
    ... then, only once the test-period figures are in OPS_LOG:
    python scripts/research_wide_universe.py run    --dir DIR --period held_back --group outside --test-period-logged
    python scripts/research_wide_universe.py report --dir DIR --group outside --held-back --test-period-logged

``fetch`` asks Yahoo once for each stock's daily bars and keeps the answers as they came
(``DIR/raw``), with their SHA-256 in ``DIR/manifest.json``. ``run`` is resumable: a stock with
a result file is not run again. Neither prints a price.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.research import wide_universe as study_module  # noqa: E402

CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?period1={start}&period2={end}&interval=1d&events=div%2Csplits"
PAUSE_SECONDS = 1.5
FAILURE_STREAK = 3
MAX_TRIES = 3
GROUPS = {"outside": study_module.outside_stocks, "own": lambda: list(study_module.OWN_STOCKS)}


def _read(path: Path, default: Any) -> Any:
    return json.loads(path.read_text()) if path.exists() else default


def _write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".part")
    temporary.write_text(json.dumps(value))
    temporary.replace(path)


def fetch(directory: Path) -> int:
    manifest = _read(directory / "manifest.json", {"gathered_on": datetime.now(UTC).date().isoformat(), "files": {}})
    tries: dict[str, int] = _read(directory / "tries.json", {})
    gathered_on = date.fromisoformat(manifest["gathered_on"])
    start = int(datetime(study_module.FIRST_BAR.year, study_module.FIRST_BAR.month, study_module.FIRST_BAR.day, tzinfo=UTC).timestamp())
    end = int(datetime(gathered_on.year, gathered_on.month, gathered_on.day, tzinfo=UTC).timestamp())
    wanted = [*GROUPS["outside"](), *GROUPS["own"]()]
    streak = fetched = 0
    for symbol in wanted:
        if symbol in manifest["files"] or tries.get(symbol, 0) >= MAX_TRIES:
            continue
        if streak >= FAILURE_STREAK:
            print(f"stopped: {FAILURE_STREAK} failures in a row")
            break
        tries[symbol] = tries.get(symbol, 0) + 1
        url = CHART_URL.format(symbol=study_module.yahoo_symbol(symbol), start=start, end=end)
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(request, timeout=40) as response:
                body = response.read()
            if not (json.loads(body).get("chart") or {}).get("result"):
                raise ValueError("no result in the answer")
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            streak += 1
            print(f"{symbol}: failed ({type(exc).__name__}), try {tries[symbol]}")
        else:
            streak = 0
            fetched += 1
            (directory / "raw").mkdir(parents=True, exist_ok=True)
            (directory / "raw" / f"{symbol}.json").write_bytes(body)
            manifest["files"][symbol] = {"sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)}
        _write(directory / "manifest.json", manifest)
        _write(directory / "tries.json", tries)
        time.sleep(PAUSE_SECONDS)
    missing = [symbol for symbol in wanted if symbol not in manifest["files"]]
    given_up = [symbol for symbol in missing if tries.get(symbol, 0) >= MAX_TRIES]
    print(f"gathered on {manifest['gathered_on']}: fetched now {fetched}, held {len(manifest['files'])} of {len(wanted)}")
    print(f"still to try: {[s for s in missing if s not in given_up]} | given up: {given_up}")
    digest = hashlib.sha256(json.dumps(manifest["files"], sort_keys=True).encode()).hexdigest()
    print(f"sha256 of the manifest's file list: {digest}")
    return 0


def _one_stock(directory: str, symbol: str, period: str, gathered_on: str) -> str:
    from app.runtime_settings import AppSettings

    began = time.monotonic()
    root = Path(directory)
    out: dict[str, Any] = {"symbol": symbol, "period": period, "trades": {}, "no_run": []}
    try:
        frame, counts = study_module.bars_from_chart(
            json.loads((root / "raw" / f"{symbol}.json").read_text()), today=date.fromisoformat(gathered_on)
        )
    except study_module.Unreadable as exc:
        out["left_out"] = str(exc)
    else:
        out["counts"] = counts
        settings = AppSettings()
        for key in study_module.KEYS:
            trades = study_module.run_stock(frame, key, period, symbol=symbol, settings=settings)
            if trades is None:
                out["no_run"].append(key)
            else:
                out["trades"][key] = trades
    out["seconds"] = round(time.monotonic() - began, 1)
    _write(root / period / f"{symbol}.json", out)
    return symbol


def run(directory: Path, period: str, group: str, workers: int, budget: float) -> int:
    manifest = _read(directory / "manifest.json", None)
    if manifest is None:
        print("nothing fetched yet")
        return 1
    todo = [
        symbol for symbol in GROUPS[group]()
        if symbol in manifest["files"] and not (directory / period / f"{symbol}.json").exists()
    ]
    began = time.monotonic()
    done = 0
    with ProcessPoolExecutor(max_workers=workers) as pool:
        waiting = set()
        queue = list(todo)
        while queue or waiting:
            while queue and len(waiting) < workers and time.monotonic() - began < budget:
                waiting.add(pool.submit(_one_stock, str(directory), queue.pop(0), period, manifest["gathered_on"]))
            if not waiting:
                break
            finished, waiting = wait(waiting, return_when=FIRST_COMPLETED)
            for future in finished:
                future.result()
                done += 1
    left = [symbol for symbol in GROUPS[group]() if symbol in manifest["files"] and not (directory / period / f"{symbol}.json").exists()]
    print(f"{period} {group}: ran {done} stocks in {time.monotonic() - began:.0f}s, {len(left)} left to run")
    return 0


def report(directory: Path, group: str, held_back: bool) -> int:
    manifest = _read(directory / "manifest.json", {"files": {}})
    wanted = GROUPS[group]()
    pooled: dict[str, dict[str, list[dict[str, Any]]]] = {}
    notes: dict[str, Any] = {"not_fetched": [s for s in wanted if s not in manifest["files"]]}
    for period in [study_module.TEST, *([study_module.HELD_BACK] if held_back else [])]:
        trades: dict[str, list[dict[str, Any]]] = {key: [] for key in study_module.KEYS}
        note = {"stocks_run": 0, "not_run_yet": [], "left_out": {}, "no_run": [], "widened": 0, "missing": 0, "volume_missing": 0, "bars": 0}
        for symbol in wanted:
            if symbol not in manifest["files"]:
                continue
            result = _read(directory / period / f"{symbol}.json", None)
            if result is None:
                note["not_run_yet"].append(symbol)
            elif "left_out" in result:
                note["left_out"][symbol] = result["left_out"]
            elif len(result["no_run"]) == len(study_module.KEYS):
                note["no_run"].append(symbol)
            else:
                note["stocks_run"] += 1
                for name in ("widened", "missing", "volume_missing", "bars"):
                    note[name] += result["counts"][name]
                for key, rows in result["trades"].items():
                    trades[key].extend(rows)
        pooled[period] = trades
        notes[period] = note
    figures = study_module.study(pooled[study_module.TEST], pooled.get(study_module.HELD_BACK))
    _write(directory / f"report_{group}{'_held_back' if held_back else ''}.json", {"notes": notes, "study": figures})
    print(f"group {group} | rule {figures['rule']}")
    print("notes:", json.dumps(notes))
    for period in pooled:
        print(f"\n{period.upper()}")
        for key in study_module.KEYS:
            f = figures["keys"][key][period]
            if not f["trades"]:
                print(f"  {key:36} no trades")
                continue
            print(
                f"  {key:36} n {f['trades']:6d} stocks {f['stocks']:3d} mean {f['mean_r']:+.4f}R se {f['se_r']} "
                f"family range {f['r_range_family']} | excess {f['excess_r']:+.4f}R se {f['se_excess_r']} "
                f"family range {f['excess_r_range_family']} | gaining {f['share_gaining']} sessions {f['mean_sessions']} "
                f"financing {f['mean_financing_r']}R | mark {f['mark']}"
                + (f" clearly_losing {f['clearly_losing']}" if period == study_module.TEST else "")
            )
    print("\nmet the test-period mark:", figures["met_test_mark"], "| clearly losing:", figures["clearly_losing"])
    if held_back:
        print("passed keys:", figures["passed_keys"], "| candidate passed =", figures["passed"])
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=["fetch", "run", "report"])
    parser.add_argument("--dir", required=True, type=Path)
    parser.add_argument("--period", choices=[study_module.TEST, study_module.HELD_BACK], default=study_module.TEST)
    parser.add_argument("--group", choices=sorted(GROUPS), default="outside")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--budget-seconds", type=float, default=3600.0)
    parser.add_argument("--held-back", action="store_true")
    parser.add_argument("--test-period-logged", action="store_true")
    args = parser.parse_args()
    needs_log = (args.step == "run" and args.period == study_module.HELD_BACK) or (args.step == "report" and args.held_back)
    if needs_log and not args.test_period_logged:
        print("the held-back period is read only after the test-period figures are in OPS_LOG (--test-period-logged)")
        return 2
    if args.step == "fetch":
        return fetch(args.dir)
    if args.step == "run":
        return run(args.dir, args.period, args.group, args.workers, args.budget_seconds)
    return report(args.dir, args.group, args.held_back)


if __name__ == "__main__":
    raise SystemExit(main())
