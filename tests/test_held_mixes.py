"""Candidates 10 and 11 (roadmap stage 3; app/research/held_mixes.py). Made-up prices only: by
hand for the purchase, the bands and the fourth part of the mark, and whole runs against a plain
re-computation written separately here."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

import scripts.research_held_mixes as runner
from app.research import held_mixes, vol_managed
from app.research.held_mixes import (
    CANDIDATES,
    FUNDS,
    LOW_VOLATILITY,
    PERMANENT,
    excess_per_risk,
    out_of_band,
    set_to_weights,
    simulate,
    study,
)
from app.research.yahoo_chart import check_dividends, frame_from_chart
from app.utils import market_calendar
from tests.test_fund_trend import _frame

NOW = datetime(2026, 12, 26, 21, 0, tzinfo=UTC)
TEN, ELEVEN = CANDIDATES
RATE = 0.0005


def _days(start: str, end: str) -> pd.DatetimeIndex:
    shut = vol_managed.CLOSED_AT_SHORT_NOTICE
    return pd.DatetimeIndex(
        [d for d in pd.bdate_range(start, end) if market_calendar.is_session_day(d.date()) and d.date() not in shut]
    )


def _closes(seed: int = 3, start: str = "2015-01-02", end: str = "2026-12-24") -> pd.DataFrame:
    days, rng = _days(start, end), np.random.default_rng(seed)
    sizes = {"SPY": (0.0004, 0.011), "TLT": (0.0001, 0.009), "GLD": (0.0003, 0.010), "SHY": (0.00008, 0.0006), "USMV": (0.0004, 0.008)}
    return pd.DataFrame({f: 100.0 * np.exp(np.cumsum(rng.normal(*sizes[f], len(days)))) for f in FUNDS}, index=days)


def _daily(closes: pd.DataFrame) -> dict[str, pd.DataFrame]:
    return {fund: _frame(closes[fund]) for fund in FUNDS}


def test_the_rules_are_the_ones_written_down_before_the_prices() -> None:
    assert PERMANENT == {"SPY": 0.25, "TLT": 0.25, "GLD": 0.25, "SHY": 0.25} and LOW_VOLATILITY == {"USMV": 1.0}
    assert (held_mixes.BAND_LOW, held_mixes.BAND_HIGH) == (0.15, 0.35)
    assert CANDIDATES[TEN]["shown"] == {"SPY": 0.25, "TLT": 0.25, "SHY": 0.50}
    assert CANDIDATES[ELEVEN]["shown"] == {"SHY": 1.0} and not CANDIDATES[ELEVEN]["banded"]
    assert held_mixes.HELD_BACK_FROM == (2023, 12)
    assert held_mixes.funds_of(TEN) == ("SPY", "TLT", "GLD", "SHY") and held_mixes.funds_of(ELEVEN) == ("SPY", "SHY", "USMV")


def test_the_purchase_and_a_reset_pay_their_costs_and_add_up() -> None:
    parts, trades = set_to_weights(dict.fromkeys(PERMANENT, 0.0), PERMANENT, 10_000.0)
    assert len(trades) == 4 and all(side == "buy" for _, side, _, _ in trades)
    # 4 fees and 5 basis points of what is bought: the rest is held.
    assert sum(parts.values()) == pytest.approx((10_000.0 - 4.0) / (1.0 + RATE), abs=1e-6)
    worth = {"SPY": 4_000.0, "TLT": 1_000.0, "GLD": 2_500.0, "SHY": 2_500.0}
    parts, trades = set_to_weights(worth, PERMANENT, 0.0)
    assert len({round(value, 8) for value in parts.values()}) == 1
    costs = sum(cost for *_, cost in trades)
    assert sum(parts.values()) + costs == pytest.approx(10_000.0, abs=1e-6)
    sold = sum(value for _, side, value, _ in trades if side == "sell")
    bought = sum(value for _, side, value, _ in trades if side == "buy")
    assert sold == pytest.approx(bought + costs, abs=1e-6)  # the sales pay for everything


def test_the_band_is_fifteen_to_thirty_five_percent() -> None:
    def worth(spy: float) -> dict[str, float]:
        return {"SPY": spy, **dict.fromkeys(("TLT", "GLD", "SHY"), (100.0 - spy) / 3.0)}

    assert not out_of_band(worth(34.9), PERMANENT) and out_of_band(worth(35.1), PERMANENT)
    assert not out_of_band(worth(15.1), PERMANENT) and out_of_band(worth(14.9), PERMANENT)


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_whole_runs_match_a_plain_recomputation(seed) -> None:
    closes = _closes(seed)
    closes["GLD"] *= np.linspace(1.0, 4.0, len(closes))  # gold runs away, so the band is broken
    run = simulate(closes[list(held_mixes.funds_of(TEN))], NOW, TEN)
    days, ends = list(closes.index), run["ends"]
    fund_value, units, resets = [10_000.0], None, 0
    due = ends[0]
    for place, day in enumerate(days):
        if place and days[place - 1] == due:
            total = 10_000.0 if units is None else sum(units[f] * closes.at[day, f] for f in PERMANENT)
            old = {f: 0.0 if units is None else units[f] * closes.at[day, f] for f in PERMANENT}
            low, high = 0.0, total
            for _ in range(200):  # halving instead of the module's repetition
                each = (low + high) / 2.0
                spent = 4 * each + sum(1.0 + RATE * abs(each - old[f]) for f in PERMANENT)
                low, high = (each, high) if spent < total else (low, each)
            units = {f: low / closes.at[day, f] for f in PERMANENT}
            resets += 1
            due = None
        if day in ends[1:]:
            worth = {f: units[f] * closes.at[day, f] for f in PERMANENT}
            fund_value.append(sum(worth.values()))
            shares = [value / fund_value[-1] for value in worth.values()]
            if day != ends[-1] and (min(shares) < 0.15 or max(shares) > 0.35):
                due = day
    assert run["strategy"] == pytest.approx(fund_value, rel=1e-9)
    assert resets > 1 and len({trade[0] for trade in run["trades"]}) == resets


def test_the_low_volatility_fund_and_spy_are_bought_once_the_session_after_the_first_month_end() -> None:
    closes = _closes()
    run = simulate(closes[list(held_mixes.funds_of(ELEVEN))], NOW, ELEVEN)
    first = run["ends"][0]
    day = closes.index[list(closes.index).index(first) + 1]
    assert first == pd.Timestamp("2015-01-30") and [(t[0], t[1], t[2]) for t in run["trades"]] == [(day, "USMV", "buy")]
    for name, fund in (("strategy", "USMV"), ("benchmark", "SPY"), ("basket", "SHY")):
        units = (10_000.0 - 1.0) / (1.0 + RATE) / closes.at[day, fund]
        assert run[name][1:] == pytest.approx([units * closes.at[end, fund] for end in run["ends"][1:]], rel=1e-9)
    assert run["ends"][-1] == pd.Timestamp("2026-11-30")  # December is not complete


def test_no_price_after_a_month_end_changes_what_came_before() -> None:
    closes = _closes()
    funds = list(held_mixes.funds_of(TEN))
    base = simulate(closes[funds], NOW, TEN)
    moved = closes.copy()
    cut = pd.Timestamp("2021-06-30")
    moved.loc[moved.index > cut] *= np.random.default_rng(9).uniform(0.5, 2.0, (int((moved.index > cut).sum()), len(FUNDS)))
    other = simulate(moved[funds], NOW, TEN)
    place = base["ends"].index(cut)
    assert other["strategy"][: place + 1] == base["strategy"][: place + 1]
    assert other["strategy"][place + 1 :] != base["strategy"][place + 1 :]


def test_the_fourth_part_takes_the_interest_out() -> None:
    """A fund that only earns interest meets the old three parts and fails the fourth."""

    cash = [100.0 * 1.003**i for i in range(13)]
    values = [cash[0]] + [value * 1.01 if i % 2 else value for i, value in enumerate(cash[1:])]
    gaps = [values[i] / values[i - 1] - cash[i] / cash[i - 1] for i in range(1, 13)]
    assert excess_per_risk(values, cash) == pytest.approx(np.mean(gaps) / np.std(gaps, ddof=1))
    assert excess_per_risk(cash, cash) is None  # nothing above cash, and no spread
    closes = _closes()
    closes["USMV"] = closes["SHY"] * (1.0 + 1e-6 * np.arange(len(closes)) % 2e-6)
    mark = study(_daily(closes), now=NOW)["candidates"][ELEVEN]["test"]["mark"]
    assert mark["return_positive"] and mark["per_risk_above_benchmark"] and mark["worst_fall_smaller"]
    assert not mark["excess_per_risk_above_benchmark"] and not mark["passed"]


def test_the_held_back_period_is_hidden_until_asked_and_both_must_pass() -> None:
    daily = _daily(_closes())
    shown, full = study(daily, now=NOW), study(daily, now=NOW, include_held_back=True)
    for name in CANDIDATES:
        assert shown["candidates"][name]["held_back"] == {"hidden": True, "from": "2023-12", "to": "2026-11"}
        assert "passed" not in shown["candidates"][name]
        entry = full["candidates"][name]
        assert entry["test"] == shown["candidates"][name]["test"] and entry["test"]["to"] == "2023-11"
        assert entry["held_back"]["strategy"]["months"] == 36
        assert entry["passed"] == (entry["test"]["mark"]["passed"] and entry["held_back"]["mark"]["passed"])
        assert len(entry["test"]["mark"]) == 5


def test_bad_histories_are_refused() -> None:
    closes = _closes()
    with pytest.raises(ValueError, match="no bar on"):
        study(_daily(closes.drop(closes.index[500])), now=NOW)
    daily = _daily(closes)
    daily["TLT"] = _frame(closes["TLT"].drop(closes.index[500]))
    with pytest.raises(ValueError, match="filled in"):
        study(daily, now=NOW)
    with pytest.raises(ValueError, match="no history"):
        study({k: v for k, v in _daily(closes).items() if k != "GLD"}, now=NOW)


def _chart(closes: list[float], adjusted: list[float], dividends: dict[int, float]) -> bytes:
    stamps = [int(d.timestamp()) + 14 * 3600 + 1800 for d in pd.bdate_range("2024-01-02", periods=len(closes), tz="UTC")]
    quote = {"open": closes, "high": closes, "low": closes, "close": closes, "volume": [1] * len(closes)}
    events = {"dividends": {str(i): {"date": stamps[i], "amount": amount} for i, amount in dividends.items()}}
    return json.dumps({"chart": {"result": [{"meta": {"dataGranularity": "1d"}, "timestamp": stamps, "events": events,
        "indicators": {"quote": [quote], "adjclose": [{"adjclose": adjusted}]}}]}}).encode()


def test_gold_must_have_no_dividend_and_the_others_must() -> None:
    plain = _chart([10.0, 11.0, 12.0], [10.0, 11.0, 12.0], {})
    frame, _, factor = frame_from_chart(plain, pays_dividends=False)
    assert factor == 1.0 and list(frame["close"]) == [10.0, 11.0, 12.0]
    with pytest.raises(ValueError, match="no dividends in it"):
        frame_from_chart(plain)
    for body in (_chart([10.0, 11.0, 12.0], [9.0, 11.0, 12.0], {1: 1.0}), _chart([10.0, 11.0], [10.0, 11.0], {1: 1.0})):
        with pytest.raises(ValueError, match="pay no dividend"):
            frame_from_chart(body, pays_dividends=False)


def test_every_listed_dividend_must_be_taken_out_by_its_size() -> None:
    closes = [100.0, 99.0, 99.5, 98.0]
    second = 1.0 - 0.5 / 99.5  # 0.50 on the fourth day, 1.00 on the second
    first = second * (1.0 - 1.0 / 100.0)
    good = [100.0 * first, 99.0 * second, 99.5 * second, 98.0]
    assert check_dividends(_chart(closes, good, {1: 1.0, 3: 0.5}))["dividends"] == 2
    missing = [100.0 * second, 99.0 * second, 99.5 * second, 98.0]  # the first one never taken out
    tenfold = [100.0 * second * 0.90, 99.0 * second, 99.5 * second, 98.0]
    for adjusted in (missing, tenfold):
        with pytest.raises(ValueError, match="1 dividends not taken out by their size: 2024-01-03"):
            check_dividends(_chart(closes, adjusted, {1: 1.0, 3: 0.5}))


def test_a_close_outside_its_day_or_a_second_bar_is_refused() -> None:
    daily = _daily(_closes())
    bad = {**daily, "SPY": daily["SPY"].copy()}
    bad["SPY"].loc[1000, "close"] *= 0.7
    with pytest.raises(ValueError, match="SPY: a close outside its day's range on 1 days"):
        study(bad, now=NOW)
    twice = {**daily, "SPY": pd.concat([daily["SPY"], daily["SPY"].iloc[[1000]]]).sort_values("timestamp").reset_index(drop=True)}
    with pytest.raises(ValueError, match="two bars on one day"):
        study(twice, now=NOW)


def test_the_runner_holds_each_step_to_once_and_in_order(monkeypatch, tmp_path) -> None:
    closes = _closes()
    manifest = {}
    for fund, frame in _daily(closes).items():
        frame.to_csv(tmp_path / f"{fund}.csv", index=False)
        (tmp_path / f"{fund}.json").write_bytes(fund.encode())
        manifest[fund] = {"sha256": runner._sha(tmp_path / f"{fund}.csv")}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    log = tmp_path / "log.md"
    log.write_text("")
    clean = {"commit": "abc", "clean": True}
    monkeypatch.setattr(runner, "LOG", log)
    frames = _daily(closes)
    monkeypatch.setattr(runner, "frame_from_chart", lambda body, pays_dividends: (frames[body.decode()], 0, 0.5))
    monkeypatch.setattr(runner, "check_dividends", lambda body: {})
    monkeypatch.setattr(runner, "datetime", SimpleNamespace(now=lambda tz: NOW, fromisoformat=datetime.fromisoformat))
    monkeypatch.setattr(runner, "code_state", lambda: clean)
    monkeypatch.setattr(runner, "same_study_code", lambda commit: commit == "abc")

    def run(step: str) -> int:
        monkeypatch.setattr("sys.argv", ["x", step, "--dir", str(tmp_path)])
        return runner.main()

    assert run("fetch") == 6 and run("test") == 9  # fetched once; the manifest is not logged
    log.write_text(runner._sha(tmp_path / "manifest.json"))
    monkeypatch.setattr(runner, "code_state", lambda: {**clean, "clean": False})
    assert run("test") == 8
    monkeypatch.setattr(runner, "code_state", lambda: clean)
    assert run("held-back") == 2 and run("test") == 12  # these start in 2015-02, not as written down
    monkeypatch.setattr(runner, "TEST_FROM", dict.fromkeys(CANDIDATES, "2015-02"))
    assert run("test") == 0 and run("test") == 4
    saved = json.loads((tmp_path / "report_test.json").read_text())
    assert all(entry["held_back"]["hidden"] for entry in saved["candidates"].values())
    assert run("held-back") == 2  # the report is not logged yet
    log.write_text(log.read_text() + runner._sha(tmp_path / "report_test.json"))
    monkeypatch.setattr(runner, "same_study_code", lambda commit: False)
    assert run("held-back") == 10
    monkeypatch.setattr(runner, "same_study_code", lambda commit: commit == "abc")
    (tmp_path / "SPY.json").write_bytes(b"TLT")
    with pytest.raises(ValueError, match="raw answer does not give"):
        run("held-back")
    (tmp_path / "SPY.json").write_bytes(b"SPY")
    assert run("held-back") == 0 and run("held-back") == 7
