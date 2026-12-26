"""Candidate 12 (roadmap stage 3; app/research/weekly_losers.py). Made-up prices only: the weeks,
the ranking, the costs and the haircut by hand, and whole runs against a plain re-computation
written separately here."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime

import numpy as np
import pandas as pd
import pytest

import scripts.research_weekly_losers as runner
from app.research import vol_managed, weekly_losers
from app.research.weekly_losers import (
    HAIRCUT,
    _mark,
    figures,
    net,
    ranked,
    read,
    run,
    study,
    weeks_of,
)
from app.utils import market_calendar

NOW = datetime(2026, 12, 26, 21, 0, tzinfo=UTC)
STOCKS = [f"S{i:03d}" for i in range(12)]


def _days(start: str, end: str) -> pd.DatetimeIndex:
    shut = vol_managed.CLOSED_AT_SHORT_NOTICE
    return pd.DatetimeIndex(
        [d for d in pd.bdate_range(start, end) if market_calendar.is_session_day(d.date()) and d.date() not in shut]
    )


def _prices(seed: int, start: str = "2020-01-02", end: str = "2023-06-30", stocks=STOCKS) -> tuple[pd.DataFrame, pd.DataFrame]:
    days, rng = _days(start, end), np.random.default_rng(seed)
    names = ["SPY", *stocks]
    closes = pd.DataFrame(100.0 * np.exp(np.cumsum(rng.normal(0.0003, 0.02, (len(days), len(names))), axis=0)), days, names)
    opens = closes.shift(1).fillna(100.0) * np.exp(rng.normal(0.0, 0.005, closes.shape))
    return opens, closes


def _payload(opens: pd.Series, closes: pd.Series, scale: float = 1.0) -> dict:
    stamps = [int(d.tz_localize("America/New_York").timestamp()) + 34_200 for d in closes.index]
    o, c = [float(x) / scale for x in opens], [float(x) / scale for x in closes]
    quote = {"open": o, "close": c, "high": [max(a, b) for a, b in zip(o, c, strict=True)],
             "low": [min(a, b) for a, b in zip(o, c, strict=True)], "volume": [1] * len(c)}
    adjusted = [{"adjclose": [float(x) for x in closes]}]
    return {"chart": {"result": [{"timestamp": stamps, "indicators": {"quote": [quote], "adjclose": adjusted}}]}}


def test_the_rule_is_the_one_written_down_before_the_prices() -> None:
    w = weekly_losers
    assert (w.PICKS, w.LOOKBACK, w.MIN_BARS, w.FEE_USD, w.COST_BPS, w.TRADE_USD) == (5, 5, 250, 1.0, 5.0, 2_000.0)
    assert (w.HAIRCUT, w.MIN_ERRORS) == (0.0025, 2.0)
    assert (date(2006, 1, 1), date(2023, 12, 1), date(2026, 12, 1)) == (w.TEST_FROM, w.HELD_BACK_FROM, w.HELD_BACK_END)
    assert len(runner.symbols()) == 178 and runner.symbols()[0] == "SPY" and not {"AAPL", "GOOG"} & set(runner.symbols())


def test_a_week_is_bought_at_its_first_open_and_sold_at_the_next_weeks() -> None:
    days = _days("2024-03-21", "2024-04-10")  # Good Friday 03-29 is shut, so that week ends on a Thursday
    got = [tuple(str(days[i].date()) for i in week) for week in weeks_of(days)]
    assert got == [
        ("2024-03-22", "2024-03-25", "2024-04-01"),
        ("2024-03-28", "2024-04-01", "2024-04-08"),
    ]
    monday_shut = _days("2024-01-10", "2024-01-23")  # Martin Luther King Jr. Day: the week starts on Tuesday
    assert [str(monday_shut[i].date()) for i in weeks_of(monday_shut)[0]] == ["2024-01-12", "2024-01-16", "2024-01-22"]


def test_the_ranking_takes_the_largest_falls_of_stocks_with_enough_bars() -> None:
    close = np.full((6, 4), 100.0)
    close[5] = [90.0, 80.0, 90.0, 70.0]
    bars = np.full((6, 4), 300)
    assert ranked(close, bars, 5) == [3, 1, 0, 2]  # a tie keeps the list's order
    bars[5, 3] = 249
    close[0, 1] = np.nan
    assert ranked(close, bars, 5) == [0, 2]
    assert ranked(close, bars, 4) == []


def test_the_costs_of_a_trade_by_hand() -> None:
    units = (2_000.0 - 1.0) / 1.0005
    assert net(1.10, 2_000.0) == pytest.approx((units * 1.10 * 0.9995 - 1.0) / 2_000.0 - 1.0)
    assert net(1.0, 2_000.0) == pytest.approx(-0.002, abs=2e-6)  # about 0.2% there and back


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_whole_runs_match_a_plain_recomputation(seed) -> None:
    opens, closes = _prices(seed)
    rng = np.random.default_rng(seed + 50)
    for _ in range(60):  # days without a price
        day, stock = rng.integers(0, len(closes)), STOCKS[rng.integers(0, len(STOCKS))]
        opens.loc[opens.index[day], stock] = closes.loc[closes.index[day], stock] = np.nan
    opens.iloc[:400, 3] = closes.iloc[:400, 3] = np.nan  # a stock listed later
    first, end = date(2021, 3, 1), date(2023, 6, 1)
    result = run(opens, closes, first, end)

    days, account, trades, leads, start = list(closes.index), 10_000.0, [], [], None
    for place in range(1, len(days)):
        if days[place].isocalendar()[:2] == days[place - 1].isocalendar()[:2] or days[place].date() < first:
            continue  # not the first session of a week
        later = [d for d in days[place + 1 :] if d.isocalendar()[:2] != days[place].isocalendar()[:2]]
        if not later or later[0].date() >= end:
            continue
        rank_day, back_day = days[place - 1], days[place - 6]
        falls = {}
        for stock in STOCKS:
            history = closes[stock].loc[:rank_day].dropna()
            if len(history) >= 250 and rank_day in history.index and back_day in history.index:
                falls[stock] = history[rank_day] / history[back_day]
        start = start or days[place]

        def made(stock, buy=days[place], sale=later[0]):
            after = opens[stock].loc[sale:].dropna()
            return None if np.isnan(opens.at[buy, stock]) else after.iloc[0] / opens.at[buy, stock]

        average = np.mean([made(stock) - 1.0 for stock in falls if made(stock) is not None])
        chosen = [made(stock) for stock in sorted(falls, key=falls.get)[:5] if made(stock) is not None]
        nets = []
        gained = 0.0
        for gross in chosen:
            nets.append(((2_000 - 1) / 1.0005 * gross * 0.9995 - 1) / 2_000 - 1 - 0.0025)
            fifth = account / 5
            gained += (fifth - 1) / 1.0005 * gross * 0.9995 - 1 - fifth - 0.0025 * fifth
        account += gained
        trades += nets
        leads.append(np.mean(nets) - average)
        last = later[0]
    assert [t["net"] for t in result["trades"]] == pytest.approx(trades, abs=1e-12) and len(trades) > 500
    assert [week["lead"] for week in result["weeks"]] == pytest.approx(leads, abs=1e-12)
    assert result["values"]["with_haircut"] == pytest.approx(account, rel=1e-12)
    assert result["spy_end"] == pytest.approx(9_999 / 1.0005 * opens.at[last, "SPY"] / opens.at[start, "SPY"], rel=1e-12)
    assert result["not_filled"] + len(trades) == 5 * len(leads)
    shown = figures(result)
    assert shown["mean_trade_pct"] == pytest.approx(100 * np.mean(trades), abs=1e-4)
    assert shown["lead_error_pct"] == pytest.approx(100 * np.std(leads, ddof=1) / np.sqrt(len(leads)), abs=1e-4)
    assert shown["lead_in_errors"] == pytest.approx(np.mean(leads) / (np.std(leads, ddof=1) / np.sqrt(len(leads))), abs=0.01)
    assert 20 < shown["trades_a_month"] < 22.5


def test_no_later_price_changes_a_choice_or_an_earlier_trade() -> None:
    opens, closes = _prices(4)
    base = run(opens, closes, date(2021, 3, 1), date(2023, 6, 1))
    cut = pd.Timestamp("2022-05-02")  # a Monday: trades sold at its open are done
    shake = np.random.default_rng(5).uniform(0.5, 2.0, (int((closes.index >= cut).sum()), closes.shape[1]))
    opens, closes = opens.copy(), closes.copy()
    closes.loc[closes.index >= cut] *= shake
    opens.loc[opens.index > cut] *= shake[1:]
    other = run(opens, closes, date(2021, 3, 1), date(2023, 6, 1))
    done = [t for t in base["trades"] if t["sold"] <= "2022-05-02"]
    assert [t["net"] for t in other["trades"][: len(done)]] == [t["net"] for t in done]
    # The trades bought at the open of the day the prices start to differ were chosen before it.
    at_the_cut = [[t["stock"] for t in x["trades"] if t["bought"] == "2022-05-02"] for x in (base, other)]
    assert at_the_cut[0] == at_the_cut[1] and len(at_the_cut[0]) == 5


def test_a_late_open_waits_and_no_open_again_is_no_trade() -> None:
    opens, _ = _prices(6)
    prices = opens[STOCKS].to_numpy().copy()
    prices[20:, 0] = np.nan
    prices[20:22, 1] = np.nan
    prices[15, 2] = np.nan
    assert weekly_losers._gross(prices, 0, 15, 20) is None
    assert weekly_losers._gross(prices, 1, 15, 20) == (pytest.approx(prices[22, 1] / prices[15, 1]), 2)
    assert weekly_losers._gross(prices, 2, 15, 20) is None
    assert weekly_losers._gross(prices, 3, 15, 20) == (pytest.approx(prices[20, 3] / prices[15, 3]), 0)


def test_gaps_are_named_for_every_stock_and_never_read_as_a_loss() -> None:
    opens, closes = _prices(6)
    first, end = date(2021, 3, 1), date(2023, 6, 1)
    base = run(opens, closes, first, end)
    assert base["waits"] == base["no_sale"] == []
    last = pd.Timestamp(base["to"])  # the last selling day, from which no open comes for two stocks
    held = [t["stock"] for t in base["trades"] if t["sold"] == base["to"]]
    other = next(s for s in STOCKS if s not in held)
    opens = opens.copy()
    opens.loc[opens.index >= last, [held[0], other]] = np.nan
    opens.loc["2022-05-02", "S005"] = np.nan  # a Monday: S005 is sold a day late, picked or not
    result = run(opens, closes, first, end)
    bought = base["trades"][-1]["bought"]
    assert sorted(result["no_sale"]) == sorted(f"{s} {bought}" for s in (held[0], other))
    assert "S005 2022-05-02 +1" in result["waits"] and min(t["gross"] for t in result["trades"]) > -0.5
    assert len([t for t in result["trades"] if t["sold"] == base["to"]]) == 4


def test_an_odd_open_and_the_other_end_of_the_ranking_are_shown() -> None:
    opens, closes = _prices(6)
    result = run(opens, closes, date(2021, 3, 1), date(2023, 6, 1))
    assert figures(result)["shown_no_mark"]["opens_and_closes_differ"] == []
    trade = result["trades"][100]
    odd = opens.copy()
    odd.loc[trade["bought"], trade["stock"]] *= 0.75  # one wrong open: a rebound that never was
    shown = figures(run(odd, closes, date(2021, 3, 1), date(2023, 6, 1)))
    assert [x.split()[:2] for x in shown["shown_no_mark"]["opens_and_closes_differ"]] == [[trade["stock"], trade["bought"]]]
    assert len(shown["every_trade_pct"]) == shown["trades"]
    able = [s for s in STOCKS]
    week = result["weeks"][10]
    buy = closes.index.get_loc(pd.Timestamp(week["bought"]))
    sale = closes.index.get_loc(pd.Timestamp(result["weeks"][11]["bought"]))
    falls = (closes[able].iloc[buy - 1] / closes[able].iloc[buy - 6]).sort_values()
    gains = opens[able].iloc[sale] / opens[able].iloc[buy] - 1
    assert week["highest_lead_before_costs"] == pytest.approx(gains[falls.index[-5:]].mean() - gains.mean())
    assert week["lead_before_costs"] == pytest.approx(gains[falls.index[:5]].mean() - gains.mean())
    assert week["spy"] == pytest.approx(opens["SPY"].iloc[sale] / opens["SPY"].iloc[buy] - 1)


def test_an_account_at_nothing_trades_no_more() -> None:
    opens, closes = _prices(6)
    fall = pd.Series(0.55 ** np.arange(len(opens)), opens.index)
    lost = [c for c in closes if c != "SPY"]
    opens, closes = opens.copy(), closes.copy()
    opens[lost], closes[lost] = opens[lost].mul(fall, axis=0), closes[lost].mul(fall, axis=0)
    assert run(opens, closes, date(2021, 3, 1), date(2023, 6, 1))["values"]["with_haircut"] == 0.0


def test_the_mark_is_read_on_figures_that_are_not_rounded() -> None:
    weeks = [{"lead": x} for x in (0.0, 1.0)]
    result = {"weeks": weeks, "trades": [{"net": 0.01}], "values": {"with_haircut": 2.0}, "spy_end": 1.0}
    assert weekly_losers.exact(result)["lead_in_errors"] == pytest.approx(1.0)
    assert not _mark({**weekly_losers.exact(result), "lead_in_errors": 1.9951}, test=True)["passed"]


def test_the_mark_needs_every_part() -> None:
    good = {"mean_trade_pct": 0.1, "mean_lead_pct": 0.05, "lead_in_errors": 2.0, "end_value": 2.0, "spy_end_value": 1.0}
    assert _mark(good, test=True)["passed"]
    for name, value in (("mean_trade_pct", 0.0), ("mean_lead_pct", -0.1), ("end_value", 1.0)):
        assert not _mark({**good, name: value}, test=True)["passed"] and not _mark({**good, name: value}, test=False)["passed"]
    assert not _mark({**good, "lead_in_errors": 1.99}, test=True)["passed"]
    assert _mark({**good, "lead_in_errors": 0.1}, test=False)["passed"]


def test_a_real_rebound_is_found_and_a_random_walk_is_not() -> None:
    """The study can say yes: falls that come back pass, and the haircut is what it says."""

    opens, closes = _prices(7)
    result = figures(run(opens, closes, date(2021, 3, 1), date(2023, 6, 1)))
    assert result["lead_in_errors"] < 2.0
    assert result["shown_no_mark"]["mean_lead_pct_before_haircut"] == pytest.approx(result["mean_lead_pct"] + 100 * HAIRCUT, abs=2e-4)
    noise = np.random.default_rng(8).normal(0.0, 0.03, closes.shape)  # prices that swing round a steady line
    noise[:, 0] = 0.0
    closes = pd.DataFrame(100.0 * np.exp(noise), closes.index, closes.columns)
    opens = closes.shift(1).fillna(100.0)
    result = figures(run(opens, closes, date(2021, 3, 1), date(2023, 6, 1)))
    assert _mark(result, test=True)["passed"] and result["lead_in_errors"] > 5


@pytest.fixture(scope="module")
def payloads() -> dict[str, dict]:
    opens, closes = _prices(9, "2020-01-02", "2026-12-24")
    return {name: _payload(opens[name], closes[name], 1.25) for name in closes}


def test_the_loader_reads_the_adjusted_prices_and_the_test_sees_no_later_bar(payloads) -> None:
    opens, closes = _prices(9, "2020-01-02", "2026-12-24")
    got_opens, got_closes, notes = read(payloads, today=NOW.date(), until=date(2023, 12, 1))
    assert got_closes.index[-1] == pd.Timestamp("2023-11-30") and notes["stocks"] == 12 and not notes["left_out"]
    assert np.allclose(got_closes.to_numpy(), closes.loc[:"2023-11-30"].to_numpy())
    assert np.allclose(got_opens.to_numpy(), opens.loc[:"2023-11-30"].to_numpy())
    bad = {**payloads, "S001": {"chart": {"result": None}}}
    assert list(read(bad, today=NOW.date(), until=date(2023, 12, 1))[2]["left_out"]) == ["S001"]
    looked = weekly_losers.check(bad, now=NOW)
    assert (looked["test"]["to"], looked["whole"]["to"]) == ("2023-11-30", "2026-11-30")
    assert list(looked["whole"]["left_out"]) == ["S001"] and looked["whole"]["no_open_on_the_last_day"] == []


def test_the_held_back_period_is_hidden_until_asked(monkeypatch, payloads) -> None:
    with pytest.raises(ValueError, match="only 12 readable stocks"):
        study(payloads, now=NOW)
    monkeypatch.setattr(weekly_losers, "MIN_STOCKS", 10)
    monkeypatch.setattr(weekly_losers, "TEST_FROM", date(2021, 3, 1))
    shown, full = study(payloads, now=NOW), study(payloads, now=NOW, include_held_back=True)
    assert shown["held_back"] == {"hidden": True} and "passed" not in shown and shown["test"] == full["test"]
    assert shown["test"]["to"] == "2023-11-27"  # the week over the boundary is in neither
    assert (full["held_back"]["from"], full["held_back"]["to"]) == ("2023-12-04", "2026-11-30")
    assert full["passed"] == (full["test"]["mark"]["passed"] and full["held_back"]["mark"]["passed"])


def test_the_runner_holds_each_step_to_once_and_in_order(monkeypatch, tmp_path, payloads) -> None:
    names = list(payloads)
    monkeypatch.setattr(runner, "symbols", lambda: [*names, "GONE"])
    monkeypatch.setattr(runner.time, "sleep", lambda seconds: None)
    asked = []

    class Answer:
        def __init__(self, body: bytes) -> None:
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> None:
            return None

        def read(self) -> bytes:
            return self.body

    def urlopen(request, timeout):
        symbol = request.full_url.split("/chart/")[1].split("?")[0]
        asked.append(symbol)
        return Answer(json.dumps(payloads.get(symbol, {"chart": {"result": None}})).encode())

    monkeypatch.setattr(runner.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(weekly_losers, "MIN_STOCKS", 10)
    monkeypatch.setattr(weekly_losers, "TEST_FROM", date(2021, 3, 1))
    log = tmp_path / "log.md"
    log.write_text("")
    clean = {"commit": "abc", "clean": True}
    monkeypatch.setattr(runner, "LOG", log)
    monkeypatch.setattr(runner, "datetime", _Clock)
    monkeypatch.setattr(runner, "code_state", lambda: clean)
    monkeypatch.setattr(runner, "same_study_code", lambda commit: commit == "abc")

    def step(name: str) -> int:
        monkeypatch.setattr("sys.argv", ["x", name, "--dir", str(tmp_path)])
        return runner.main()

    assert step("fetch") == 0 and step("fetch") == 6
    assert asked.count("GONE") == 3 and asked.count("S001") == 1
    assert step("test") == 9
    log.write_text(runner._sha(tmp_path / "manifest.json"))
    monkeypatch.setattr(runner, "code_state", lambda: {**clean, "clean": False})
    assert step("test") == 8
    monkeypatch.setattr(runner, "code_state", lambda: clean)
    assert step("held-back") == 2 and step("test") == 0 and step("test") == 4
    assert json.loads((tmp_path / "report_test.json").read_text())["held_back"] == {"hidden": True}
    assert step("held-back") == 2
    log.write_text(log.read_text() + runner._sha(tmp_path / "report_test.json"))
    monkeypatch.setattr(runner, "same_study_code", lambda commit: False)
    assert step("held-back") == 10
    monkeypatch.setattr(runner, "same_study_code", lambda commit: commit == "abc")
    kept = (tmp_path / "raw" / "S001.json").read_bytes()
    (tmp_path / "raw" / "S001.json").write_bytes(kept + b" ")
    with pytest.raises(ValueError, match="not the ones in the manifest"):
        step("held-back")
    (tmp_path / "raw" / "S001.json").write_bytes(kept)
    assert step("held-back") == 0 and step("held-back") == 7


class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW
