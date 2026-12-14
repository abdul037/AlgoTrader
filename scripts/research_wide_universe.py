"""Run the wide-universe study (roadmap stage 3, candidate 5; app/research/wide_universe.py).

RESEARCH ONLY, run by hand in a work session; the bot never imports or runs this.

    python scripts/research_wide_universe.py fetch  --dir DIR
    python scripts/research_wide_universe.py run    --dir DIR --period test --group outside
    python scripts/research_wide_universe.py report --dir DIR --group outside
    ... then, only once the test-period figures are in OPS_LOG:
    python scripts/research_wide_universe.py run    --dir DIR --period held_back --group outside --test-period-logged
    python scripts/research_wide_universe.py report --dir DIR --group outside --held-back --test-period-logged

``fetch`` asks Yahoo once for each stock's daily bars and keeps the answers as they came
(``DIR/raw``), with their SHA-256 in ``DIR/manifest.json``. ``run`` is resumable: a stock whose
result file was made by this code (every app/**/*.py file and this script) from this raw file
is not run again; a stock whose worker dies is run again alone. ``report`` gives marks only for
the outside stocks, and only when the fetch is finished, every fetched stock has been run and
all were built with one set of strategy settings; it prints the saved report's SHA-256. The
held-back period is run and read only with the flag, a finished test-period report by this
code, and that report's SHA-256 in OPS_LOG.md; a held-back period not finished is not shown.
None of them prints a price.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import sys
import time
import urllib.request
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.research import wide_universe as study_module  # noqa: E402

CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?period1={start}&period2={end}&interval=1d&events=div%2Csplits"
PAUSE_SECONDS = 1.5
FAILURE_STREAK = 3
MAX_TRIES = 3
JUDGED_GROUP = "outside"  # the bot's own stocks are shown with no mark and no pass
GROUPS = {"outside": study_module.outside_stocks, "own": lambda: list(study_module.OWN_STOCKS)}
RUNNER = "scripts/research_wide_universe.py"
LOG = ROOT / "OPS_LOG.md"  # where the test-period figures are logged before the held-back read


def _read(path: Path, default: Any) -> Any:
    return json.loads(path.read_text()) if path.exists() else default


def _write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".part")
    temporary.write_text(json.dumps(value))
    temporary.replace(path)


def code_files() -> list[str]:
    """Every file the study's results depend on: all of app/ (the engine, the cost model, the
    indicators, the strategies, the settings' defaults, the study) and this script."""

    return sorted([path.relative_to(ROOT).as_posix() for path in (ROOT / "app").rglob("*.py")] + [RUNNER])


def code_stamp() -> str:
    """The SHA-256 of ``code_files``, names and contents: a result made by other code is not
    pooled, and the held-back period is not read with other code than the test period's."""

    digest = hashlib.sha256()
    for name in code_files():
        digest.update(name.encode() + b"\0" + (ROOT / name).read_bytes() + b"\0")
    return digest.hexdigest()


def default_settings() -> Any:
    """The settings as the code has them: no environment file, and no environment variable
    that names a setting (so a work session's environment cannot move a strategy's settings)."""

    from app.runtime_settings import AppSettings

    names = {name.upper() for name in AppSettings.model_fields}
    for variable in [variable for variable in os.environ if variable.upper() in names]:
        os.environ.pop(variable)
    return AppSettings(_env_file=None)


def parameters_stamp(settings: Any) -> str:
    """The SHA-256 of every key's strategy as built (its class and its settings)."""

    built = {
        key: [type(strategy).__name__, sorted((name, repr(value)) for name, value in vars(strategy).items())]
        for key in study_module.KEYS
        for strategy in [study_module.strategy_for(key, settings)]
    }
    return hashlib.sha256(json.dumps(built, sort_keys=True).encode()).hexdigest()


