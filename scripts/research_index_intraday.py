"""Run candidate 14 (roadmap stage 3; app/research/index_intraday.py).

Research only, offline. The steps and guards of candidates 10 and 11's runner. The prices are SPY's and QQQ's
minutes, one CSV a month and fund (``SPY_2016-01.csv``), saved by hand from the bot's private page
(app/research/minute_prices.py on claude/wip-minute-prices): nothing is fetched here.

* ``coverage``: with all 262 files there, writes the manifest of their SHA-256 (once; later runs check it), then
  shows the rows, the days and the skipped days with their reason in each period, the times in the test years that
  hold a price far from the minutes beside it, and the busiest half hours of the day in summer and in winter (09:30 and 15:30 when the minutes are New York's). No price, no trade;
* ``test``: refused unless the manifest's SHA-256 is in OPS_LOG and the code is committed; reads no line of
  the held-back years; works out no trade of a fund with more than 5% of its days skipped; once; prints the
  saved report's SHA-256, which goes into OPS_LOG with the figures;
* ``held-back``: refused until that SHA-256 is in OPS_LOG, unless the files and the study's code are the ones
  the report was made with, and when no try passed its test years: they cannot change the answer then, and
  stay unread for a later idea.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.research import index_intraday as study_code  # noqa: E402

LOG = ROOT / "OPS_LOG.md"
MANIFEST = "manifest.json"
TEST_REPORT = "report_test.json"
HELD_BACK_REPORT = "report_held_back.json"
COLUMNS = ("minute", "open", "high", "low", "close", "volume", "vwap")
MONTHS = [f"{year}-{month:02d}" for year in range(2016, 2027) for month in range(1, 13) if (year, month) < (2026, 12)]
HELD_BACK_MONTH = study_code.HELD_BACK_FROM.strftime("%Y-%m")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def code_state() -> dict[str, object]:
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=False)
    dirty = subprocess.run(["git", "status", "--porcelain", "app", "scripts"], cwd=ROOT, capture_output=True, text=True, check=False)
    return {"commit": head.stdout.strip(), "clean": head.returncode == 0 and dirty.returncode == 0 and not dirty.stdout.strip()}


def same_study_code(commit: str) -> bool:
    diff = subprocess.run(["git", "diff", "--quiet", commit, "HEAD", "--", "app", "scripts/research_index_intraday.py"], cwd=ROOT, check=False)
    return diff.returncode == 0


def file_name(symbol: str, month: str) -> str:
    return f"{symbol}_{month}.csv"


def read_minutes(raw: bytes, name: str) -> pd.DataFrame:
    """A file's bars, all of them of the month in its name and of the regular session. An error never shows a
    line."""

    def refuse(why: str) -> ValueError:
        return ValueError(f"{name}: {why}")

    month = name.rpartition("_")[2].removesuffix(".csv")
    first, _, rest = raw.partition(b"\n")
    if first.strip() != ",".join(COLUMNS).encode():
        raise refuse("the first line is not the page's")  # an error answer saved as a file, for one
    if not rest.strip():
        raise refuse("no minute")
    try:
        frame = pd.read_csv(io.BytesIO(raw), dtype={"minute": str})
        frame["stamp"] = pd.to_datetime(frame["minute"], format="%Y-%m-%d %H:%M")
        frame = frame[["stamp", *study_code.FIGURES]].astype(dict.fromkeys(study_code.FIGURES, "float64"))
    except (ValueError, TypeError):
        raise refuse("a line that cannot be read") from None
    minute = frame["stamp"].dt.hour * 60 + frame["stamp"].dt.minute - 570
    if frame["stamp"].isna().any() or (frame["stamp"].dt.strftime("%Y-%m") != month).any():
        raise refuse("a minute of another month")
    if ((minute < 0) | (minute >= study_code.MINUTES)).any():
        raise refuse("a minute outside the session")
    return frame


def write_manifest(directory: Path) -> int:
    """The SHA-256, rows and days of every file, once all are there and can be read."""

    names = [file_name(symbol, month) for symbol in study_code.MARKETS.values() for month in MONTHS]
    missing = [name for name in names if not (directory / name).exists()]
    if missing:
        print(f"refused: {len(missing)} of {len(names)} files are not there, the first {missing[0]}; no manifest written")
        return 6
    manifest: dict[str, dict[str, object]] = {}
    seen: dict[str, str] = {}
    for name in names:
        try:
            stamps = read_minutes((directory / name).read_bytes(), name)["stamp"]
        except ValueError as error:
            print(f"refused: {error}; no manifest written")
            return 5
        sha = _sha(directory / name)
        if sha in seen:
            print(f"refused: {name} is the same file as {seen[sha]}; no manifest written")
            return 5
        seen[sha] = name
        manifest[name] = {"rows": len(stamps), "days": int(stamps.dt.date.nunique()), "sha256": sha}
    (directory / MANIFEST).write_text(json.dumps(manifest, indent=1, sort_keys=True))
    return 0


def _bars(directory: Path, *, held_back: bool) -> dict[str, pd.DataFrame]:
    """Each fund's bars. Without ``held_back`` no file of a held-back month is opened."""

    manifest = json.loads((directory / MANIFEST).read_text())
    out = {}
    for market, symbol in study_code.MARKETS.items():
        frames = []
        for name in (file_name(symbol, month) for month in MONTHS if held_back or month < HELD_BACK_MONTH):
            raw = (directory / name).read_bytes()
            if hashlib.sha256(raw).hexdigest() != manifest[name]["sha256"]:
                raise ValueError(f"{name} is not the file in the manifest")
            frames.append(read_minutes(raw, name))
        out[market] = pd.concat(frames, ignore_index=True)
    return out


