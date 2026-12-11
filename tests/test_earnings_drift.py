"""The event study of the drift after an earnings surprise (roadmap stage 3, candidate 3;
app/research/earnings_drift.py). Research only.

The rule is pinned as fixed in OPS_LOG on 2026-12-11 before any outcome was seen: which session
a report is known on, the entry and exit closes, the costs, the baseline that stands in for
the stocks being survivors, the quarter as the unit of the error range, the two periods and the
mark; and the readings added after the independent review (closed sessions only, no event
before the first bar, the earlier of two rows, one share class a company, a probe that gathers
and a study that never fetches). Made-up prices and reports, worked out by hand.
"""

from __future__ import annotations

import json
import math
import time as clock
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
    closes_of,
    collect,
    coverage,
    known_place,
    net_return,
    one_class_a_company,
    study,
)
from tests.conftest import make_settings
from tests.test_fund_trend import _frame

NOW = datetime(2026, 12, 11, 7, 0, tzinfo=UTC)  # a Friday before the open: the 10th is the last close
DAYS = pd.bdate_range("2021-01-04", "2026-12-10")
PLACE = {day: index for index, day in enumerate(DAYS)}


def _stamp(text: str) -> pd.Timestamp:
    return pd.Timestamp(text, tz="America/New_York").tz_convert("UTC")


def _reports(rows: list[tuple[str, float | None]]) -> pd.DataFrame:
    return pd.DataFrame(
        {"at": [_stamp(text) for text, _ in rows], "surprise_pct": [np.nan if value is None else value for _, value in rows]}
    )


def _prices(closes, days=DAYS) -> pd.DataFrame:
    return _frame(pd.Series(np.asarray(closes, dtype=float), index=days))


def _walk(seed: int, drift: float = 0.0004, days=DAYS) -> np.ndarray:
    return 100.0 * np.exp(np.cumsum(np.random.RandomState(seed).normal(drift, 0.012, len(days))))


# --------------------------------------------------------------------------- what was fixed


def test_the_numbers_are_the_ones_fixed_before_the_test() -> None:
    assert (earnings_drift.THRESHOLD_PCT, HOLD_SESSIONS, earnings_drift.STAKE_USD) == (5.0, 15, 1_000.0)
    assert earnings_drift.MIN_TEST_EVENTS == 200 and earnings_drift.BENCHMARK == "SPY"
    assert pd.Timestamp("2023-12-01") == earnings_drift.HELD_BACK_FROM_DAY
    assert (earnings_drift.FEE_USD, earnings_drift.COST_BPS) == (1.0, 5.0)


def test_one_share_class_a_company() -> None:
    assert one_class_a_company(["AAPL", "GOOG", "MSFT", "GOOGL"]) == ["AAPL", "MSFT", "GOOGL"]
    assert one_class_a_company(["AAPL", "GOOG"]) == ["AAPL", "GOOG"]  # alone, it stays


def test_the_session_a_report_is_known_on() -> None:
    sessions = pd.DatetimeIndex(DAYS)
    wed, thu, fri, mon = (PLACE[pd.Timestamp(day)] for day in ("2022-03-09", "2022-03-10", "2022-03-11", "2022-03-14"))
    assert known_place(_stamp("2022-03-09 08:00"), sessions) == wed  # before the open: that session
    assert known_place(_stamp("2022-03-09 09:00"), sessions) == wed
    assert known_place(_stamp("2022-03-09 12:00"), sessions) == wed  # during it: that session
    assert known_place(_stamp("2022-03-09 16:00"), sessions) == thu  # at the close or after: the next
    assert known_place(_stamp("2022-03-09 17:00"), sessions) == thu
    assert known_place(_stamp("2022-03-09 00:00"), sessions) == thu  # no time given: the next
    assert known_place(_stamp("2022-03-11 16:00"), sessions) == mon  # Friday evening: Monday
    assert known_place(_stamp("2022-03-12 08:00"), sessions) == mon  # a Saturday: Monday
    assert known_place(_stamp("2022-03-11 08:00"), sessions) == fri
    # In summer too (the stamp is New York clock time whatever the offset).
    assert known_place(_stamp("2022-07-13 16:00"), sessions) == PLACE[pd.Timestamp("2022-07-14")]
    assert known_place(_stamp("2022-07-13 08:00"), sessions) == PLACE[pd.Timestamp("2022-07-13")]
    assert known_place(_stamp("2026-12-10 16:00"), sessions) is None  # its session is not in the data yet
    # A report older than the stock's first bar is not moved onto that bar.
    assert known_place(_stamp("2020-11-04 16:00"), sessions) is None
    assert known_place(_stamp("2021-01-04 08:00"), sessions) == 0


