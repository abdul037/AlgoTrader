"""Buying SPY's sharp dips, RSI(2) (roadmap stage 3, candidate 8; app/research/spy_dip.py).

Research only. The rule is pinned as written into OPS_LOG on 2026-12-15 before any run, and
checked on made-up prices: the RSI by hand, a dip and its bounce by hand, and whole runs
against a plain re-computation written separately here.
"""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from app.research import spy_dip, vol_managed
from app.research.fund_trend import COST_BPS, FEE_USD, START_VALUE
from app.research.spy_dip import NEXT_OPEN, SAME_CLOSE, session_table, simulate, study, wilder_rsi
from app.utils import market_calendar

RATE = COST_BPS / 10_000.0
NOW = datetime(2026, 12, 15, 17, 0, tzinfo=UTC)


def _sessions(start: str, end: str) -> pd.DatetimeIndex:
    days = pd.bdate_range(start, end)
    shut = vol_managed.CLOSED_AT_SHORT_NOTICE
    return pd.DatetimeIndex([d for d in days if market_calendar.is_session_day(d.date()) and d.date() not in shut])


def _daily(opens: pd.Series, closes: pd.Series) -> pd.DataFrame:
    stamps = closes.index.tz_localize("America/New_York").tz_convert("UTC")
    high = np.maximum(opens.to_numpy(), closes.to_numpy()) * 1.002
    low = np.minimum(opens.to_numpy(), closes.to_numpy()) * 0.998
    return pd.DataFrame({"timestamp": stamps, "open": opens.to_numpy(), "high": high, "low": low, "close": closes.to_numpy()})


def _walk(start: str, end: str, seed: int = 1) -> tuple[pd.Series, pd.Series]:
    days = _sessions(start, end)
    rng = np.random.default_rng(seed)
    closes = 100.0 * np.exp(np.cumsum(rng.normal(0.0004, 0.012, len(days))))
    gaps = np.exp(rng.normal(0.0, 0.004, len(days)))
    opens = np.r_[closes[0], closes[:-1]] * gaps
    return pd.Series(opens, index=days), pd.Series(closes, index=days)


def _reference(opens: pd.Series, closes: pd.Series, now: datetime, fill: str) -> dict[pd.Timestamp, float]:
    """The rule written out plainly, with the RSI from pandas' exponential average (the same
    sums, set up another way) and the averages from cumulative sums."""

    days = list(closes.index)
    change = closes.diff()
    up, down = change.clip(lower=0.0), (-change).clip(lower=0.0)
    seed_up, seed_down = up.iloc[1:3].mean(), down.iloc[1:3].mean()
    up_avg = pd.concat([pd.Series([seed_up], index=[days[2]]), up.iloc[3:]]).ewm(alpha=0.5, adjust=False).mean()
    down_avg = pd.concat([pd.Series([seed_down], index=[days[2]]), down.iloc[3:]]).ewm(alpha=0.5, adjust=False).mean()
    rsi = (100.0 - 100.0 / (1.0 + up_avg / down_avg)).where(down_avg > 0, 100.0)
    total = closes.cumsum()
    sma200 = (total - total.shift(200)) / 200
    sma200.iloc[199] = total.iloc[199] / 200
    sma5 = (total - total.shift(5)) / 5
    first_of_month = pd.Timestamp(now.year, now.month, 1)
    last_of = {}
    for day in days:
        if day < first_of_month:
            last_of[(day.year, day.month)] = day
    ends = [end for end in sorted(last_of.values()) if days.index(end) >= 199]
    cash, units, pending, out = START_VALUE, 0.0, None, {ends[0]: START_VALUE}
    for i in range(days.index(ends[0]), days.index(ends[-1]) + 1):
        day = days[i]
        if i > days.index(ends[0]) and pending:
            price = opens[day]
            if pending == "buy":
                units, cash = (cash - 1.0) / 1.0005 / price, 0.0
            else:
                cash, units = units * price * (1 - 0.0005) - 1.0, 0.0
        pending = None
        allowed = day != ends[0] if fill == SAME_CLOSE else day != ends[-1]
        if allowed:
            if units == 0.0 and closes[day] > sma200[day] and rsi[day] < 10:
                want = "buy"
            elif units > 0.0 and closes[day] > sma5[day]:
                want = "sell"
            else:
                want = None
            if want and fill == SAME_CLOSE:
                price = closes[day]
                if want == "buy":
                    units, cash = (cash - 1.0) / 1.0005 / price, 0.0
                else:
                    cash, units = units * price * (1 - 0.0005) - 1.0, 0.0
            elif want:
                pending = want
        if day in ends[1:]:
            out[day] = cash + units * closes[day]
    return out


def test_the_rule_is_the_one_written_down_before_the_run() -> None:
    assert spy_dip.SYMBOL == "SPY"
    assert (spy_dip.RSI_SESSIONS, spy_dip.RSI_BELOW, spy_dip.TREND_SESSIONS, spy_dip.EXIT_SESSIONS) == (2, 10.0, 200, 5)
    assert spy_dip.HELD_BACK_FROM == (2023, 12) and (START_VALUE, FEE_USD, COST_BPS) == (10_000.0, 1.0, 5.0)


def test_wilders_rsi_by_hand() -> None:
    closes = pd.Series([10.0, 11.0, 10.0, 9.0, 9.5, 9.5])
    rsi = wilder_rsi(closes)
    assert rsi.iloc[:2].isna().all()
    # Changes +1, -1: averages 0.5 and 0.5 -> 50.
    assert rsi.iloc[2] == pytest.approx(50.0)
    # -1: gain (0.5 + 0) / 2 = 0.25, loss (0.5 + 1) / 2 = 0.75 -> 100 - 100 / (1 + 1/3) = 25.
    assert rsi.iloc[3] == pytest.approx(25.0)
    # +0.5: gain 0.375, loss 0.375 -> 50; then 0: gain 0.1875, loss 0.1875 -> 50.
    assert rsi.iloc[4] == pytest.approx(50.0) and rsi.iloc[5] == pytest.approx(50.0)
    assert wilder_rsi(pd.Series([1.0, 2.0, 3.0, 4.0])).iloc[3] == 100.0  # no loss reads 100


def test_a_dip_is_bought_at_the_next_open_and_sold_on_the_bounce() -> None:
    days = _sessions("2019-01-01", "2020-03-31")
    closes = pd.Series(100.0 + np.arange(len(days)) * 0.05, index=days)  # a steady rise
    opens = closes.shift(1).fillna(closes.iloc[0])
    dip = days.get_loc(pd.Timestamp("2020-02-03"))
    closes.iloc[dip] -= 1.0  # one fall after steady small gains: RSI(2) about 9, above the 200 average
    closes.iloc[dip + 1] -= 2.0  # lower again: below the 5-session average, held
    opens.iloc[dip + 1] = 112.0  # the next open: filled
    closes.iloc[dip + 2] = 118.0  # back above the 5-session average
    opens.iloc[dip + 3] = 118.5
    table = session_table(_daily(opens, closes))
    assert spy_dip.wilder_rsi(table["close"]).iloc[dip] < 10.0 < spy_dip.wilder_rsi(table["close"]).iloc[dip - 1]
    run = simulate(table, datetime(2020, 4, 10, tzinfo=UTC), NEXT_OPEN)
    buy, sell = run["trades"][0], run["trades"][1]
    assert buy[0] == days[dip + 1] and buy[1] == "buy"
    bought = (START_VALUE - FEE_USD) / (1.0 + RATE)
    assert buy[2] == pytest.approx(bought, rel=1e-12) and buy[3] == pytest.approx(START_VALUE - bought, rel=1e-12)
    assert sell[0] == days[dip + 3] and sell[1] == "sell"
    proceeds = bought / 112.0 * 118.5
    assert sell[2] == pytest.approx(proceeds, rel=1e-12) and sell[3] == pytest.approx(FEE_USD + RATE * proceeds, rel=1e-12)
    assert run["trips"][0] == pytest.approx((proceeds - FEE_USD - RATE * proceeds) / START_VALUE - 1.0, rel=1e-12)
    assert len(run["trades"]) == 2  # a steady rise has no other dip
    same = simulate(table, datetime(2020, 4, 10, tzinfo=UTC), SAME_CLOSE)
    assert same["trades"][0][0] == days[dip] and same["trades"][1][0] == days[dip + 2]