def busiest(bars: pd.DataFrame) -> dict[str, list[str]]:
    """The two half hours with most of the day's volume (the middle day's share) in each year's winter and summer:
    the first and the last when the minutes are New York's. An hour's fault would move them."""

    stamps = bars["stamp"]
    half = (stamps.dt.hour * 60 + stamps.dt.minute - 570) // 30
    by_day = bars.groupby([stamps.dt.date, half])["volume"].sum().unstack(fill_value=0.0)
    share = by_day.div(by_day.sum(axis=1), axis=0)
    noons = pd.to_datetime(pd.Series(share.index)) + pd.Timedelta(12, "h")
    summer = noons.dt.tz_localize("America/New_York").map(lambda noon: bool(noon.dst()))
    names = [f"{noon.year} {'summer' if warm else 'winter'}" for noon, warm in zip(noons, summer, strict=True)]
    middle = share.groupby(np.array(names)).median()
    return {name: [study_code.clock(30 * int(at)) for at in row.sort_values(ascending=False).index[:2]] for name, row in middle.iterrows()}


def show_coverage(directory: Path) -> int:
    if not (directory / MANIFEST).exists() and (refused := write_manifest(directory)):
        return refused
    for market, frame in _bars(directory, held_back=True).items():
        listed, counts = study_code.prepare(frame, study_code.HELD_BACK_END, trade=False)
        print(market, "bars that count as missing, both periods:", json.dumps(counts))
        for period in (study_code.TEST, study_code.HELD_BACK):
            days = study_code.in_period(listed, period)
            inside = frame["stamp"] < pd.Timestamp(study_code.HELD_BACK_FROM)
            rows = int((inside if period == study_code.TEST else ~inside).sum())
            print(market, period, json.dumps({"rows": rows, **study_code.coverage(days)}))
            print(market, period, "skipped:", json.dumps(study_code.skipped(days)))
            if period == study_code.TEST:  # the held-back ones come with their own report
                far = study_code.far_prices(days)
                print(market, period, f"far from the minutes beside them, {sum(map(len, far.values()))} minutes:", json.dumps(far))
        print(market, "mornings far from the close before:", json.dumps(study_code.far_mornings(listed)))
        print(market, "busiest half hours:", json.dumps(busiest(frame)))
    print(f"manifest sha256 {_sha(directory / MANIFEST)}")
    return 0


def _save(directory: Path, name: str, result: dict) -> None:
    path = directory / name
    path.write_text(json.dumps(result, indent=1, sort_keys=True))
    brief = {**result, "markets": {m: {k: v for k, v in r.items() if k != "every_trade"} for m, r in result["markets"].items()}}
    print(json.dumps(brief, indent=1))
    print(f"sha256 of the saved report: {_sha(path)}")


def per_risk(report: dict) -> dict[str, float | None]:
    return {name: entry["per_risk_exact"] for market in report["markets"].values() for name, entry in market["tries"].items()}


def run_test(directory: Path) -> int:
    if (directory / TEST_REPORT).exists():
        print(f"refused: {TEST_REPORT} exists; the test years are run once")
        return 4
    result = study_code.study(_bars(directory, held_back=False), study_code.TEST)
    if all(report["no_test"] for report in result["markets"].values()):
        print("refused: too many days skipped in both funds, so by the written rule there is no test; no trade was worked out")
        return 13
    result |= {"computed_at": datetime.now(UTC).isoformat(), "prices_sha256": _sha(directory / MANIFEST), "code": code_state()}
    _save(directory, TEST_REPORT, result)
    return 0


def run_held_back(directory: Path) -> int:
    if (directory / HELD_BACK_REPORT).exists():
        print(f"refused: {HELD_BACK_REPORT} exists; the held-back years are read once")
        return 7
    saved = directory / TEST_REPORT
    if not saved.exists() or _sha(saved) not in LOG.read_text():
        print("refused: the test report's SHA-256 is not in OPS_LOG.md; log its figures first")
        return 2
    test = json.loads(saved.read_text())
    if test["prices_sha256"] != _sha(directory / MANIFEST):
        print("refused: the files are not the ones the test report was made from")
        return 5
    if not same_study_code(str(test["code"]["commit"])):
        print("refused: the study's code is not the code the test report was made by")
        return 10
    if not any(test["passed"].values()):
        print("refused: no try passed its test years, so the held-back ones cannot change the answer and stay unread")
        return 3
    again = study_code.study(_bars(directory, held_back=False), study_code.TEST)
    if any(json.loads(json.dumps(again[key])) != test[key] for key in ("passed", "markets")):
        print("refused: the test years' figures differ from the logged report")
        return 11
    result = study_code.study(_bars(directory, held_back=True), study_code.HELD_BACK, test_per_risk=per_risk(test))
    result["passed_both"] = {name: bool(ok and test["passed"][name]) for name, ok in result["passed"].items()}
    result |= {"computed_at": datetime.now(UTC).isoformat(), "prices_sha256": test["prices_sha256"], "code": code_state()}
    _save(directory, HELD_BACK_REPORT, result)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=["coverage", "test", "held-back"])
    parser.add_argument("--dir", required=True, type=Path)
    args = parser.parse_args()
    if args.step == "coverage":
        return show_coverage(args.dir)
    if not (args.dir / MANIFEST).exists():
        print(f"refused: no {MANIFEST}; run coverage first")
        return 12
    if not code_state()["clean"]:
        print("refused: the study's code has changes not committed")
        return 8
    if _sha(args.dir / MANIFEST) not in LOG.read_text():
        print("refused: the manifest's SHA-256 is not in OPS_LOG.md; log it in full first")
        return 9
    return run_test(args.dir) if args.step == "test" else run_held_back(args.dir)


if __name__ == "__main__":
    raise SystemExit(main())