def test_only_sessions_before_the_day_of_the_call_are_closes() -> None:
    frame = _prices(_walk(1))
    assert closes_of(frame, "AAA", NOW).index[-1] == pd.Timestamp("2026-12-10")
    # Called during the 10th's session, the 10th's bar is a price in progress, not a close.
    during = datetime(2026, 12, 10, 17, 0, tzinfo=UTC)
    assert closes_of(frame, "AAA", during).index[-1] == pd.Timestamp("2026-12-09")
    late_evening_new_york = datetime(2026, 12, 11, 3, 0, tzinfo=UTC)  # still the 10th there
    assert closes_of(frame, "AAA", late_evening_new_york).index[-1] == pd.Timestamp("2026-12-09")
    with pytest.raises(ValueError, match="AAA has 15 closed sessions"):
        closes_of(_prices(_walk(1)[:16], DAYS[:16]), "AAA", datetime(2021, 1, 25, 15, 0, tzinfo=UTC))


def test_what_a_thousand_dollars_returns_after_both_sides_costs() -> None:
    bought = (1000.0 - 1.0) / 1.0005
    proceeds = bought * 110.0 / 100.0
    assert net_return(100.0, 110.0) == pytest.approx((proceeds - 1.0 - proceeds * 0.0005) / 1000.0 - 1.0)
    assert net_return(100.0, 110.0) == pytest.approx(0.0968016, abs=1e-6)
    assert net_return(100.0, 100.0) == pytest.approx(-0.0029985, abs=1e-6)  # a flat trade costs about 0.3%
    assert list(net_return(np.array([100.0, 50.0]), np.array([110.0, 50.0]))) == pytest.approx([0.0968016, -0.0029985], abs=1e-6)


# --------------------------------------------------------------------------- events


def test_an_event_enters_at_the_close_of_the_known_session_and_leaves_fifteen_sessions_on() -> None:
    closes, spy = _walk(1), _walk(2)
    reports = {"AAA": _reports([("2022-03-09 16:00", 7.5), ("2022-06-15 08:00", 5.0), ("2022-09-14 16:00", 4.99),
                                ("2022-12-14 16:00", -9.0), ("2027-01-20 16:00", None)])}
    events, _, left_out = collect({"AAA": _prices(closes), "SPY": _prices(spy)}, reports, NOW)
    first, second = PLACE[pd.Timestamp("2022-03-10")], PLACE[pd.Timestamp("2022-06-15")]
    assert left_out == {}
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
    again, _, _ = collect({"AAA": _prices(moved), "SPY": _prices(spy)}, reports, NOW)
    assert again[0]["net"] == pytest.approx(events[0]["net"])


def test_which_reports_are_not_events() -> None:
    prices = {"AAA": _prices(_walk(1)), "SPY": _prices(_walk(2))}
    recent = DAYS[-10].strftime("%Y-%m-%d") + " 08:00"  # too recent: its exit session is not there yet
    edge = DAYS[-16].strftime("%Y-%m-%d") + " 08:00"  # the newest that has one
    rows = [
        ("2022-03-09 17:00", 30.0), ("2022-03-09 16:00", 9.0),  # two rows, one entry session: the earlier counts
        ("2020-06-10 16:00", 50.0),  # before the first bar
        (recent, 12.0), (edge, 6.0),
        ("2027-02-03 16:00", 40.0),  # stamped after the call: not a report made, whatever its figure
    ]
    reports = {"AAA": _reports(rows)}
    events, baselines, _ = collect(prices, reports, NOW)
    assert [event["entry"] for event in events] == [pd.Timestamp("2022-03-10"), DAYS[-16]]
    probe = coverage(prices, reports, {}, NOW)
    assert probe["symbols"]["AAA"]["events"] == 2 and probe["symbols"]["AAA"]["reports"] == 5
    # The kept row of the pair is the 16:00 one (9%), not the later 30%: with a threshold
    # between them only the later would be an event.
    assert earnings_drift._places(reports["AAA"], pd.DatetimeIndex(DAYS), NOW)[0] == (PLACE[pd.Timestamp("2022-03-10")], 9.0)
    # Rows in any order give the same events.
    shuffled = {"AAA": reports["AAA"].iloc[::-1].reset_index(drop=True)}
    assert [e["entry"] for e in collect(prices, shuffled, NOW)[0]] == [e["entry"] for e in events]
    # The baseline starts at the first report that has a session (2022-03-10), not at the 2020 one.
    windows = [net_return(a, b) for a, b in zip(_walk(1)[:-15], _walk(1)[15:], strict=True)]
    split = int(pd.DatetimeIndex(DAYS).searchsorted(pd.Timestamp("2023-12-01")))
    assert baselines["AAA"]["test"] == pytest.approx(np.mean(windows[PLACE[pd.Timestamp("2022-03-10")] : split]))