@pytest.mark.parametrize("seed", [7, 10, 17, 23])
@pytest.mark.parametrize("fill", [NEXT_OPEN, SAME_CLOSE])
def test_whole_runs_match_a_plain_re_computation(fill: str, seed: int) -> None:
    opens, closes = _walk("2010-01-01", "2016-06-30", seed=seed)
    now = datetime(2016, 7, 6, tzinfo=UTC)
    run = simulate(session_table(_daily(opens, closes)), now, fill)
    expected = _reference(opens, closes, now, fill)
    assert run["ends"] == list(expected)
    for end, value in zip(run["ends"], run["strategy"], strict=True):
        assert value == pytest.approx(expected[end], rel=1e-9)
    assert len(run["trades"]) > 20


@pytest.mark.parametrize("fill", [NEXT_OPEN, SAME_CLOSE])
def test_nothing_after_a_close_changes_what_was_done_by_it(fill: str) -> None:
    opens, closes = _walk("2010-01-01", "2016-06-30", seed=9)
    now = datetime(2016, 7, 6, tzinfo=UTC)
    base = simulate(session_table(_daily(opens, closes)), now, fill)
    cut = pd.Timestamp("2014-06-30")
    later_opens, later_closes = opens.copy(), closes.copy()
    after = later_closes.index > cut
    later_closes[after] *= np.linspace(0.6, 1.5, int(after.sum()))
    later_opens[later_opens.index > cut + pd.Timedelta(days=1)] *= 0.9  # not the next open, which fills
    moved = simulate(session_table(_daily(later_opens, later_closes)), now, fill)
    assert [t for t in moved["trades"] if t[0] <= cut] == [t for t in base["trades"] if t[0] <= cut]
    for end, a, b in zip(base["ends"], base["strategy"], moved["strategy"], strict=True):
        if end <= cut:
            assert a == b


def test_spy_held_is_bought_at_the_first_fill() -> None:
    opens, closes = _walk("2010-01-01", "2016-06-30", seed=4)
    run = simulate(session_table(_daily(opens, closes)), datetime(2016, 7, 6, tzinfo=UTC), NEXT_OPEN)
    first = run["trades"][0][0]
    units = (START_VALUE - FEE_USD) / (1.0 + RATE) / opens[first]
    for end, value in zip(run["ends"][1:], run["benchmark"][1:], strict=True):
        assert value == (pytest.approx(units * closes[end], rel=1e-12) if end >= first else START_VALUE)


def test_bad_histories_are_refused() -> None:
    opens, closes = _walk("2008-01-01", "2016-06-30", seed=2)
    now = datetime(2016, 7, 6, tzinfo=UTC)
    simulate(session_table(_daily(opens, closes)), now)
    gap = pd.Timestamp("2014-06-30")
    with pytest.raises(ValueError, match="2014-06-30"):
        simulate(session_table(_daily(opens.drop(gap), closes.drop(gap))), now)
    holiday = pd.Timestamp("2015-01-01")
    extra_o = pd.concat([opens, pd.Series([100.0], index=[holiday])]).sort_index()
    extra_c = pd.concat([closes, pd.Series([100.0], index=[holiday])]).sort_index()
    with pytest.raises(ValueError, match="shut"):
        simulate(session_table(_daily(extra_o, extra_c)), now)
    twice = pd.concat([closes, closes.iloc[[5]]])
    with pytest.raises(ValueError, match="two bars"):
        session_table(_daily(pd.concat([opens, opens.iloc[[5]]]), twice))
    bad = _daily(opens, closes)
    bad.loc[40, "open"] = bad.loc[40, "low"] * 0.5  # an open far below the day's low: a bad fill price
    with pytest.raises(ValueError, match="1 opens outside"):
        session_table(bad)
    stale = opens.copy()
    stale.iloc[30:33] = closes.iloc[29:32].to_numpy()
    assert len(session_table(_daily(stale, closes)).attrs["stale_opens"]) == 3
    bad_close = _daily(opens, closes)
    bad_close.loc[50, "close"] = bad_close.loc[50, "low"] * 0.96  # a close under the day's low
    with pytest.raises(ValueError, match="1 closes outside"):
        session_table(bad_close)
    jumpy = closes.copy()
    jumpy.iloc[60] *= 1.2  # up 20% for one day, then back
    table = session_table(_daily(opens.clip(upper=None), jumpy).assign(high=lambda f: f[["open", "close"]].max(axis=1) * 1.002))
    assert table.attrs["one_day_jumps_undone"] == 1 and table.attrs["stale_closes"] == 0


def test_slippage_moves_every_fill_against_the_rule() -> None:
    opens, closes = _walk("2010-01-01", "2016-06-30", seed=12)
    table = session_table(_daily(opens, closes))
    now = datetime(2016, 7, 6, tzinfo=UTC)
    plain, slipped = simulate(table, now, SAME_CLOSE), simulate(table, now, SAME_CLOSE, slip_bps=10.0)
    assert [t[0] for t in plain["trades"]] == [t[0] for t in slipped["trades"]]
    assert all(b < a for a, b in zip(plain["trips"], slipped["trips"], strict=True))
    assert plain["benchmark"] == slipped["benchmark"]


def test_martin_luther_king_day_before_1998_is_a_session_and_shut_days_are_refused_throughout() -> None:
    days = _sessions("1993-01-29", "1999-12-31")
    mlk = [pd.Timestamp(d) for d in ("1994-01-17", "1995-01-16", "1996-01-15", "1997-01-20")]
    days = days.append(pd.DatetimeIndex(mlk)).sort_values()
    rng = np.random.default_rng(3)
    closes = pd.Series(100.0 * np.exp(np.cumsum(rng.normal(0.0004, 0.01, len(days)))), index=days)
    now = datetime(2000, 1, 10, tzinfo=UTC)
    simulate(session_table(_daily(closes, closes)), now)
    with pytest.raises(ValueError, match="1996-01-15"):  # that day traded: its bar must be there
        simulate(session_table(_daily(closes.drop(mlk[2]), closes.drop(mlk[2]))), now)
    christmas = pd.Timestamp("1995-12-25")
    extra = pd.concat([closes, pd.Series([100.0], index=[christmas])]).sort_index()
    with pytest.raises(ValueError, match="1995-12-25"):
        simulate(session_table(_daily(extra, extra)), now)


def test_the_study_hides_the_held_back_period_until_asked() -> None:
    opens, closes = _walk("2014-01-01", "2026-12-14", seed=21)
    daily = _daily(opens, closes)
    hidden = study(daily, now=NOW)
    for version in hidden["versions"].values():
        assert version["held_back"] == {"hidden": True, "from": "2023-12", "to": "2026-11"}
        assert version["test"]["to"] == "2023-11"
    assert hidden["versions"][NEXT_OPEN]["judged"] and not hidden["versions"][SAME_CLOSE]["judged"]
    assert "passed" not in hidden
    shown = study(daily, now=NOW, include_held_back=True)
    judged = shown["versions"][NEXT_OPEN]
    assert judged["test"] == hidden["versions"][NEXT_OPEN]["test"]
    assert shown["passed"] == (judged["test"]["mark"]["passed"] and judged["held_back"]["mark"]["passed"])
    for period in (judged["test"], judged["held_back"]):
        ours, spy = period["strategy"], period["benchmark"]
        assert period["mark"]["per_risk_above_benchmark"] == (ours["per_risk"] > spy["per_risk"])
        assert period["mark"]["worst_fall_smaller"] == (ours["worst_fall_pct"] > spy["worst_fall_pct"])
        assert period["round_trips"]["count"] > 0 and 0.0 <= period["round_trips"]["share_gaining"] <= 1.0
        assert 0.0 < period["share_of_sessions_in_spy"] < 1.0
    assert hidden["versions"][NEXT_OPEN]["test"]["share_of_sessions_in_spy"] == judged["test"]["share_of_sessions_in_spy"]


