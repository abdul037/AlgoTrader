"""Run candidate 15 (roadmap stage 3; app/research/yen_fixing.py).

Research only, offline. The steps and guards of candidate 14's runner:

* ``fetch``: HistData's free one-minute USD/JPY files, one at a time with a pause (each page gives a form with its
  own token; robots.txt allows the pages), and a manifest of their SHA-256. A stopped fetch goes on where it was. It
  prints file names, row counts and first and last dates, never a price. A refusal ends it: no other way round;
* ``coverage``: from the saved files, the clock as read from their times and how many days of each period can be used.
  Saved and shown: counts, dates and hours only, no price, no trade;
* ``test``: refused unless the SHA-256 of the manifest and of the coverage are in OPS_LOG and the code is committed;
  opens no file of the held-back years; once; prints the saved report's SHA-256, which goes into OPS_LOG with the figures;
* ``held-back``: refused until that SHA-256 is in OPS_LOG, unless the files and the study's code are the ones the
  report was made with, and when the test years did not pass: they cannot change the answer then, and stay unread.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.research import yen_fixing as study_code  # noqa: E402

LOG = ROOT / "OPS_LOG.md"
MANIFEST, COVERAGE = "manifest.json", "coverage.json"
TEST_REPORT, HELD_BACK_REPORT = "report_test.json", "report_held_back.json"
READER = "python-minute-prices/1.0"  # says what it is; no name or address of anyone
SITE = "https://www.histdata.com"
PAGE = SITE + "/download-free-forex-historical-data/?/ascii/1-minute-bar-quotes/{market}/{part}"
PAUSE = 4.0  # seconds before every request
FIELDS = ("tk", "date", "datemonth", "platform", "timeframe", "fxpair")
PARTS = [str(year) for year in range(2010, 2026)] + [f"2026/{month}" for month in range(1, 12)]
HELD_BACK_FROM = study_code.PERIODS[study_code.HELD_BACK][0]
PRICES = ("open", "high", "low", "close")


class Stopped(RuntimeError):
    """The site did not give a file: said, and not tried in another way."""


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def code_state() -> dict[str, object]:
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=False)
    dirty = subprocess.run(["git", "status", "--porcelain", "app", "scripts"], cwd=ROOT, capture_output=True, text=True, check=False)
    return {"commit": head.stdout.strip(), "clean": head.returncode == 0 and dirty.returncode == 0 and not dirty.stdout.strip()}


def same_study_code(commit: str) -> bool:
    files = ["app/research/yen_fixing.py", "scripts/research_yen_fixing.py"]
    return subprocess.run(["git", "diff", "--quiet", commit, "HEAD", "--", *files], cwd=ROOT, check=False).returncode == 0


def file_name(part: str) -> str:
    year, _, month = part.partition("/")
    return f"{study_code.SYMBOL}_{year}{int(month):02d}.zip" if month else f"{study_code.SYMBOL}_{year}.zip"


def form_of(page: str, part: str) -> dict[str, str]:
    """The download form's fields, which must be for the file that was asked for."""

    found = re.search(r'<form id="file_down".*?</form>', page, re.S)
    fields = dict(re.findall(r'name="(\w+)"[^>]*?value="([^"]*)"', found.group(0))) if found else {}
    if set(FIELDS) - set(fields):
        raise Stopped(f"{part}: the page has no download form")
    year, _, month = part.partition("/")
    asked = {
        "fxpair": study_code.SYMBOL, "platform": "ASCII", "timeframe": "M1", "date": year,
        "datemonth": f"{year}{int(month):02d}" if month else year,
    }
    if any(fields[name].upper() != value for name, value in asked.items()):
        raise Stopped(f"{part}: the page's form is for another file")
    return {name: fields[name] for name in FIELDS}


def read_minutes(raw: bytes, name: str, *, before: str | None = None) -> pd.DataFrame:
    """A file's bars: the source's own time, open, high, low and close. ``before`` (YYYYMMDD): the lines from
    that day on are dropped as text, unread. An error never shows a line."""

    with zipfile.ZipFile(io.BytesIO(raw)) as packed:
        inside = [entry for entry in packed.namelist() if entry.lower().endswith(".csv")]
        if len(inside) != 1:
            raise ValueError(f"{name}: {len(inside)} price files in the archive, not one")
        text = packed.read(inside[0]).decode("ascii")
    if before is not None:
        text = "\n".join(line for line in text.splitlines() if line[:8] < before)
    if not text.strip():
        return pd.DataFrame({"stamp": pd.Series(dtype="datetime64[ns]"), **{c: pd.Series(dtype="float64") for c in PRICES}})
    try:
        frame = pd.read_csv(io.StringIO(text), sep=";", header=None, names=["stamp", *PRICES, "volume"], dtype={"stamp": str})
        frame["stamp"] = pd.to_datetime(frame["stamp"], format="%Y%m%d %H%M%S")
        return frame[["stamp", *PRICES]].astype(dict.fromkeys(PRICES, "float64"))
    except (ValueError, TypeError):
        raise ValueError(f"{name}: a line that cannot be read") from None


def _ask(url: str, *, form: dict[str, str] | None = None, referer: str | None = None) -> bytes:
    time.sleep(PAUSE)
    headers = {"User-Agent": READER, **({"Referer": referer} if referer else {})}
    body = urllib.parse.urlencode(form).encode() if form else None
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=body, headers=headers), timeout=180) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        raise Stopped(f"the site answered {error.code}") from None
    except (urllib.error.URLError, TimeoutError) as error:
        raise Stopped(f"no answer from the site ({type(error).__name__})") from None