def test_an_event_without_an_spy_close_on_both_days_is_dropped() -> None:
    closes = _walk(1)
    reports = {"AAA": _reports([("2022-03-09 16:00", 9.0), ("2022-06-15 08:00", 9.0)])}
    exit_day = DAYS[PLACE[pd.Timestamp("2022-03-10")] + 15]
    spy_days = DAYS.drop(exit_day)
    prices = {"AAA": _prices(closes), "SPY": _prices(_walk(2, days=spy_days), spy_days)}
    events, _, _ = collect(prices, reports, NOW)
    assert [event["entry"] for event in events] == [pd.Timestamp("2022-06-15")]
    assert coverage(prices, reports, {}, NOW)["symbols"]["AAA"]["events"] == 1  # the probe counts the same


def test_the_baseline_is_the_same_stocks_mean_window_return_over_the_part_its_reports_cover() -> None:
    closes = _walk(3)
    closes[:200] = closes[:200] * np.linspace(5.0, 1.0, 200)  # wild early years, before any report
    reports = {"AAA": _reports([("2022-03-09 16:00", 1.0), ("2023-06-14 16:00", 8.0), ("2024-06-12 16:00", 6.0)])}
    events, baselines, _ = collect({"AAA": _prices(closes), "SPY": _prices(_walk(2))}, reports, NOW)
    first = PLACE[pd.Timestamp("2022-03-10")]  # the first report's entry session, though it is no event
    split = int(pd.DatetimeIndex(DAYS).searchsorted(pd.Timestamp("2023-12-01")))
    windows = [net_return(closes[i], closes[i + 15]) for i in range(len(closes) - 15)]
    assert baselines["AAA"]["test"] == pytest.approx(np.mean(windows[first:split]))
    assert baselines["AAA"]["held_back"] == pytest.approx(np.mean(windows[split:]))
    assert baselines["AAA"]["test"] != pytest.approx(np.mean(windows[:split]))  # the early years are out
    assert [(event["period"], event["baseline"]) for event in events] == [
        ("test", baselines["AAA"]["test"]), ("held_back", baselines["AAA"]["held_back"]),
    ]


def test_the_period_is_decided_by_the_entry_day() -> None:
    prices = {"AAA": _prices(_walk(1)), "SPY": _prices(_walk(2))}
    # Entered Thursday 2023-11-30 (its exit is in late December): test period.
    # Entered Friday 2023-12-01: held back, in the study and in the probe's counts.
    reports = {"AAA": _reports([("2023-11-30 08:00", 9.0), ("2023-12-01 08:00", 9.0)])}
    events, _, _ = collect(prices, reports, NOW)
    assert [(str(event["entry"].date()), event["period"]) for event in events] == [
        ("2023-11-30", "test"), ("2023-12-01", "held_back"),
    ]
    one = coverage(prices, reports, {}, NOW)["symbols"]["AAA"]
    assert (one["events_test"], one["events_held_back"]) == (1, 1)