def test_the_runner_holds_the_held_back_period_until_the_test_report_is_logged(monkeypatch, tmp_path, capsys) -> None:
    import importlib.util
    import json
    import sys
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / "research_spy_dip.py"
    spec = importlib.util.spec_from_file_location("research_spy_dip_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    clock = {"now": NOW}
    monkeypatch.setattr(module, "datetime", type("Clock", (datetime,), {"now": classmethod(lambda cls, tz=None: clock["now"])}))
    log = tmp_path / "OPS_LOG.md"
    log.write_text("nothing yet\n")
    monkeypatch.setattr(module, "LOG", log)
    state = {"commit": "abc123", "clean": True}
    monkeypatch.setattr(module, "code_state", lambda: dict(state))
    changed = {"app": False}
    monkeypatch.setattr(module, "same_study_code", lambda commit: commit == "abc123" and not changed["app"])
    opens, closes = _walk("2014-01-01", "2026-12-14", seed=31)
    _daily(opens, closes).to_csv(tmp_path / "spy_daily.csv", index=False)
    prices = module._sha(tmp_path / "spy_daily.csv")

    def run(step: str) -> int:
        monkeypatch.setattr(sys, "argv", ["research_spy_dip.py", step, "--dir", str(tmp_path)])
        return module.main()

    assert run("test") == 9  # the prices' SHA-256 is not logged yet
    log.write_text(f"prices {prices}\n")
    state["clean"] = False
    assert run("test") == 8  # code changes not committed
    state["clean"] = True
    assert run("held-back") == 2
    assert run("test") == 0
    saved = json.loads((tmp_path / "report_test.json").read_text())
    assert saved["prices_sha256"] == prices and saved["code"] == state
    assert run("test") == 4 and run("held-back") == 2 and run("fetch") == 6
    log.write_text(f"prices {prices}\nlogged: {module._sha(tmp_path / 'report_test.json')}\n")
    clock["now"] = NOW.replace(year=2027, month=3)
    state["commit"] = "def456"  # a later commit (the log's) with the same study code: fine
    changed["app"] = True
    assert run("held-back") == 10  # the study's code changed since the test report
    changed["app"] = False
    assert run("held-back") == 0
    shown = json.loads((tmp_path / "report_held_back.json").read_text())
    assert shown["versions"]["next_open"]["held_back"]["to"] == "2026-11"
    assert run("held-back") == 7
    (tmp_path / "report_held_back.json").unlink()
    _daily(opens * 1.001, closes).to_csv(tmp_path / "spy_daily.csv", index=False)
    log.write_text(log.read_text() + f"prices {module._sha(tmp_path / 'spy_daily.csv')}\n")
    assert run("held-back") == 5
    capsys.readouterr()


def test_the_chart_answer_must_be_daily_and_carry_the_dividends() -> None:
    import json

    from app.research.yahoo_chart import frame_from_chart

    def answer(adjusted: list, granularity: str = "1d") -> bytes:
        return json.dumps({"chart": {"result": [{
            "meta": {"dataGranularity": granularity},
            "timestamp": [1608647400, 1608733800, 1608906600],
            "indicators": {
                "quote": [{"open": [10.0, 11.0, None], "high": [10.0, 11.0, None], "low": [10.0, 11.0, None],
                           "close": [10.0, 11.0, None], "volume": [1, 1, None]}],
                "adjclose": [{"adjclose": adjusted}],
            },
        }]}}).encode()

    frame, dropped, factor = frame_from_chart(answer([8.0, 8.8, None]))
    assert dropped == 1 and factor == 0.8 and list(frame["close"]) == [8.0, 8.8]
    assert list(frame["open"]) == pytest.approx([8.0, 8.8])
    with pytest.raises(ValueError, match="no dividends"):
        frame_from_chart(answer([10.0, 11.0, None]))
    with pytest.raises(ValueError, match="not daily"):
        frame_from_chart(answer([8.0, 8.8, None], "1wk"))
