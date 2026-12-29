"""Candidate 16 on made-up prices only."""

import json
import random
from datetime import date, timedelta

import pandas as pd
import pytest

from app.research import binance_daily
from app.research import crypto_trend as ct
from scripts import research_crypto_trend as runner

START = date(2017, 8, 17)


def _table(closes, start=START):
    """Each day opens at the last close; the day's range is its open and close."""

    opens = [closes[0], *closes[:-1]]
    rows = {"open": opens, "high": [max(a, b) for a, b in zip(opens, closes, strict=True)],
            "low": [min(a, b) for a, b in zip(opens, closes, strict=True)], "close": closes}
    return pd.DataFrame(rows, index=[start + timedelta(days=n) for n in range(len(closes))])


def _walk(seed, drift=0.0, runs=0, days=2297):
    """A random walk with 4% daily swings; ``runs`` > 0 plants trends of that many days, up and down."""

    rng, price, closes = random.Random(seed), 100.0, []
    for n in range(days):
        sway = 0.012 * (1 if n // runs % 2 else -1) if runs else 0.0
        price *= 1 + max(-0.5, rng.gauss(drift + sway, 0.02 if runs else 0.04))
        closes.append(price)
    return _table(closes)


@pytest.fixture
def small(monkeypatch):
    monkeypatch.setattr(ct, "ENTRY_DAYS", 4)
    monkeypatch.setattr(ct, "EXIT_DAYS", 2)
    monkeypatch.setitem(ct.PARTS, "test", (date(2020, 1, 5), date(2020, 1, 16)))


def test_a_long_a_reversal_and_a_trade_open_at_the_end_by_hand(small):
    # closes from 1 January; the part starts on the 5th, decisions fill at the next open (the last close)
    closes = [100, 100, 100, 100, 100, 110, 120, 130, 90, 80, 85, 86, 87, 95, 96, 100]
    run = ct.run_coin(_table([float(c) for c in closes], date(2020, 1, 1)), "test")
    #        5th 6th  7th 8th 9th 10th 11th 12th 13th 14th 15th 16th
    # the 6th closes above 4 closes: long from the 7th (110). The 9th closes at 90, under both channels: short from the 10th (90).
    # The 12th (86) is above the last two closes (80, 85): flat from the 13th. The 14th (95) is above four closes: long from the 15th (95).
    assert run["side"] == [0, 0, 1, 1, 1, -1, -1, -1, 0, 0, 1, 1]
    long, short, late = run["trades"]
    assert long["result"] == pytest.approx(90 / 110 - 1 - 0.022)
    assert short["result"] == pytest.approx(-(86 / 90 - 1) - 0.022 - 3 * 0.115 / 365)
    assert (late["day"], late["nights"], late["result"]) == ("2020-01-15", 2, pytest.approx(100 / 95 - 1 - 0.022))
    assert long["against"] == pytest.approx(1 - 90 / 110)
    assert run["daily"][5] == pytest.approx(-(80 / 90 - 1) - 0.022 - 0.115 / 365)  # both fills fall on the 10th
    assert run["daily"][-1] == pytest.approx(100 / 96 - 1 - 0.011)
    assert run["daily"][:2] == [0.0, 0.0]


def test_a_day_later_moves_the_fills_not_the_decisions(small):
    closes = [100.0] * 5 + [110.0, 120.0, 130.0, 90.0, 80.0, 85.0, 86.0, 87.0, 95.0, 96.0, 100.0]
    late = ct.run_coin(_table(closes, date(2020, 1, 1)), "test", delay=2)
    assert late["side"] == [0, 0, 0, 1, 1, 1, -1, -1, -1, 0, 0, 1]


def test_twice_the_size_loses_all_once_a_day_goes_half_way_against_it():
    lost = ct._trade(-1, 100.0, 90.0, [151.0], [90.0], 1, START, ct.COST)
    kept = ct._trade(1, 100.0, 110.0, [111.0], [60.0], 10, START, ct.COST)
    assert lost["at_2x"] == -1.0 and lost["result"] > 0
    assert kept["at_2x"] == pytest.approx(2 * (0.1 - 0.022 - 10 * 0.115 / 365))
    assert kept["result"] == pytest.approx(0.1 - 0.022)  # no night fee for a long at 1x


def test_a_later_price_changes_no_earlier_decision_or_result():
    table = _walk(1)
    changed = table.copy()
    changed.iloc[1000:] *= 3.0
    a, b = ct.run_coin(table, "test"), ct.run_coin(changed, "test")
    cut = 1000 - (len(table) - len(a["days"]))
    assert a["side"][:cut] == b["side"][:cut] and a["daily"][: cut - 1] == b["daily"][: cut - 1]


def test_quarters_begin_in_december_and_there_are_24_and_12():
    days = [d.date() for d in pd.date_range(*ct.PARTS["test"])]
    held = [d.date() for d in pd.date_range(*ct.PARTS["held_back"])]
    assert ct.quarter(date(2017, 12, 1)) == ct.quarter(date(2018, 2, 28)) != ct.quarter(date(2018, 3, 1))
    assert (len(ct.by_quarter(days, [1.0] * len(days))), len(ct.by_quarter(held, [1.0] * len(held)))) == (24, 12)


def test_the_lead_takes_away_what_holding_the_average_side_would_have_made():
    prices = {"BTCUSDT": _walk(3, 0.002), "ETHUSDT": _walk(4, 0.002)}
    out = ct.study(prices, "test")
    runs = [ct.run_coin(prices[c], "test") for c in ct.COINS]
    lead = sum(sum(r["daily"]) - sum(r["side"]) / len(r["side"]) * sum(r["moves"]) for r in runs) / 2
    assert 24 * out["lead"]["mean"] == pytest.approx(lead)


def test_markets_without_trends_fail_and_a_strong_planted_trend_passes():
    passed = [ct.study({"BTCUSDT": _walk(s, d), "ETHUSDT": _walk(s + 500, d)}, "test")["passed"]
              for d in (0.0, 0.0015) for s in range(20)]
    assert not any(passed)
    # trends of 70 days: over 30 a coin fit in the part
    out = ct.study({"BTCUSDT": _walk(7, runs=70), "ETHUSDT": _walk(8, runs=70)}, "test")
    assert out["passed"], out["checks"]


def test_too_many_missing_days_or_different_days_are_refused():
    table = _walk(5)
    with pytest.raises(ValueError, match="missing"):
        ct.run_coin(table.drop(table.index[500:530]), "test")
    with pytest.raises(ValueError, match="same days"):
        ct.study({"BTCUSDT": table, "ETHUSDT": _walk(6).drop(table.index[500])}, "test")


def test_held_back_files_open_only_after_a_logged_pass(tmp_path, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a file was asked for")

    monkeypatch.setattr(binance_daily, "download", refuse)
    monkeypatch.setattr("sys.argv", ["x", "held-back", str(tmp_path)])
    report = tmp_path / "report_test.json"
    report.write_text(json.dumps({"judged": {"passed": False}, "code": "x"}))
    with pytest.raises(SystemExit, match="did not pass"):
        runner.main()
    report.write_text(json.dumps({"judged": {"passed": True}, "code": "x"}))
    with pytest.raises(SystemExit, match="SHA-256 first"):
        runner.main()
    assert runner.LAST["test"] == "2023-11"