def fetch(directory: Path) -> int:
    manifest = _read(directory / "manifest.json", {"gathered_on": datetime.now(UTC).date().isoformat(), "files": {}})
    tries: dict[str, int] = _read(directory / "tries.json", {})
    gathered_on = date.fromisoformat(manifest["gathered_on"])
    first = study_module.FIRST_BAR
    start = int(datetime(first.year, first.month, first.day, tzinfo=UTC).timestamp())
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
        _write(directory / "tries.json", tries)  # before the request: a try that dies still counts
        url = CHART_URL.format(symbol=study_module.yahoo_symbol(symbol), start=start, end=end)
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(request, timeout=40) as response:
                body = response.read()
            if not (json.loads(body).get("chart") or {}).get("result"):
                raise ValueError("no result in the answer")
        except Exception as exc:  # noqa: BLE001 - whatever went wrong, it is one failed try
            streak += 1
            print(f"{symbol}: failed ({type(exc).__name__}), try {tries[symbol]}")
        else:
            streak = 0
            fetched += 1
            (directory / "raw").mkdir(parents=True, exist_ok=True)
            (directory / "raw" / f"{symbol}.json").write_bytes(body)
            manifest["files"][symbol] = {"sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)}
            _write(directory / "manifest.json", manifest)
        time.sleep(PAUSE_SECONDS)
    _write(directory / "manifest.json", manifest)
    missing = [symbol for symbol in wanted if symbol not in manifest["files"]]
    given_up = [symbol for symbol in missing if tries.get(symbol, 0) >= MAX_TRIES]
    print(f"gathered on {manifest['gathered_on']}: fetched now {fetched}, held {len(manifest['files'])} of {len(wanted)}")
    print(f"still to try: {[s for s in missing if s not in given_up]} | given up: {given_up}")
    digest = hashlib.sha256(json.dumps(manifest["files"], sort_keys=True).encode()).hexdigest()
    print(f"sha256 of the manifest's file list: {digest}")
    return 0


def _stamp(manifest: dict[str, Any], symbol: str, code: str | None = None) -> dict[str, str]:
    return {"code": code or code_stamp(), "raw": manifest["files"][symbol].get("sha256", ""), "gathered_on": manifest["gathered_on"]}


def _current(
    directory: Path, period: str, symbol: str, manifest: dict[str, Any], code: str | None = None
) -> dict[str, Any] | None:
    """The stock's result for the period if this code made it from this raw file, else None."""

    try:
        result = _read(directory / period / f"{symbol}.json", None)
    except ValueError:
        return None  # a file cut short is not a result
    if not isinstance(result, dict) or result.get("stamp") != _stamp(manifest, symbol, code):
        return None
    return result


def _one_stock(directory: str, symbol: str, period: str, code: str | None = None) -> str:
    """Run every key on one stock for one period and write its result file. A history the
    study leaves out, a key that raises and anything else that goes wrong are written into the
    file; nothing raises, so one stock never stops the others (a stock whose file cannot be
    written at all stays to run)."""

    began = time.monotonic()
    root = Path(directory)
    out: dict[str, Any] = {"symbol": symbol, "period": period, "trades": {}}
    try:
        manifest = _read(root / "manifest.json", None)
        out["stamp"] = _stamp(manifest, symbol, code or code_stamp())
        raw = (root / "raw" / f"{symbol}.json").read_bytes()
        if hashlib.sha256(raw).hexdigest() != manifest["files"][symbol].get("sha256"):
            raise study_module.Unreadable("the raw file is not the one the manifest lists")
        test = period == study_module.TEST
        frame, counts = study_module.bars_from_chart(
            json.loads(raw),
            today=date.fromisoformat(manifest["gathered_on"]),
            until=study_module.HELD_BACK_FROM if test else None,
            judged_from=None if test else study_module.HELD_BACK_FROM,
        )
        out["counts"] = counts
        settings = default_settings()
        out["parameters"] = parameters_stamp(settings)
        strategies = {key: study_module.strategy_for(key, settings) for key in study_module.KEYS}
        result = study_module.run_keys(frame, period, symbol=symbol, strategies=strategies)
        if result is None:
            out["no_run"] = True
        else:
            out.update(result)
    except study_module.Unreadable as exc:
        out["left_out"] = str(exc)
    except BaseException as exc:  # noqa: BLE001 - written down, never raised (a MemoryError too)
        out["failed"] = f"{type(exc).__name__}: {exc}"[:300]
    out["seconds"] = round(time.monotonic() - began, 1)
    with contextlib.suppress(Exception):
        if "stamp" in out:
            _write(root / period / f"{symbol}.json", out)
    return symbol


def _todo(
    directory: Path, period: str, group: str, manifest: dict[str, Any], code: str | None = None, retry_failed: bool = False
) -> list[str]:
    code = code or code_stamp()
    todo = []
    for symbol in GROUPS[group]():
        if symbol not in manifest["files"]:
            continue
        result = _current(directory, period, symbol, manifest, code)
        if result is None or (retry_failed and "failed" in result):
            todo.append(symbol)
    return todo


def _worker_died(directory: Path, symbol: str, period: str, code: str, manifest: dict[str, Any]) -> None:
    """A stock whose run kills its worker even when it runs alone: written down as failed."""

    out = {"symbol": symbol, "period": period, "stamp": _stamp(manifest, symbol, code), "trades": {},
           "failed": "its worker process died (run alone, twice)"}
    _write(directory / period / f"{symbol}.json", out)


def _batch(directory: Path, symbols: list[str], period: str, code: str, workers: int, deadline: float) -> tuple[int, list[str]]:
    """Run ``symbols`` in a pool until the deadline. Returns how many finished and the stocks
    that were running when a worker died (the pool cannot tell which one killed it)."""

    done = 0
    queue = list(symbols)
    with ProcessPoolExecutor(max_workers=workers) as pool:
        running: dict = {}
        while queue or running:
            while queue and len(running) < workers and time.monotonic() < deadline:
                symbol = queue.pop(0)
                running[pool.submit(_one_stock, str(directory), symbol, period, code)] = symbol
            if not running:
                break
            finished, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in finished:
                symbol = running.pop(future)
                try:
                    future.result()
                except BrokenProcessPool:
                    return done, [symbol, *running.values()]
                done += 1
    return done, []


def run(directory: Path, period: str, group: str, workers: int, budget: float, retry_failed: bool = False) -> int:
    manifest = _read(directory / "manifest.json", None)
    if manifest is None:
        print("nothing fetched yet")
        return 1
    code = code_stamp()  # once, here: the workers stamp their results with the code this run loaded
    began = time.monotonic()
    deadline = began + budget
    done = 0
    queue = _todo(directory, period, group, manifest, code, retry_failed)
    suspects: list[str] = []
    while queue and time.monotonic() < deadline:
        finished, died = _batch(directory, queue, period, code, workers, deadline)
        done += finished
        suspects.extend(died)
        queue = [symbol for symbol in _todo(directory, period, group, manifest, code, retry_failed=False)
                 if symbol not in suspects and symbol in queue]
        if not died:
            break
    for symbol in suspects:  # each alone, so a death names its stock
        if time.monotonic() >= deadline or _current(directory, period, symbol, manifest, code) is not None:
            continue
        _, died = _batch(directory, [symbol], period, code, 1, deadline)
        if died:
            _, died = _batch(directory, [symbol], period, code, 1, deadline)
            if died:
                _worker_died(directory, symbol, period, code, manifest)
        done += 1
    left = _todo(directory, period, group, manifest, code)
    print(f"{period} {group}: ran {done} stocks in {time.monotonic() - began:.0f}s, {len(left)} left to run")
    return 0


def _pool(
    directory: Path, period: str, group: str, manifest: dict[str, Any], code: str | None = None
) -> tuple[dict[str, list], dict[str, Any]]:
    """The period's trades by key over the group's stocks, and the notes the log needs."""

    code = code or code_stamp()
    trades: dict[str, list[dict[str, Any]]] = {key: [] for key in study_module.KEYS}
    note: dict[str, Any] = {
        "stocks_run": 0, "not_run_yet": [], "left_out": {}, "failed": {}, "no_run": [], "key_errors": {},
        "warnings": {}, "parameters": [], "widened": 0, "missing": 0, "bad_prints": 0, "volume_missing": 0, "bars": 0,
    }
    for symbol in GROUPS[group]():
        if symbol not in manifest["files"]:
            continue
        result = _current(directory, period, symbol, manifest, code)
        if result is None:
            note["not_run_yet"].append(symbol)
        elif "left_out" in result:
            note["left_out"][symbol] = result["left_out"]
        elif "failed" in result:
            note["failed"][symbol] = result["failed"]
        elif result.get("no_run"):
            note["no_run"].append(symbol)
        else:
            note["stocks_run"] += 1
            for name in ("widened", "missing", "bad_prints", "volume_missing", "bars"):
                note[name] += result["counts"].get(name, 0)
            if result["parameters"] not in note["parameters"]:
                note["parameters"].append(result["parameters"])
            for key, message in result["errors"].items():
                note["key_errors"].setdefault(key, {})[symbol] = message
            for key, count in result["warnings"].items():
                note["warnings"][key] = note["warnings"].get(key, 0) + count
            for key, rows in result["trades"].items():
                trades[key].extend(rows)
    return trades, note


def _fetch_finished(directory: Path, group: str, manifest: dict[str, Any]) -> bool:
    """Every stock of the group is fetched or was given up after its tries."""

    tries = _read(directory / "tries.json", {})
    return all(symbol in manifest["files"] or tries.get(symbol, 0) >= MAX_TRIES for symbol in GROUPS[group]())


def report(directory: Path, group: str, held_back: bool) -> int:
    manifest = _read(directory / "manifest.json", {"gathered_on": "", "files": {}})
    code = code_stamp()
    periods = [study_module.TEST, *([study_module.HELD_BACK] if held_back else [])]
    pooled: dict[str, dict[str, list[dict[str, Any]]]] = {}
    notes: dict[str, Any] = {"not_fetched": [symbol for symbol in GROUPS[group]() if symbol not in manifest["files"]]}
    for period in periods:
        pooled[period], notes[period] = _pool(directory, period, group, manifest, code)
    fingerprints = {fingerprint for period in periods for fingerprint in notes[period]["parameters"]}
    finished = {period: not notes[period]["not_run_yet"] for period in periods}
    complete = _fetch_finished(directory, group, manifest) and all(finished.values()) and len(fingerprints) <= 1
    if held_back and not finished[study_module.HELD_BACK]:
        # a held-back period still running is not read in pieces: its progress only
        note = notes[study_module.HELD_BACK]
        print(f"HELD BACK NOT FINISHED: {len(note['not_run_yet'])} stocks still to run; nothing of it is shown.")
        return 0
    judged = complete and group == JUDGED_GROUP
    figures = study_module.study(pooled[study_module.TEST], pooled.get(study_module.HELD_BACK), judged=judged)
    saved = {"group": group, "complete": complete, "code": code, "notes": notes, "study": figures}
    _write(directory / f"report_{group}{'_held_back' if held_back else ''}.json", saved)
    print(f"group {group} | complete {complete} | judged {judged} | rule {figures['rule']}")
    print("notes:", json.dumps(notes))
    for period in periods:
        print(f"\n{period.upper()}")
        for key in study_module.KEYS:
            f = figures["keys"][key][period]
            if not f["trades"]:
                print(f"  {key:36} no trades")
                continue
            line = (
                f"  {key:36} n {f['trades']:6d} stocks {f['stocks']:3d} quarters {f['quarters']:3d} mean {f['mean_r']:+.4f}R se {f['se_r']} "
                f"family range {f['r_range_family']} | excess {f['excess_r']:+.4f}R se {f['se_excess_r']} "
                f"family range {f['excess_r_range_family']} | gaining {f['share_gaining']} sessions {f['mean_sessions']} "
                f"financing {f['mean_financing_r']}R | largest {f['largest_r']}R smallest {f['smallest_r']}R warned {f['warned']}"
            )
            if f["warned"]:
                line += f" (without them mean {f['mean_r_without_warned']}R excess {f['excess_r_without_warned']}R)"
            if judged:
                line += f" | mark {f['mark']}" + (f" clearly_losing {f['clearly_losing']}" if period == study_module.TEST else "")
            print(line)
    if not complete:
        print("\nNOT COMPLETE: stocks are still to fetch or run, or were built with different settings; no mark is given.")
    elif not judged:
        print("\nThe bot's own stocks: shown with no mark and no pass.")
    else:
        print("\nmet the test-period mark:", figures["met_test_mark"], "| clearly losing:", figures["clearly_losing"])
        if held_back:
            print("passed keys:", figures["passed_keys"], "| candidate passed =", figures["passed"])
    if not held_back:
        print(f"\nsha256 of the saved report: {hashlib.sha256((directory / f'report_{group}.json').read_bytes()).hexdigest()}")
    return 0


def held_back_allowed(directory: Path, group: str, flag: bool) -> str | None:
    """Why the held-back period may not be run or read yet (None: it may). It needs the flag,
    a finished test-period report of the judged group by this code, that report's SHA-256 in
    OPS_LOG.md (so its figures were logged first), and for the bot's own stocks their own
    finished test-period report too."""

    if not flag:
        return "the held-back period is read only after the test-period figures are in OPS_LOG (--test-period-logged)"
    code = code_stamp()
    for name in dict.fromkeys([JUDGED_GROUP, group]):
        path = directory / f"report_{name}.json"
        try:
            saved = _read(path, None)
        except ValueError:
            saved = None
        if not isinstance(saved, dict) or not saved.get("complete") or saved.get("code") != code:
            return f"no finished test-period report by this code is saved for the group '{name}': run and report the test period first"
    digest = hashlib.sha256((directory / f"report_{JUDGED_GROUP}.json").read_bytes()).hexdigest()
    if not LOG.exists() or digest not in LOG.read_text():
        return f"the test-period report's SHA-256 ({digest}) is not in OPS_LOG.md: log its figures first"
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=["fetch", "run", "report"])
    parser.add_argument("--dir", required=True, type=Path)
    parser.add_argument("--period", choices=[study_module.TEST, study_module.HELD_BACK], default=study_module.TEST)
    parser.add_argument("--group", choices=sorted(GROUPS), default="outside")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--budget-seconds", type=float, default=3600.0)
    parser.add_argument("--retry-failed", action="store_true")
    parser.add_argument("--held-back", action="store_true")
    parser.add_argument("--test-period-logged", action="store_true")
    args = parser.parse_args()
    needs_log = (args.step == "run" and args.period == study_module.HELD_BACK) or (args.step == "report" and args.held_back)
    if needs_log:
        refusal = held_back_allowed(args.dir, args.group, args.test_period_logged)
        if refusal:
            print(refusal)
            return 2
    if args.step == "fetch":
        return fetch(args.dir)
    if args.step == "run":
        return run(args.dir, args.period, args.group, args.workers, args.budget_seconds, args.retry_failed)
    return report(args.dir, args.group, args.held_back)


if __name__ == "__main__":
    raise SystemExit(main())