def test_a_stock_whose_history_cannot_be_read_is_left_out_and_listed() -> None:
    bad = _walk(5)
    bad[300] = 0.0
    prices = {"AAA": _prices(_walk(1)), "BAD": _prices(bad), "SPY": _prices(_walk(2))}
    reports = {symbol: _reports([("2022-03-09 16:00", 9.0)]) for symbol in ("AAA", "BAD")}
    events, baselines, left_out = collect(prices, reports, NOW)
    assert list(baselines) == ["AAA"] and left_out == {"BAD": "history has a close at or below zero"}
    probe = coverage(prices, reports, {}, NOW)
    assert list(probe["symbols"]) == ["AAA"] and probe["left_out"] == left_out
    assert study(prices, reports, {}, now=NOW)["left_out"] == left_out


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
    # The same quarter of another year is another quarter.
    years = earnings_drift._period([_event("2022-01-10", 0.01), _event("2023-01-10", 0.03), _event("2023-02-10", 0.05)], test=True)
    assert years["quarters"] == 2 and years["excess_pct"]["mean"] == 2.5 and years["excess_pct"]["mean_over_events"] == 3.0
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
    assert earnings_drift._period(_many(200, 0.02, spy=0.01), test=True)["mark"]["enough_events"] is True  # 200 is enough
    few = earnings_drift._period(_many(199, 0.02, spy=0.01), test=True)["mark"]
    assert few == {"enough_events": False, "excess_range_above_zero": True, "above_spy": True, "passed": False}
    behind = earnings_drift._period(_many(240, 0.02, spy=0.03), test=True)["mark"]
    assert behind == {"enough_events": True, "excess_range_above_zero": True, "above_spy": False, "passed": False}
    # A mean above zero is not enough: the whole range must be.
    noisy = earnings_drift._period(_many(240, 0.004, spy=-0.01, noise=0.08), test=True)
    assert noisy["excess_pct"]["mean"] > 0 > noisy["excess_pct"]["low"]
    assert noisy["mark"]["excess_range_above_zero"] is False and noisy["mark"]["passed"] is False


def test_the_held_back_periods_mark_needs_a_positive_excess_by_quarters_and_more_than_spy() -> None:
    assert earnings_drift._period(_many(30, 0.02, spy=0.01), test=False)["mark"] == {
        "excess_positive": True, "above_spy": True, "passed": True,
    }
    assert earnings_drift._period(_many(30, -0.01, spy=-0.02), test=False)["mark"] == {
        "excess_positive": False, "above_spy": True, "passed": False,
    }
    assert earnings_drift._period(_many(30, 0.02, spy=0.03), test=False)["mark"]["passed"] is False
    assert earnings_drift._period([], test=False) == {"events": 0, "mark": {"passed": False}}
    # Equal to SPY is not above it.
    level = earnings_drift._period([_event("2024-01-10", 0.02, spy=0.02), _event("2024-04-10", 0.02, spy=0.02)], test=False)
    assert level["mark"] == {"excess_positive": True, "above_spy": False, "passed": False}
    # The excess the mark reads is the quarters' mean: three poor events in one quarter and one
    # fine one in another are +1% by quarters (and -0.75% by events).
    by_quarter = [_event("2024-01-10", -0.02, spy=-0.05), _event("2024-02-12", -0.02, spy=-0.05),
                  _event("2024-03-11", -0.02, spy=-0.05), _event("2024-04-10", 0.04, spy=-0.05)]
    figures = earnings_drift._period(by_quarter, test=False)
    assert figures["excess_pct"]["mean"] == 1.0 and figures["excess_pct"]["mean_over_events"] == -0.5
    assert figures["mark"]["excess_positive"] is True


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
    assert set(shown) == {"computed_at", "research_only", "rule", "symbols", "failed", "left_out", "test", "held_back"}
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
    assert full["test"]["mark"]["enough_events"] is False  # a made-up universe of three
    # Each period is judged by its own mark.
    assert set(full["test"]["mark"]) == {"enough_events", "excess_range_above_zero", "above_spy", "passed"}
    assert set(full["held_back"]["mark"]) == {"excess_positive", "above_spy", "passed"}


@pytest.mark.parametrize(("test_passed", "held_back_passed"), [(True, True), (True, False), (False, True), (False, False)])
def test_it_passes_only_when_both_periods_do(monkeypatch, test_passed, held_back_passed) -> None:
    def period(events, *, test):
        return {"events": len(events), "mark": {"passed": test_passed if test else held_back_passed}}

    monkeypatch.setattr(earnings_drift, "_period", period)
    prices, reports = _universe()
    assert study(prices, reports, {}, now=NOW, include_held_back=True)["passed"] is (test_passed and held_back_passed)


