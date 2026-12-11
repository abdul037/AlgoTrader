"""The event study of the drift after an earnings surprise (roadmap stage 3, candidate 3;
app/research/earnings_drift.py). Research only.

The rule is pinned as fixed in OPS_LOG on 2026-12-11 before any outcome was seen: which session
a report is known on, the entry and exit closes, the costs, the baseline that stands in for
the stocks being survivors, the quarter as the unit of the error range, the two periods and the
mark. Made-up prices and reports, worked out by hand.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.dashboard import scorecard
from app.data import yfinance_loader
from app.main import create_app
from app.research import earnings_drift
from app.research.earnings_drift import (
    HOLD_SESSIONS,
    collect,
    coverage,
    known_place,
    net_return,
    study,
)
from tests.conftest import make_settings
from tests.test_fund_trend import _frame

NOW = datetime(2026, 12, 11, 7, 0, tzinfo=UTC)
DAYS = pd.bdate_range("2021-01-04", "2026-12-10")


def _stamp(text: str) -> pd.Timestamp:
    return pd.Timestamp(text, tz="America/New_York").tz_convert("UTC")


def _reports(rows: list[tuple[str, float | None]]) -> pd.DataFrame:
    return pd.DataFrame(
        {"at": [_stamp(text) for text, _ in rows], "surprise_pct": [np.nan if value is None else value for _, value in rows]}
    )


def _prices(closes) -> pd.DataFrame:
    return _frame(pd.Series(np.asarray(closes, dtype=float), index=DAYS))


def _walk(seed: int, drift: float = 0.0004) -> np.ndarray:
    return 100.0 * np.exp(np.cumsum(np.random.RandomState(seed).normal(drift, 0.012, len(DAYS))))


# --------------------------------------------------------------------------- what was fixed


def test_the_numbers_are_the_ones_fixed_before_the_test() -> None:
    assert (earnings_drift.THRESHOLD_PCT, HOLD_SESSIONS, earnings_drift.STAKE_USD) == (5.0, 15, 1_000.0)
    assert earnings_drift.MIN_TEST_EVENTS == 200 and earnings_drift.BENCHMARK == "SPY"
    assert pd.Timestamp("2023-12-01") == earnings_drift.HELD_BACK_FROM_DAY
    assert (earnings_drift.FEE_USD, earnings_drift.COST_BPS) == (1.0, 5.0)


def test_the_session_a_report_is_known_on() -> None:
    sessions = pd.DatetimeIndex(DAYS)
    place = {day: index for index, day in enumerate(sessions)}
    wed, thu, fri, mon = (pd.Timestamp(day) for day in ("2022-03-09", "2022-03-10", "2022-03-11", "2022-03-14"))
    assert known_place(_stamp("2022-03-09 08:00"), sessions) == place[wed]  # before the open: that session
    assert known_place(_stamp("2022-03-09 09:00"), sessions) == place[wed]
    assert known_place(_stamp("2022-03-09 12:00"), sessions) == place[wed]  # during it: that session
    assert known_place(_stamp("2022-03-09 16:00"), sessions) == place[thu]  # at the close or after: the next
    assert known_place(_stamp("2022-03-09 17:00"), sessions) == place[thu]
    assert known_place(_stamp("2022-03-09 00:00"), sessions) == place[thu]  # no time given: the next
    assert known_place(_stamp("2022-03-11 16:00"), sessions) == place[mon]  # Friday evening: Monday
    assert known_place(_stamp("2022-03-12 08:00"), sessions) == place[mon]  # a Saturday: Monday
    assert known_place(_stamp("2022-03-11 08:00"), sessions) == place[fri]
    assert known_place(_stamp("2026-12-10 16:00"), sessions) is None  # its session is not in the data yet


def test_what_a_thousand_dollars_returns_after_both_sides_costs() -> None:
    bought = (1000.0 - 1.0) / 1.0005
    proceeds = bought * 110.0 / 100.0
    assert net_return(100.0, 110.0) == pytest.approx((proceeds - 1.0 - proceeds * 0.0005) / 1000.0 - 1.0)
    assert net_return(100.0, 110.0) == pytest.approx(0.0968016, abs=1e-6)
    assert net_return(100.0, 100.0) == pytest.approx(-0.0029985, abs=1e-6)  # a flat trade costs about 0.3%
    assert list(net_return(np.array([100.0, 50.0]), np.array([110.0, 50.0]))) == pytest.approx([0.0968016, -0.0029985], abs=1e-6)


# --------------------------------------------------------------------------- events


def test_an_event_enters_at_the_close_of_the_known_session_and_leaves_fifteen_sessions_on() -> None:
    closes = _walk(1)
    spy = _walk(2)
    after_close = "2022-03-09 16:00"  # known on the 10th
    before_open = "2022-06-15 08:00"  # known on the 15th
    reports = {"AAA": _reports([(after_close, 7.5), (before_open, 5.0), ("2022-09-14 16:00", 4.99),
                                ("2022-12-14 16:00", -9.0), ("2027-01-20 16:00", None)])}
    events, _ = collect({"AAA": _prices(closes), "SPY": _prices(spy)}, reports, NOW)
    place = {day: index for index, day in enumerate(DAYS)}
    first, second = place[pd.Timestamp("2022-03-10")], place[pd.Timestamp("2022-06-15")]
    assert [(event["symbol"], event["entry"], event["period"]) for event in events] == [
        ("AAA", DAYS[first], "test"), ("AAA", DAYS[second], "test"),
    ]  # 4.99 is under the threshold, a miss is not an event, a report to come has no figure
    assert events[0]["net"] == pytest.approx(net_return(closes[first], closes[first + 15]))
    assert events[0]["spy"] == pytest.approx(net_return(spy[first], spy[first + 15]))
    assert events[1]["net"] == pytest.approx(net_return(closes[second], closes[second + 15]))
    # The report day's own move is never in it: change the closes up to the entry session's
    # eve and the event's return is the same.
    moved = closes.copy()
    moved[:first] *= 3.0
    again, _ = collect({"AAA": _prices(moved), "SPY": _prices(spy)}, reports, NOW)
    assert again[0]["net"] == pytest.approx(events[0]["net"])


def test_an_event_too_recent_to_have_its_exit_and_a_repeated_row_are_left_out() -> None:
    prices = {"AAA": _prices(_walk(1)), "SPY": _prices(_walk(2))}
    recent = DAYS[-10].strftime("%Y-%m-%d") + " 08:00"
    reports = {"AAA": _reports([("2022-03-09 16:00", 9.0), ("2022-03-09 17:00", 30.0), (recent, 12.0)])}
    events, _ = collect(prices, reports, NOW)
    assert len(events) == 1 and events[0]["entry"] == pd.Timestamp("2022-03-10")


def test_the_baseline_is_the_same_stocks_mean_window_return_over_the_part_its_reports_cover() -> None:
    closes = _walk(3)
    closes[:200] = closes[:200] * np.linspace(5.0, 1.0, 200)  # wild early years, before any report
    reports = {"AAA": _reports([("2022-03-09 16:00", 1.0), ("2023-06-14 16:00", 8.0), ("2024-06-12 16:00", 6.0)])}
    events, baselines = collect({"AAA": _prices(closes), "SPY": _prices(_walk(2))}, reports, NOW)
    place = {day: index for index, day in enumerate(DAYS)}
    first = place[pd.Timestamp("2022-03-10")]  # the first report's entry session, though it is no event
    split = int(pd.DatetimeIndex(DAYS).searchsorted(pd.Timestamp("2023-12-01")))
    windows = [net_return(closes[i], closes[i + 15]) for i in range(len(closes) - 15)]
    assert baselines["AAA"]["test"] == pytest.approx(np.mean(windows[first:split]))
    assert baselines["AAA"]["held_back"] == pytest.approx(np.mean(windows[split:]))
    assert baselines["AAA"]["test"] != pytest.approx(np.mean(windows[:split]))  # the early years are out
    assert [(event["period"], event["baseline"]) for event in events] == [
        ("test", baselines["AAA"]["test"]), ("held_back", baselines["AAA"]["held_back"]),
    ]


# --------------------------------------------------------------------------- figures and mark


def _event(entry: str, net: float, baseline: float = 0.0, spy: float = 0.0, symbol: str = "AAA") -> dict:
    return {"symbol": symbol, "entry": pd.Timestamp(entry), "period": "test", "net": net, "spy": spy, "baseline": baseline}


def test_the_quarter_is_the_unit_of_the_error_range() -> None:
    # Three events in one quarter (excess 1%, 2%, 3%) and one in the next (6%): the figure is
    # the mean of the two quarters' means, 4%, not the four events' mean, 3%.
    events = [_event("2022-01-10", 0.01), _event("2022-02-10", 0.02), _event("2022-03-10", 0.03), _event("2022-04-11", 0.06)]
    figures = earnings_drift._period(events, test=True)
    error = math.sqrt(((0.02 - 0.04) ** 2 + (0.06 - 0.04) ** 2) / 1 / 2)
    assert figures["excess_pct"] == {
        "mean": 4.0, "low": round(100 * (0.04 - 1.96 * error), 3), "high": round(100 * (0.04 + 1.96 * error), 3),
        "mean_over_events": 3.0,
    }
    assert (figures["events"], figures["quarters"], figures["symbols"]) == (4, 2, 1)
    assert (figures["from"], figures["to"], figures["share_of_events_gaining"]) == ("2022-01-10", "2022-04-11", 1.0)
    # The excess is the net return less the stock's own baseline.
    lifted = earnings_drift._period([_event("2022-01-10", 0.05, baseline=0.02)], test=True)
    assert lifted["excess_pct"]["mean"] == 3.0 and lifted["excess_pct"]["low"] is None


def _many(count: int, net: float, *, spy: float, noise: float = 0.002) -> list[dict]:
    rng = np.random.RandomState(7)
    entries = pd.bdate_range("2015-01-05", periods=count, freq="7B")
    return [_event(str(day.date()), net + rng.normal(0, noise), spy=spy, symbol=f"S{i % 9}") for i, day in enumerate(entries)]


def test_the_test_periods_mark_needs_enough_events_a_range_above_zero_and_more_than_spy() -> None:
    good = earnings_drift._period(_many(240, 0.02, spy=0.01), test=True)
    assert good["mark"] == {"enough_events": True, "excess_range_above_zero": True, "above_spy": True, "passed": True}
    few = earnings_drift._period(_many(199, 0.02, spy=0.01), test=True)["mark"]
    assert few == {"enough_events": False, "excess_range_above_zero": True, "above_spy": True, "passed": False}
    behind = earnings_drift._period(_many(240, 0.02, spy=0.03), test=True)["mark"]
    assert behind == {"enough_events": True, "excess_range_above_zero": True, "above_spy": False, "passed": False}
    noisy = earnings_drift._period(_many(240, 0.0005, spy=-0.01, noise=0.05), test=True)["mark"]
    assert noisy["excess_range_above_zero"] is False and noisy["passed"] is False


def test_the_held_back_periods_mark_needs_a_positive_excess_and_more_than_spy() -> None:
    assert earnings_drift._period(_many(30, 0.02, spy=0.01), test=False)["mark"] == {
        "excess_positive": True, "above_spy": True, "passed": True,
    }
    assert earnings_drift._period(_many(30, -0.01, spy=-0.02), test=False)["mark"] == {
        "excess_positive": False, "above_spy": True, "passed": False,
    }
    assert earnings_drift._period(_many(30, 0.02, spy=0.03), test=False)["mark"]["passed"] is False
    assert earnings_drift._period([], test=False) == {"events": 0, "mark": {"passed": False}}


# --------------------------------------------------------------------------- study and probe


def _universe(symbols=("AAA", "BBB", "CCC")):
    prices = {symbol: _prices(_walk(10 + index)) for index, symbol in enumerate(symbols)}
    prices["SPY"] = _prices(_walk(2))
    quarters = pd.date_range("2021-03-10", "2026-09-10", freq="QS-MAR") + pd.Timedelta(days=9)
    reports = {}
    for index, symbol in enumerate(symbols):
        rng = np.random.RandomState(40 + index)
        rows = [(f"{day.date()} 16:00", float(rng.choice([8.0, 6.0, 2.0, -4.0]))) for day in quarters]
        reports[symbol] = _reports(rows)
    return prices, reports


def test_the_held_back_period_is_hidden_unless_asked_for() -> None:
    prices, reports = _universe()
    shown = study(prices, reports, {"ZZZ": "TimeoutError: slow"}, now=NOW)
    assert set(shown) == {"computed_at", "research_only", "rule", "symbols", "failed", "test", "held_back"}
    assert shown["held_back"] == {"hidden": True, "from": "2023-12-01"}
    assert shown["symbols"] == ["AAA", "BBB", "CCC"] and shown["failed"] == {"ZZZ": "TimeoutError: slow"}
    assert shown["test"]["to"] < "2023-12-01" and shown["test"]["events"] > 5
    later = {}
    for symbol, frame in prices.items():
        moved = frame.copy()
        after = moved["timestamp"] > pd.Timestamp("2024-01-05", tz="UTC")
        moved.loc[after, "close"] = moved.loc[after, "close"] * 1.7
        later[symbol] = moved
    # Windows entered before 2023-12 end within 15 sessions: prices from January on cannot
    # change the default answer.
    assert study(later, reports, {"ZZZ": "TimeoutError: slow"}, now=NOW) == shown

    full = study(prices, reports, {}, now=NOW, include_held_back=True)
    json.dumps(full, allow_nan=False)
    assert full["test"] == shown["test"]
    assert full["held_back"]["from"] >= "2023-12-01" and full["held_back"]["events"] > 3
    assert full["passed"] is (full["test"]["mark"]["passed"] and full["held_back"]["mark"]["passed"])
    assert full["test"]["mark"]["enough_events"] is False  # a made-up universe of three


def test_the_probe_gives_counts_and_dates_and_no_outcome() -> None:
    prices, reports = _universe()
    probe = coverage(prices, reports, {"ZZZ": "TimeoutError: slow"}, NOW)
    full = study(prices, reports, {}, now=NOW, include_held_back=True)
    assert probe["probe"] is True and probe["failed"] == {"ZZZ": "TimeoutError: slow"}
    assert probe["totals"]["events_test"] == full["test"]["events"]
    assert probe["totals"]["events_held_back"] == full["held_back"]["events"]
    assert probe["totals"]["symbols"] == 3 and probe["enough_for_the_test"] is False
    one = probe["symbols"]["AAA"]
    assert set(one) == {
        "reports", "first_report", "last_report", "with_a_time", "events", "events_test", "events_held_back",
        "prices_first", "prices_last",
    }
    assert one["reports"] == one["with_a_time"] == len(reports["AAA"]) and one["prices_last"] == "2026-12-10"
    text = json.dumps(probe)
    assert not any(word in text for word in ("return", "excess", "surprise", "pct", "net"))


def test_the_study_refuses_a_stale_benchmark_and_skips_a_stock_without_reports() -> None:
    prices, reports = _universe()
    with pytest.raises(ValueError, match="days ago"):
        study(prices, reports, {}, now=datetime(2027, 1, 5, tzinfo=UTC))
    with pytest.raises(ValueError, match="no history for SPY"):
        study({k: v for k, v in prices.items() if k != "SPY"}, reports, {}, now=NOW)
    reports["BBB"] = _reports([("2027-02-01 16:00", None)])  # nothing reported yet
    assert study(prices, reports, {}, now=NOW)["test"]["symbols"] == 2


# --------------------------------------------------------------------------- the loader


def test_the_loader_reads_yahoos_table_into_stamps_and_surprises(monkeypatch) -> None:
    index = pd.DatetimeIndex(["2025-10-30 16:00", "2025-07-22 08:00"], tz="America/New_York", name="Earnings Date")
    table = pd.DataFrame({"EPS Estimate": [2.97, 1.73], "Reported EPS": [np.nan, 1.54], "Surprise(%)": [np.nan, -10.88]}, index=index)
    asked = []

    def ticker(symbol):
        asked.append(symbol)
        return SimpleNamespace(get_earnings_dates=lambda limit: table)

    monkeypatch.setattr(yfinance_loader.yf, "Ticker", ticker)
    out = yfinance_loader.load_yfinance_earnings("brk.b", limit=100)
    assert asked == ["BRK-B"] and list(out.columns) == ["at", "surprise_pct"]
    assert list(out["at"]) == [pd.Timestamp("2025-07-22 12:00", tz="UTC"), pd.Timestamp("2025-10-30 20:00", tz="UTC")]
    assert out["surprise_pct"].iloc[0] == -10.88 and math.isnan(out["surprise_pct"].iloc[1])
    # A table without a time zone is New York's.
    table.index = table.index.tz_localize(None)
    assert list(yfinance_loader.load_yfinance_earnings("AAA")["at"]) == list(out["at"])
    with pytest.raises(ValueError, match="no surprise column"):
        monkeypatch.setattr(yfinance_loader.yf, "Ticker", lambda s: SimpleNamespace(get_earnings_dates=lambda limit: table[["EPS Estimate"]]))
        yfinance_loader.load_yfinance_earnings("AAA")
    monkeypatch.setattr(yfinance_loader.yf, "Ticker", lambda s: SimpleNamespace(get_earnings_dates=lambda limit: None))
    with pytest.raises(ValueError, match="no earnings dates"):
        yfinance_loader.load_yfinance_earnings("AAA")


# --------------------------------------------------------------------------- the route


def test_the_route_probes_fetches_within_bounds_and_touches_no_database(tmp_path, monkeypatch) -> None:
    today = str(pd.Timestamp.now(tz="America/New_York").date())
    days = pd.bdate_range("2021-01-04", today)
    symbols = ["AAA", "BBB", "CCC", "DDD", "EEE"]

    def frame(seed):
        closes = 100.0 * np.exp(np.cumsum(np.random.RandomState(seed).normal(0.0004, 0.012, len(days))))
        return _frame(pd.Series(closes, index=days))

    prices = {symbol: frame(index) for index, symbol in enumerate([*symbols, "SPY"])}
    reports = _reports([("2022-03-09 16:00", 9.0), ("2023-03-08 16:00", 7.0), ("2024-03-06 16:00", 6.0)])
    price_calls, report_calls, broken = [], [], {"BBB", "CCC", "DDD"}

    def price_loader(symbol, **kwargs):
        price_calls.append(symbol)
        assert kwargs == {"period": "max", "interval": "1d", "auto_adjust": True}
        return prices[symbol]

    def report_loader(symbol, **kwargs):
        report_calls.append(symbol)
        assert kwargs == {"limit": 100}
        if symbol in broken:
            raise RuntimeError("Too Many Requests")
        return reports

    monkeypatch.setattr(scorecard, "_fund_loader", lambda: price_loader)
    monkeypatch.setattr(scorecard, "_earnings_loader", lambda: report_loader)
    monkeypatch.setattr(scorecard, "_earnings_data", {"at": 0.0, "prices": {}, "reports": {}, "failed": {}})
    universe = [*symbols[:2], "QQQ", *symbols[2:], "GLD"]  # funds report no earnings: never fetched
    off = TestClient(create_app(settings=make_settings(tmp_path / "off"), enable_background_jobs=False))
    assert off.get("/scorecard/earnings-drift", params={"probe": "1"}).status_code == 404
    app = create_app(
        settings=make_settings(tmp_path, scorecard_token="k", market_universe_symbols=universe, market_universe_limit=50),
        enable_background_jobs=False,
    )
    client = TestClient(app)
    assert client.get("/scorecard/earnings-drift", params={"key": "wrong"}).status_code == 403
    assert price_calls == []
    opened = []
    connect = app.state.db.connect
    monkeypatch.setattr(app.state.db, "connect", lambda *args, **kwargs: opened.append(1) or connect(*args, **kwargs))

    probe = client.get("/scorecard/earnings-drift", params={"key": "k", "probe": "1"}).json()["d"]
    assert probe["universe"] == symbols and probe["probe"] is True
    # SPY and AAA came; BBB, CCC and DDD failed in a row, so EEE was not tried this time.
    assert price_calls == ["SPY", "AAA", "BBB", "CCC", "DDD"] and report_calls == ["AAA", "BBB", "CCC", "DDD"]
    assert list(probe["symbols"]) == ["AAA"]
    assert probe["failed"] == {
        "BBB": "RuntimeError: Too Many Requests", "CCC": "RuntimeError: Too Many Requests",
        "DDD": "RuntimeError: Too Many Requests", "EEE": "not tried yet: the fetch stopped before it",
    }
    assert "test" not in probe and "held_back" not in probe

    broken.clear()  # Yahoo answers again: the next call fetches only what is missing
    answer = client.get("/scorecard/earnings-drift", params={"key": "k"}).json()["d"]
    assert price_calls[5:] == ["EEE"] and report_calls[4:] == ["BBB", "CCC", "DDD", "EEE"]
    assert answer["symbols"] == symbols and answer["failed"] == {} and answer["held_back"] == {"hidden": True, "from": "2023-12-01"}
    full = client.get("/scorecard/earnings-drift", params={"key": "k", "held_back": "1"}).json()["d"]
    assert full["held_back"]["events"] == 5 and full["test"] == answer["test"] and len(price_calls) == 6
    assert opened == []  # no database connection in any of it
    client.get("/scorecard/earnings-drift", params={"key": "k", "probe": "1", "refresh": "1"})
    assert len(price_calls) == 12