def fetch(directory: Path, ask: Callable[..., bytes] = _ask) -> int:
    if (directory / MANIFEST).exists():
        print(f"refused: {MANIFEST} exists; the prices are fetched once")
        return 6
    directory.mkdir(parents=True, exist_ok=True)
    manifest = {}
    for part in PARTS:
        name = file_name(part)
        path = directory / name
        try:
            if not path.exists():
                page = PAGE.format(market=study_code.SYMBOL.lower(), part=part)
                form = form_of(ask(page).decode("utf-8", "replace"), part)
                raw = ask(f"{SITE}/get.php", form=form, referer=page)
                if not raw.startswith(b"PK"):
                    raise Stopped(f"{name}: the answer is not a zip file ({len(raw)} bytes)")
                path.write_bytes(raw)
            stamps = read_minutes(path.read_bytes(), name)["stamp"]
        except (Stopped, ValueError, zipfile.BadZipFile) as error:
            print(f"stopped at {name}: {error}; no manifest written")
            return 5
        manifest[name] = {
            "rows": len(stamps), "first": str(stamps.min().date()) if len(stamps) else None,
            "last": str(stamps.max().date()) if len(stamps) else None, "sha256": _sha(path),
        }
        print(name, manifest[name]["rows"], manifest[name]["first"], manifest[name]["last"], flush=True)
    (directory / MANIFEST).write_text(json.dumps(manifest, indent=1, sort_keys=True))
    print(f"manifest sha256 {_sha(directory / MANIFEST)}")
    return 0


def _bars(directory: Path, *, held_back: bool) -> pd.DataFrame:
    """The bars. Without ``held_back`` no file of a held-back year is opened, and a line of those years in the
    last test file is dropped unread."""

    manifest = json.loads((directory / MANIFEST).read_text())
    frames = []
    for part in PARTS:
        if not held_back and int(part[:4]) >= HELD_BACK_FROM.year:
            continue
        name = file_name(part)
        if _sha(directory / name) != manifest[name]["sha256"]:
            raise ValueError(f"{name} is not the file in the manifest")
        frame = read_minutes((directory / name).read_bytes(), name, before=None if held_back else HELD_BACK_FROM.strftime("%Y%m%d"))
        if len(frame):
            frames.append(frame)
    return pd.concat(frames, ignore_index=True)


def show_coverage(directory: Path) -> int:
    if (directory / COVERAGE).exists():
        print(f"refused: {COVERAGE} exists; the days are counted once")
        return 14
    bars, result = _bars(directory, held_back=True), {}
    for period in study_code.PERIODS:
        listed, source = study_code.prepare(bars, period)
        result[period] = study_code.coverage(listed)
        result |= source
    result["prices_sha256"] = _sha(directory / MANIFEST)
    (directory / COVERAGE).write_text(json.dumps(result, indent=1, sort_keys=True))
    print(json.dumps(result, indent=1, sort_keys=True))
    print(f"coverage sha256 {_sha(directory / COVERAGE)}")
    return 0


def _save(directory: Path, name: str, result: dict) -> None:
    path = directory / name
    path.write_text(json.dumps(result, indent=1, sort_keys=True))
    print(json.dumps({key: value for key, value in result.items() if key != "every_trade"}, indent=1))
    print(f"sha256 of the saved report: {_sha(path)}")


def run_test(directory: Path) -> int:
    if (directory / TEST_REPORT).exists():
        print(f"refused: {TEST_REPORT} exists; the test years are run once")
        return 4
    result = study_code.study(_bars(directory, held_back=False), study_code.TEST)
    if result["no_test"]:
        print("refused: too many payment days without prices, so by the written rule there is no test; no trade was worked out")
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
    if not test["passed"]:
        print("refused: the test years did not pass, so the held-back ones cannot change the answer and stay unread")
        return 3
    if not json.loads((directory / COVERAGE).read_text())[study_code.HELD_BACK]["enough_days"]:
        print("refused: too many payment days without prices in the held-back years, so by the written rule there is no test")
        return 13
    again = json.loads(json.dumps(study_code.study(_bars(directory, held_back=False), study_code.TEST)))
    if any(again[key] != test[key] for key in ("passed", "mark", "result", "every_trade")):
        print("refused: the test years' figures differ from the logged report")
        return 11
    result = study_code.study(_bars(directory, held_back=True), study_code.HELD_BACK)
    result["passed_both"] = bool(result["passed"] and test["passed"])
    result |= {"computed_at": datetime.now(UTC).isoformat(), "prices_sha256": test["prices_sha256"], "code": code_state()}
    _save(directory, HELD_BACK_REPORT, result)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=["fetch", "coverage", "test", "held-back"])
    parser.add_argument("--dir", required=True, type=Path)
    args = parser.parse_args()
    if args.step == "fetch":
        return fetch(args.dir)
    if not (args.dir / MANIFEST).exists():
        print(f"refused: no {MANIFEST}; fetch first")
        return 12
    if args.step == "coverage":
        return show_coverage(args.dir)
    if not code_state()["clean"]:
        print("refused: the study's code has changes not committed")
        return 8
    for name in (MANIFEST, COVERAGE):
        if not (args.dir / name).exists() or _sha(args.dir / name) not in LOG.read_text():
            print(f"refused: the SHA-256 of {name} is not in OPS_LOG.md; log it in full first")
            return 9
    return run_test(args.dir) if args.step == "test" else run_held_back(args.dir)


if __name__ == "__main__":
    raise SystemExit(main())
