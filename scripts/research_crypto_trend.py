"""Run candidate 16 (app/research/crypto_trend.py). Research only, offline after the fetch.

``test`` fetches the files up to the end of the test years, never later, and saves the report; its
SHA-256 goes into OPS_LOG with the figures. ``held-back`` fetches the rest and runs once, only if
that report passed and its SHA-256 is in OPS_LOG. No price is printed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.research import binance_daily, crypto_trend  # noqa: E402

FIRST = "2017-08"
LAST = {"test": "2023-11", "held_back": "2026-11"}


def _report(part: str, directory: Path) -> dict:
    prices = {}
    for coin in crypto_trend.COINS:
        print(coin, "files fetched:", binance_daily.download(coin, FIRST, LAST[part], directory / "files"))
        prices[coin] = binance_daily.load(coin, FIRST, LAST[part], directory / "files", gaps=True)
        print(coin, "bars:", len(prices[coin]), "first", prices[coin].index[0], "last", prices[coin].index[-1])
    files = {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in sorted((directory / "files").iterdir())}
    return {
        "judged": crypto_trend.study(prices, part),
        "a_day_later": crypto_trend.study(prices, part, delay=2),
        "cost_1_5_a_side": crypto_trend.study(prices, part, cost=0.016),
        "code": hashlib.sha256(Path(crypto_trend.__file__).read_bytes()).hexdigest(),
        "files": files,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("step", choices=["test", "held-back"])
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    if args.directory.resolve().is_relative_to(ROOT):
        raise SystemExit("keep the price files outside the repository")
    part = args.step.replace("-", "_")
    target = args.directory / f"report_{part}.json"
    if target.exists():
        raise SystemExit(f"{target.name} is there already: each part is read once")
    if part == "held_back":
        body = (args.directory / "report_test.json").read_bytes()
        earlier = json.loads(body)
        if not earlier["judged"]["passed"]:
            raise SystemExit("the test years did not pass: the held-back years stay closed")
        if hashlib.sha256(body).hexdigest() not in (ROOT / "OPS_LOG.md").read_text():
            raise SystemExit("log the test report's SHA-256 first")
        if earlier["code"] != hashlib.sha256(Path(crypto_trend.__file__).read_bytes()).hexdigest():
            raise SystemExit("the study's code changed after the test")
    report = _report(part, args.directory)
    target.write_text(json.dumps(report, indent=1))
    print(json.dumps({k: v for k, v in report.items() if k != "files"}, indent=1))
    print("report SHA-256", hashlib.sha256(target.read_bytes()).hexdigest())


if __name__ == "__main__":
    main()