def test_the_probe_gives_counts_and_dates_and_no_outcome() -> None:
    prices, reports = _universe()
    reports["AAA"] = pd.concat([reports["AAA"], _reports([("2022-01-20 00:00", 4.99), ("2022-02-03 08:00", 5.0)])])
    probe = coverage(prices, reports, {"ZZZ": "TimeoutError: slow"}, NOW)
    full = study(prices, reports, {}, now=NOW, include_held_back=True)
    assert set(probe) == {
        "computed_at", "research_only", "probe", "symbols", "failed", "left_out", "totals",
        "stamps_by_new_york_hour", "enough_for_the_test",
    }
    assert probe["probe"] is True and probe["failed"] == {"ZZZ": "TimeoutError: slow"}
    assert probe["totals"]["events_test"] == full["test"]["events"]  # 4.99 is no event for the probe either
    assert probe["totals"]["events_held_back"] == full["held_back"]["events"]
    assert probe["totals"]["symbols"] == 3 and probe["enough_for_the_test"] is False
    one = probe["symbols"]["AAA"]
    assert set(one) == {
        "reports", "first_report", "last_report", "with_a_time", "events", "events_test", "events_held_back",
        "prices_first", "prices_last",
    }
    assert one["reports"] == len(reports["AAA"]) and one["with_a_time"] == one["reports"] - 1  # one at midnight
    assert one["prices_last"] == "2026-12-10" and one["first_report"] == "2021-06-10"
    hours = probe["stamps_by_new_york_hour"]
    assert hours["0"] == 1 and hours["8"] == 1 and hours["16"] == probe["totals"]["reports"] - 2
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


def _table() -> pd.DataFrame:
    index = pd.DatetimeIndex(["2025-10-30 16:00", "2025-07-22 08:00"], tz="America/New_York", name="Earnings Date")
    return pd.DataFrame({"EPS Estimate": [2.97, 1.73], "Reported EPS": [np.nan, 1.54], "Surprise(%)": [np.nan, -10.88]}, index=index)


def _ticker(monkeypatch, answer, asked=None) -> None:
    def ticker(symbol):
        if asked is not None:
            asked.append(symbol)
        return SimpleNamespace(get_earnings_dates=lambda limit: answer() if callable(answer) else answer)

    monkeypatch.setattr(yfinance_loader.yf, "Ticker", ticker)


def test_the_loader_reads_yahoos_table_into_stamps_and_surprises(monkeypatch) -> None:
    asked = []
    _ticker(monkeypatch, _table(), asked)
    out = yfinance_loader.load_yfinance_earnings("brk.b", limit=100)
    assert asked == ["BRK-B"] and list(out.columns) == ["at", "surprise_pct"]
    assert list(out["at"]) == [pd.Timestamp("2025-07-22 12:00", tz="UTC"), pd.Timestamp("2025-10-30 20:00", tz="UTC")]
    assert out["surprise_pct"].iloc[0] == -10.88 and math.isnan(out["surprise_pct"].iloc[1])
    # A table without a time zone is New York's.
    bare = _table()
    bare.index = bare.index.tz_localize(None)
    _ticker(monkeypatch, bare)
    assert list(yfinance_loader.load_yfinance_earnings("AAA")["at"]) == list(out["at"])


def test_the_loader_refuses_a_table_it_cannot_trust(monkeypatch) -> None:
    _ticker(monkeypatch, _table()[["EPS Estimate"]])
    with pytest.raises(ValueError, match="no surprise column"):
        yfinance_loader.load_yfinance_earnings("AAA")
    _ticker(monkeypatch, None)
    with pytest.raises(ValueError, match="no earnings dates"):
        yfinance_loader.load_yfinance_earnings("AAA")
    # A row without a date: yfinance has then moved the dates below it onto the wrong rows.
    holed = _table()
    holed.index = pd.DatetimeIndex([holed.index[0], pd.NaT], name="Earnings Date")
    _ticker(monkeypatch, holed)
    with pytest.raises(ValueError, match="a row without a date"):
        yfinance_loader.load_yfinance_earnings("AAA")

    def slow():
        clock.sleep(3)
        return _table()

    _ticker(monkeypatch, slow)
    began = clock.monotonic()
    with pytest.raises(TimeoutError):
        yfinance_loader.load_yfinance_earnings("AAA", timeout=1.0)
    assert clock.monotonic() - began < 2.5  # the hard timeout, not the slow answer


# --------------------------------------------------------------------------- the route


EMPTY = {
    "began": 0.0, "at": 0.0, "as_of": None, "universe": [], "prices": {}, "reports": {}, "failed": {}, "pending": [],
    "sealed": False,
}


