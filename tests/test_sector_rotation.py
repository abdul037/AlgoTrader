"""Rotation across the nine sector funds (roadmap stage 3, candidate 7; app/research/sector_rotation.py).

Research only. The rule is pinned as written into OPS_LOG on 2026-12-15 before any run, and
checked on made-up prices: by hand for the ranking and the first trades, and against a plain
re-computation written separately here for whole runs.
"""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from app.research import fund_trend, sector_rotation, vol_managed
from app.research.fund_trend import COST_BPS, FEE_USD, START_VALUE
from app.research.sector_rotation import BENCHMARK, FUNDS, ranked, simulate, study
from app.utils import market_calendar
from tests.test_fund_trend import _frame

RATE = COST_BPS / 10_000.0
NOW = datetime(2026, 12, 15, 16, 0, tzinfo=UTC)
ALL = (BENCHMARK, *FUNDS)


def _sessions(start: str, end: str) -> pd.DatetimeIndex:
    days = pd.bdate_range(start, end)
    shut = vol_managed.CLOSED_AT_SHORT_NOTICE
    return pd.DatetimeIndex([d for d in days if market_calendar.is_session_day(d.date()) and d.date() not in shut])


def _walks(start: str, end: str, seed: int = 1) -> dict[str, pd.Series]:
    days = _sessions(start, end)
    rng = np.random.default_rng(seed)
    out = {}
    for place, fund in enumerate(ALL):
        drift = 0.0001 * (place - 4)  # some funds rise faster, so the ranking moves
        steps = rng.normal(drift, 0.012, len(days))
        out[fund] = pd.Series(50.0 * np.exp(np.cumsum(steps)), index=days)
    return out


def _table(closes: dict[str, pd.Series]) -> pd.DataFrame:
    return fund_trend.closes_table({fund: _frame(series) for fund, series in closes.items()}, ALL)


def _reference(closes: dict[str, pd.Series], now: datetime) -> dict[pd.Timestamp, float]:
    """The rule written out plainly: the month-end values of the account from the first
    signal."""

    days = list(closes["SPY"].index)
    first = pd.Timestamp(now.year, now.month, 1)
    last_of = {}
    for day in days:
        if day < first:
            last_of[(day.year, day.month)] = day
    month_ends = sorted(last_of.values())
    signals = month_ends[12:]
    hold = {}
    for i, end in enumerate(signals):
        then = month_ends[i]
        score = {f: closes[f][end] / closes[f][then] - 1.0 for f in FUNDS}
        hold[end] = sorted(FUNDS, key=lambda f: (-score[f], f))[:3]
    trade_on = {days[days.index(end) + 1]: hold[end] for end in signals[:-1]}
    cash, units, out = START_VALUE, dict.fromkeys(FUNDS, 0.0), {signals[0]: START_VALUE}
    for day in days[days.index(signals[0]) + 1 : days.index(signals[-1]) + 1]:
        if day in trade_on:
            keep = trade_on[day]
            for f in FUNDS:
                if units[f] and f not in keep:
                    got = units[f] * closes[f][day]
                    cash += got - 1.0 - 0.0005 * got
                    units[f] = 0.0
            for f in keep:
                if not units[f]:
                    worth = cash + sum(units[g] * closes[g][day] for g in FUNDS)
                    spend = min(worth / 3, cash)
                    if spend > 1.0:
                        units[f] = (spend - 1.0) / 1.0005 / closes[f][day]
                        cash -= spend
        if day in signals:
            out[day] = cash + sum(units[g] * closes[g][day] for g in FUNDS)
    return out


def test_the_rule_is_the_one_written_down_before_the_run() -> None:
    assert FUNDS == ("XLB", "XLE", "XLF", "XLI", "XLK", "XLP", "XLU", "XLV", "XLY") and BENCHMARK == "SPY"
    assert (sector_rotation.LOOKBACK_MONTHS, sector_rotation.HOLD) == (12, 3)
    assert sector_rotation.HELD_BACK_FROM == (2023, 12) and (START_VALUE, FEE_USD, COST_BPS) == (10_000.0, 1.0, 5.0)


def test_the_ranking_is_the_last_twelve_months_and_a_tie_goes_alphabetically() -> None:
    index = pd.date_range("2020-01-31", periods=14, freq="ME")
    frame = pd.DataFrame(100.0, index=index, columns=list(ALL))
    frame.loc[index[13], "XLV"] = 130.0  # +30% over the 12 months to the 14th month-end
    frame.loc[index[13], "XLB"] = 120.0
    frame.loc[index[13], "XLU"] = 120.0  # ties XLB: XLB first
    frame.loc[index[13], "XLY"] = 119.0
    frame.loc[index[1], "XLY"] = 50.0  # 12 months before the 14th: XLY +138%, first
    assert ranked(frame, 13) == ["XLY", "XLV", "XLB"]
    frame.loc[index[0], "XLE"] = 1.0  # 13 months back: not in the window
    assert ranked(frame, 13) == ["XLY", "XLV", "XLB"]
    with pytest.raises(ValueError):
        ranked(frame, 11)