class _Yahoo:
    """Stands in for both loaders; ``broken`` maps a stock to the error its reports raise."""

    def __init__(self, days, symbols):
        self.prices = {symbol: self._frame(days, index) for index, symbol in enumerate([*symbols, "SPY", "BRK.B", "GOOGL"])}
        self.reports = _reports([("2022-03-09 16:00", 9.0), ("2023-03-08 16:00", 7.0), ("2024-03-06 16:00", 6.0)])
        self.price_calls, self.report_calls, self.broken, self.no_prices = [], [], {}, set()

    @staticmethod
    def _frame(days, seed):
        closes = 100.0 * np.exp(np.cumsum(np.random.RandomState(seed).normal(0.0004, 0.012, len(days))))
        frame = _frame(pd.Series(closes, index=days))
        frame["extra"] = 1.0
        return frame

    def load_prices(self, symbol, **kwargs):
        self.price_calls.append(symbol)
        assert kwargs == {"period": "max", "interval": "1d", "auto_adjust": True}
        if symbol in self.no_prices:
            raise ValueError(f"yfinance returned no data for symbol={symbol}")
        return self.prices[symbol.replace("-", ".")]

    def load_reports(self, symbol, **kwargs):
        self.report_calls.append(symbol)
        assert kwargs == {"limit": 100}
        if symbol in self.broken:
            raise self.broken[symbol]
        return self.reports


def _route(tmp_path, monkeypatch, universe, symbols):
    today = pd.Timestamp.now(tz="America/New_York").normalize().tz_localize(None)
    yahoo = _Yahoo(pd.bdate_range("2021-01-04", today), symbols)
    cleared = []
    monkeypatch.setattr(scorecard, "_fund_loader", lambda: yahoo.load_prices)
    monkeypatch.setattr(scorecard, "_earnings_loader", lambda: yahoo.load_reports)
    monkeypatch.setattr(scorecard, "_clear_library_cache", lambda: cleared.append(1))
    monkeypatch.setattr(scorecard, "EARNINGS_PAUSE_SECONDS", 0.0)
    monkeypatch.setattr(scorecard, "_earnings_data", {key: (value.copy() if hasattr(value, "copy") else value) for key, value in EMPTY.items()})
    app = create_app(
        settings=make_settings(tmp_path, scorecard_token="k", market_universe_symbols=universe, market_universe_limit=50),
        enable_background_jobs=False,
    )
    opened = []
    connect = app.state.db.connect
    monkeypatch.setattr(app.state.db, "connect", lambda *args, **kwargs: opened.append(1) or connect(*args, **kwargs))
    client = TestClient(app)

    def get(**params):
        return client.get("/scorecard/earnings-drift", params={"key": "k", **params})

    return SimpleNamespace(get=get, client=client, yahoo=yahoo, symbols=symbols, opened=opened, cleared=cleared, tmp_path=tmp_path)


@pytest.fixture
def earnings_route(tmp_path, monkeypatch):
    symbols = ["AAA", "BBB", "CCC", "DDD", "EEE"]
    universe = [*symbols[:2], "QQQ", *symbols[2:], "GLD"]  # funds report no earnings: never fetched
    return _route(tmp_path, monkeypatch, universe, symbols)


def test_the_route_needs_the_key_and_a_sealed_set(earnings_route) -> None:
    route = earnings_route
    off = TestClient(create_app(settings=make_settings(route.tmp_path / "off"), enable_background_jobs=False))
    assert off.get("/scorecard/earnings-drift", params={"probe": "1"}).status_code == 404
    assert route.client.get("/scorecard/earnings-drift", params={"key": "wrong", "probe": "1"}).status_code == 403
    assert route.client.post("/scorecard/earnings-drift", params={"key": "k"}).status_code == 405
    # The study never fetches, and answers only from a sealed set.
    first = route.get()
    assert first.status_code == 409 and "not sealed" in first.json()["error"]
    assert route.get(held_back="1").status_code == 409
    assert route.get(seal="1").status_code == 409  # nothing gathered: nothing to seal
    assert route.yahoo.price_calls == [] and route.opened == []
    route.get(probe="1")
    assert route.get().status_code == 409 and route.get(held_back="1").status_code == 409  # gathered, not sealed


def test_gather_seal_then_read_and_the_set_cannot_change_in_between(earnings_route) -> None:
    route, yahoo = earnings_route, earnings_route.yahoo
    slow = TimeoutError("yfinance fetch timed out after 15s")
    yahoo.broken = {"BBB": slow, "DDD": slow}  # two failures, not in a row: the fetch runs through
    probe = route.get(probe="1").json()["d"]
    assert probe["universe"] == route.symbols and probe["probe"] is True and probe["sealed"] is False
    assert list(probe["symbols"]) == ["AAA", "CCC", "EEE"] and probe["pending"] == [] and set(probe["failed"]) == {"BBB", "DDD"}
    assert set(probe) == {
        "computed_at", "research_only", "probe", "symbols", "failed", "left_out", "totals",
        "stamps_by_new_york_hour", "enough_for_the_test", "universe", "pending", "sealed",
    }
    assert route.cleared == [1]  # the library's own answer cache is emptied before a gathering

    # Sealed with the two failed stocks left out: from here on nothing is fetched or changed,
    # even though Yahoo would now answer for them.
    yahoo.broken = {}
    sealed = route.get(seal="1").json()["d"]
    assert sealed["sealed"] is True and list(sealed["symbols"]) == ["AAA", "CCC", "EEE"]
    calls = (len(yahoo.price_calls), len(yahoo.report_calls))
    answer = route.get().json()["d"]
    assert answer["symbols"] == ["AAA", "CCC", "EEE"] and answer["held_back"] == {"hidden": True, "from": "2023-12-01"}
    assert set(answer["failed"]) == {"BBB", "DDD"} and answer["sealed"] is True
    again = route.get(probe="1").json()["d"]  # a probe of a sealed set only reads it
    assert list(again["symbols"]) == ["AAA", "CCC", "EEE"] and set(again["failed"]) == {"BBB", "DDD"}
    full = route.get(held_back="1").json()["d"]
    assert full["test"] == answer["test"] and full["symbols"] == answer["symbols"]
    assert full["held_back"]["events"] == 3 and full["computed_at"] == answer["computed_at"]
    assert (len(yahoo.price_calls), len(yahoo.report_calls)) == calls and route.cleared == [1]
    assert route.get(seal="1").json()["d"]["sealed"] is True  # sealing twice changes nothing
    assert route.opened == []  # no database connection in any of it
    # Only the close and its stamp are kept in memory.
    assert list(scorecard._earnings_data["prices"]["AAA"].columns) == ["timestamp", "close"]

    # A reset drops everything, for a new gathering.
    assert route.get(reset="1").json() == {"d": {"reset": True}}
    assert route.get().status_code == 409 and scorecard._earnings_data["prices"] == {}
    fresh = route.get(probe="1").json()["d"]
    assert list(fresh["symbols"]) == route.symbols and fresh["sealed"] is False and route.cleared == [1, 1]


def test_three_failures_in_a_row_of_any_kind_stop_the_fetch_and_the_untried_come_first_next_time(earnings_route) -> None:
    route, yahoo = earnings_route, earnings_route.yahoo
    # Yahoo does not always say it is refusing: a refused page reads as "no earnings dates",
    # a refused price request as "no data".
    yahoo.broken = {"AAA": ValueError("yfinance returned no earnings dates for symbol=AAA."), "CCC": RuntimeError("Too Many Requests")}
    yahoo.no_prices = {"BBB"}
    probe = route.get(probe="1").json()["d"]
    assert yahoo.price_calls == ["SPY", "AAA", "BBB", "CCC"] and yahoo.report_calls == ["AAA", "CCC"]
    assert probe["pending"] == ["DDD", "EEE"] and set(probe["failed"]) == {"AAA", "BBB", "CCC"} and probe["symbols"] == {}
    assert route.get(seal="1").status_code == 409  # not every stock has been tried
    waiting = route.get(seal="1").json()["error"]
    assert "2 stocks not tried yet" in waiting

    # Next time the untried stocks are asked for before the failed ones, so three failing
    # stocks cannot keep the rest out for good.
    yahoo.broken.pop("CCC")
    again = route.get(probe="1").json()["d"]
    assert yahoo.price_calls[4:] == ["DDD", "EEE", "BBB"]  # AAA's and CCC's prices were already there
    assert yahoo.report_calls[2:] == ["DDD", "EEE", "AAA", "CCC"]
    assert again["pending"] == [] and set(again["failed"]) == {"AAA", "BBB"} and list(again["symbols"]) == ["CCC", "DDD", "EEE"]
    # A success between failures starts the count again.
    route.get(reset="1")
    slow = TimeoutError("timed out")
    yahoo.no_prices = set()
    yahoo.broken = {"AAA": slow, "BBB": slow, "DDD": slow, "EEE": slow}
    assert route.get(probe="1").json()["d"]["pending"] == []  # CCC's success came between them


def test_without_spy_the_probe_says_so_and_nothing_can_be_sealed(earnings_route) -> None:
    route, yahoo = earnings_route, earnings_route.yahoo
    yahoo.no_prices = {"SPY", "AAA", "BBB"}
    probe = route.get(probe="1")
    assert probe.status_code == 200
    body = probe.json()["d"]
    assert body["symbols"] == {} and "SPY" in body["failed"] and "SPY" in body["note"]
    assert body["pending"] == ["CCC", "DDD", "EEE"] and route.get(seal="1").status_code == 409
    yahoo.no_prices = {"SPY"}
    route.get(probe="1")
    assert scorecard._earnings_data["pending"] == [] and route.get(seal="1").status_code == 409  # still no SPY