def test_the_first_trades_buy_a_third_each_and_spy_starts_with_them() -> None:
    closes = _walks("2018-01-01", "2020-06-30", seed=3)
    run = simulate(_table(closes), datetime(2020, 7, 10, tzinfo=UTC))
    first = run["trades"][: sector_rotation.HOLD]
    day = first[0][0]
    assert all(trade[0] == day and trade[2] == "buy" for trade in first)
    assert [trade[1] for trade in first] == run["held"][run["ends"][0]]
    cash, held = START_VALUE, 0.0
    for _, _, _, value, cost in first:  # each buys a third of the account's value then, costs taken out
        spend = min((cash + held) / 3, cash)
        bought = (spend - FEE_USD) / (1 + RATE)
        assert value == pytest.approx(bought, rel=1e-12) and cost == pytest.approx(spend - bought, rel=1e-12)
        cash, held = cash - spend, held + bought
    assert 0.0 < cash < 10.0  # the three costs leave a few dollars in cash
    spy_units = (START_VALUE - FEE_USD) / (1 + RATE) / closes["SPY"][day]
    assert run["benchmark"][1] == pytest.approx(spy_units * closes["SPY"][run["ends"][1]], rel=1e-12)


def test_whole_runs_match_a_plain_re_computation() -> None:
    closes = _walks("2015-01-01", "2021-03-31", seed=11)
    now = datetime(2021, 4, 5, tzinfo=UTC)
    run = simulate(_table(closes), now)
    expected = _reference(closes, now)
    assert run["ends"] == list(expected)
    for end, value in zip(run["ends"], run["strategy"], strict=True):
        assert value == pytest.approx(expected[end], rel=1e-10)
    assert len({tuple(held) for held in run["held"].values()}) > 3  # the ranking moved


def test_a_fund_that_stays_is_not_touched() -> None:
    closes = _walks("2015-01-01", "2021-03-31", seed=13)
    run = simulate(_table(closes), datetime(2021, 4, 5, tzinfo=UTC))
    by_day: dict[pd.Timestamp, list[tuple[str, str]]] = {}
    for day, fund, side, _, _ in run["trades"]:
        by_day.setdefault(day, []).append((fund, side))
    ends = run["ends"]
    days = list(closes["SPY"].index)
    for before, after in zip(ends[:-2], ends[1:-1], strict=True):
        day = days[days.index(after) + 1]
        old, new = set(run["held"][before]), set(run["held"][after])
        assert sorted(by_day.get(day, [])) == sorted([(f, "sell") for f in old - new] + [(f, "buy") for f in new - old])


def test_the_holding_uses_nothing_after_its_month_end() -> None:
    closes = _walks("2015-01-01", "2021-03-31", seed=17)
    now = datetime(2021, 4, 5, tzinfo=UTC)
    base = simulate(_table(closes), now)
    cut = pd.Timestamp("2019-05-31")
    later = {f: s.copy() for f, s in closes.items()}
    for f in FUNDS:
        later[f][later[f].index > cut] *= np.linspace(0.6, 1.6, int((later[f].index > cut).sum())) ** (FUNDS.index(f) - 4)
    moved = simulate(_table(later), now)
    for end in base["held"]:
        if end <= cut:
            assert moved["held"][end] == base["held"][end]
    for end, a, b in zip(base["ends"], base["strategy"], moved["strategy"], strict=True):
        if end <= cut:
            assert a == b


def test_a_missing_session_or_a_filled_close_is_refused() -> None:
    closes = _walks("2014-01-01", "2026-12-14", seed=5)
    study({f: _frame(s) for f, s in closes.items()}, now=NOW)
    gap = {f: s.drop(pd.Timestamp("2020-06-30")) for f, s in closes.items()}  # no fund that day
    with pytest.raises(ValueError, match="2020-06-30"):
        study({f: _frame(s) for f, s in gap.items()}, now=NOW)
    one = dict(closes)
    one["XLK"] = closes["XLK"].drop(pd.Timestamp("2020-06-30"))  # one fund: its close filled in
    with pytest.raises(ValueError, match="XLK"):
        study({f: _frame(s) for f, s in one.items()}, now=NOW)


def test_a_bar_on_a_day_the_exchange_was_shut_is_refused() -> None:
    closes = _walks("2014-01-01", "2026-12-14", seed=6)
    study({f: _frame(s) for f, s in closes.items()}, now=NOW)
    holiday = pd.Timestamp("2021-01-01")  # New Year's Day: a bar on it for every fund
    extra = {f: pd.concat([s, pd.Series([s.iloc[0]], index=[holiday])]).sort_index() for f, s in closes.items()}
    with pytest.raises(ValueError, match="1 days the exchange was shut: 2021-01-01"):
        study({f: _frame(s) for f, s in extra.items()}, now=NOW)