def test_the_fetch_stops_at_its_time_budget(earnings_route, monkeypatch) -> None:
    route, yahoo = earnings_route, earnings_route.yahoo
    monkeypatch.setattr(scorecard, "EARNINGS_FETCH_SECONDS", 0.2)
    original = yahoo.load_reports

    def slow_reports(symbol, **kwargs):
        clock.sleep(0.15)
        return original(symbol, **kwargs)

    monkeypatch.setattr(scorecard, "_earnings_loader", lambda: slow_reports)
    probe = route.get(probe="1").json()["d"]
    assert list(probe["symbols"]) == ["AAA", "BBB"] and probe["pending"] == ["CCC", "DDD", "EEE"]
    assert probe["failed"] == {}


def test_a_gathering_cut_short_leaves_the_untried_stocks_pending(earnings_route, monkeypatch) -> None:
    route, yahoo = earnings_route, earnings_route.yahoo
    original = yahoo.load_reports

    def dying(symbol, **kwargs):
        if symbol == "CCC":
            raise KeyboardInterrupt  # not an Exception: it leaves the loop
        return original(symbol, **kwargs)

    monkeypatch.setattr(scorecard, "_earnings_loader", lambda: dying)
    with pytest.raises(KeyboardInterrupt):
        scorecard._earnings_fetch(SimpleNamespace(market_universe_symbols=route.symbols, market_universe_limit=50,
                                                  market_universe_tier="", crypto_trading_enabled=False))
    assert scorecard._earnings_data["pending"] == ["CCC", "DDD", "EEE"]
    assert route.get(seal="1").status_code == 409


def test_the_gathered_set_is_one_set_as_of_when_the_gathering_began(earnings_route) -> None:
    route, yahoo = earnings_route, earnings_route.yahoo
    route.get(probe="1")
    data = scorecard._earnings_data
    as_of, calls = data["as_of"], len(yahoo.price_calls)
    assert route.get(probe="1").json()["d"]["computed_at"] == as_of.isoformat()  # nothing new: the same set
    assert data["as_of"] == as_of and len(yahoo.price_calls) == calls
    # A probe that finds an unsealed set six hours old drops it and begins again.
    data["began"] -= scorecard.FUND_PRICES_SECONDS + 1
    route.get(probe="1")
    assert len(yahoo.price_calls) == 2 * calls and data["as_of"] > as_of
    as_of = data["as_of"]
    # Sealed, it is read as of then, and is not begun again by a probe however old.
    route.get(seal="1")
    data["began"] -= scorecard.FUND_PRICES_SECONDS + 1
    assert route.get(probe="1").json()["d"]["computed_at"] == as_of.isoformat() and len(yahoo.price_calls) == 2 * calls
    assert route.get().json()["d"]["computed_at"] == as_of.isoformat()
    # The study does not answer from a sealed set a day old.
    data["at"] -= scorecard.EARNINGS_STUDY_SECONDS + 1
    stale = route.get()
    assert stale.status_code == 409 and "a day old" in stale.json()["error"]


def test_share_classes_and_dotted_symbols(tmp_path, monkeypatch) -> None:
    route = _route(tmp_path, monkeypatch, ["GOOG", "BRK.B", "GOOGL"], ["AAA"])
    probe = route.get(probe="1").json()["d"]
    assert probe["universe"] == ["BRK.B", "GOOGL"]  # one class of Alphabet
    assert route.yahoo.price_calls == ["SPY", "BRK-B", "GOOGL"]  # Yahoo's spelling for the prices too
    assert route.yahoo.report_calls == ["BRK.B", "GOOGL"] and probe["failed"] == {}
    assert list(probe["symbols"]) == ["BRK.B", "GOOGL"]


def test_the_librarys_answer_cache_is_emptied_best_effort(monkeypatch) -> None:
    from yfinance.data import YfData

    cleared = []
    monkeypatch.setattr(YfData.cache_get, "cache_clear", lambda: cleared.append(1), raising=False)
    scorecard._clear_library_cache()
    assert cleared == [1]
    monkeypatch.setattr(YfData, "cache_get", None)  # another version of the library: no such thing
    scorecard._clear_library_cache()  # does not raise