def test_the_study_hides_the_held_back_period_until_asked_and_marks_as_candidate_two() -> None:
    closes = _walks("2014-01-01", "2026-12-14", seed=23)
    daily = {f: _frame(s) for f, s in closes.items()}
    hidden = study(daily, now=NOW)
    assert hidden["held_back"] == {"hidden": True, "from": "2023-12", "to": "2026-11"}
    assert hidden["test"]["to"] == "2023-11" and "passed" not in hidden
    shown = study(daily, now=NOW, include_held_back=True)
    assert shown["test"] == hidden["test"]
    assert shown["passed"] == (shown["test"]["mark"]["passed"] and shown["held_back"]["mark"]["passed"])
    for period in (shown["test"], shown["held_back"]):
        ours, spy = period["strategy"], period["benchmark"]
        assert period["mark"]["return_positive"] == (ours["return_pct"] > 0)
        assert period["mark"]["per_risk_above_benchmark"] == (ours["per_risk"] > spy["per_risk"])
        assert period["mark"]["worst_fall_smaller"] == (ours["worst_fall_pct"] > spy["worst_fall_pct"])
        held = period["holding_at_month_ends"]
        assert 0.0 < held["funds_mean"] <= 3.0 and 0.0 <= held["cash_share_mean"] <= held["cash_share_highest"] < 1.0
        assert 1 / 3 - 0.01 < held["largest_fund_share_highest"] < 1.0
        assert "funds_held_mean" not in period and period["costs_usd"] > 0
    assert shown["test"]["costs_usd"] > shown["held_back"]["costs_usd"]  # its own period's costs only


def test_the_chart_answer_must_be_daily_and_carry_the_dividends() -> None:
    import importlib.util
    import json
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / "research_sector_rotation.py"
    spec = importlib.util.spec_from_file_location("research_sector_rotation_chart", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def answer(adjusted: list[float], granularity: str = "1d") -> bytes:
        return json.dumps({"chart": {"result": [{
            "meta": {"dataGranularity": granularity},
            "timestamp": [1608647400, 1608733800, 1608906600],  # 2020-12-22, 23, 28 at 09:30 New York
            "indicators": {
                "quote": [{"open": [10.0, 11.0, None], "high": [10.0, 11.0, None], "low": [10.0, 11.0, None],
                           "close": [10.0, 11.0, None], "volume": [1, 1, None]}],
                "adjclose": [{"adjclose": adjusted}],
            },
        }]}}).encode()

    frame, dropped, factor = module.frame_from_chart(answer([8.0, 8.8, None]))
    assert dropped == 1 and factor == 0.8 and list(frame["close"]) == [8.0, 8.8]
    assert list(frame["open"]) == pytest.approx([8.0, 8.8])
    with pytest.raises(ValueError, match="no dividends"):
        module.frame_from_chart(answer([10.0, 11.0, None]))
    with pytest.raises(ValueError, match="not daily"):
        module.frame_from_chart(answer([8.0, 8.8, None], "1wk"))


def test_the_runner_holds_the_held_back_period_until_the_test_report_is_logged(monkeypatch, tmp_path, capsys) -> None:
    import importlib.util
    import json
    import sys
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / "research_sector_rotation.py"
    spec = importlib.util.spec_from_file_location("research_sector_rotation_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    clock = {"now": NOW}
    monkeypatch.setattr(module, "datetime", type("Clock", (datetime,), {"now": classmethod(lambda cls, tz=None: clock["now"])}))
    log = tmp_path / "OPS_LOG.md"
    log.write_text("nothing yet\n")
    monkeypatch.setattr(module, "LOG", log)
    closes = _walks("2014-01-01", "2026-12-14", seed=29)
    manifest = {}
    for fund, series in closes.items():
        _frame(series).to_csv(tmp_path / f"{fund}.csv", index=False)
        manifest[fund] = {"sha256": module._sha(tmp_path / f"{fund}.csv")}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))

    def run(step: str) -> int:
        monkeypatch.setattr(sys, "argv", ["research_sector_rotation.py", step, "--dir", str(tmp_path)])
        return module.main()

    assert run("held-back") == 2
    assert run("test") == 0
    saved = json.loads((tmp_path / "report_test.json").read_text())
    assert saved["held_back"].get("hidden") and saved["prices_sha256"] == module._sha(tmp_path / "manifest.json")
    assert run("test") == 4
    assert run("held-back") == 2
    log.write_text(f"logged: {module._sha(tmp_path / 'report_test.json')}\n")
    clock["now"] = NOW.replace(year=2027, month=3)  # later: the months stay the logged ones
    assert run("held-back") == 0
    shown = json.loads((tmp_path / "report_held_back.json").read_text())
    assert shown["held_back"]["to"] == "2026-11" and shown["test"] == saved["test"]
    assert run("held-back") == 7  # read once
    (tmp_path / "report_held_back.json").unlink()
    _frame(closes["XLK"] * 1.1).to_csv(tmp_path / "XLK.csv", index=False)
    with pytest.raises(ValueError, match="XLK"):
        run("held-back")  # a file that is not the manifest's
    assert run("fetch") == 6  # the prices are fetched once
    capsys.readouterr()
