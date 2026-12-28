"""Candidate 15 (roadmap stage 3; app/research/yen_fixing.py). Made-up minutes only: Japan's payment days by hand,
the files' clock, the trade and its cost by hand, days left out, whole runs against a plain re-computation, the mark's
edges and the runner's guards."""

from __future__ import annotations

import hashlib
import io
import json
import math
import statistics
import zipfile
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

import scripts.research_yen_fixing as runner
from app.research import yen_fixing as study_code
from app.research.yen_fixing import (
    HELD_BACK,
    PERIODS,
    TEST,
    clock_of,
    gain,
    mark,
    payment_days,
    prepare,
    study,
)

D = date.fromisoformat


def _hours(moment: pd.Timestamp, clock: str) -> int:
    """How far behind UTC the made-up files' clock is."""

    if clock == "standard":  # what the site says: New York without summer time
        return 5
    if clock == "new_york":
        return int(-moment.tz_localize("UTC").tz_convert("America/New_York").utcoffset().total_seconds() // 3600)
    return 5 - int(moment.tz_localize("UTC").tz_convert("Europe/London").utcoffset().total_seconds() // 3600)  # London less five


def _made_up(first: str, end: str, clock: str = "standard", seed: int = 1, paid: float = 0.0, other: float = 0.0, spread: float = 0.0008) -> pd.DataFrame:
    """The 27 minutes of every weekday and each week's first and last minute, in the files' own time. The dollar falls
    by ``paid`` (on payment days) or ``other`` between the two fills, plus noise."""

    generator = np.random.default_rng(seed)
    labels, rows = payment_days(D(first), D(end)), []
    for step in range((D(end) - D(first)).days):
        day = D(first) + timedelta(days=step)
        midnight = pd.Timestamp(day)
        if day.weekday() in (4, 6):  # Friday's last minute before 17:00 New York, Sunday's first from it
            local = pd.Timestamp(f"{day} {'16:59' if day.weekday() == 4 else '17:00'}", tz="America/New_York")
            moment = local.tz_convert("UTC").tz_localize(None)
            rows.append((moment - pd.Timedelta(_hours(moment, clock), "h"), 100.0, 100.0, 100.0, 100.0))
        if day.weekday() > 4:
            continue
        fall = generator.normal(paid if day in labels else other, spread)
        opens = np.full(27, 100.0)
        opens[2:26] = 100.0 * (1 - fall / 2)
        opens[26] = 100.0 / (1 + fall)
        start = midnight + pd.Timedelta(55, "min")
        start -= pd.Timedelta(_hours(start, clock), "h")
        rows += [(start + pd.Timedelta(at, "min"), price, price, price, price) for at, price in enumerate(opens)]
    return pd.DataFrame(rows, columns=["stamp", "open", "high", "low", "close"])


def _at(bars: pd.DataFrame, day: str, minute: str) -> pd.Series:
    """The rows of a UTC minute, for files on the site's stated clock."""

    return bars["stamp"] == pd.Timestamp(f"{day} {minute}") - pd.Timedelta(5, "h")


@pytest.fixture(autouse=True)
def few_draws(monkeypatch) -> None:
    monkeypatch.setattr(study_code, "DRAWS", 500)


@pytest.fixture
def short(monkeypatch) -> None:
    """A test period of one year."""

    monkeypatch.setitem(study_code.PERIODS, TEST, (D("2015-01-01"), D("2016-01-01")))
    monkeypatch.setitem(study_code.ALONE, TEST, (D("2015-01-01"), D("2015-07-01")))


def _find(listed, day: str):
    return next(entry for entry in listed if entry.day == D(day))


# The rule and Japan's calendar


def test_the_rule_is_the_one_written_down() -> None:
    assert (study_code.COST_BPS, study_code.SHOWN_COSTS_BPS) == (0.75, (0.375, 0.5, 1.125, 1.5))
    assert (study_code.FIRST_MINUTE + study_code.FILL_IN, study_code.FIRST_MINUTE + study_code.FILL_OUT) == (56, 81)
    assert (study_code.LEAST_MINUTES, study_code.MINUTES, study_code.MOST_SKIPPED, study_code.JUMP) == (25, 27, 0.05, 0.005)
    assert (study_code.MIN_ERRORS, study_code.WORST_FALL, study_code.BEATS) == (2.0, 0.02, 0.95)
    assert {TEST: (D("2010-01-01"), D("2021-01-01")), HELD_BACK: (D("2021-01-01"), D("2026-12-01"))} == PERIODS
    assert {TEST: (D("2010-01-01"), D("2019-01-01")), HELD_BACK: (D("2024-12-01"), D("2026-12-01"))} == study_code.ALONE


def test_the_number_of_payment_days_is_the_one_written_down() -> None:
    assert [len(payment_days(*PERIODS[period])) for period in (TEST, HELD_BACK)] == [780, 421]
    assert len(payment_days(*study_code.ALONE[TEST])) == 640


@pytest.mark.parametrize(
    ("first", "end", "expected"),
    [
        # A plain month: the 15th and 30th are weekdays; the 5th, 10th, 20th and 25th are too.
        ("2015-06-01", "2015-07-01", {"2015-06-05": "5", "2015-06-10": "10", "2015-06-15": "15", "2015-06-19": "20", "2015-06-25": "25", "2015-06-30": "month end"}),
        # The new emperor's ten days: 5 May goes back to 26 April, which is April's last bank day as well.
        ("2019-04-20", "2019-05-12", {"2019-04-25": "25", "2019-04-26": "month end+5", "2019-05-10": "10"}),
        # New Year: banks shut 31 December to 3 January; Sunday 5 January 2020 goes back to 30 December.
        ("2019-12-19", "2020-01-11", {"2019-12-20": "20", "2019-12-30": "month end+5", "2020-01-10": "10"}),
        # Christmas Day is left out and not moved; when the 25th is a Saturday the 24th counts.
        ("2020-12-21", "2021-01-01", {"2020-12-30": "month end"}),
        ("2021-12-21", "2022-01-01", {"2021-12-24": "25", "2021-12-30": "month end"}),
        # The 30th of a 31-day month is none; the last bank day is.
        ("2025-07-26", "2025-08-01", {"2025-07-31": "month end"}),
        # A holiday between two others (22 September 2015 and 2026), and a moved one for the Olympics (23 July 2021).
        ("2015-09-16", "2015-09-24", {"2015-09-18": "20"}),
        ("2026-09-16", "2026-09-24", {"2026-09-18": "20"}),
        # A month-end on a Saturday, and a payment day after the period's end that moves back into it.
        ("2022-12-26", "2023-01-01", {"2022-12-30": "month end"}),
        ("2023-12-26", "2024-01-01", {"2023-12-29": "month end"}),
    ],
)
def test_payment_days_by_hand(first: str, end: str, expected: dict[str, str]) -> None:
    assert {day.isoformat(): label for day, label in payment_days(D(first), D(end)).items()} == expected


def test_other_days_are_tokyo_s_bank_days_without_payment_days_and_christmas() -> None:
    listed = study_code.bank_days(D("2020-12-21"), D("2021-01-08"))
    assert [day.day.isoformat() for day in listed if not day.label] == [
        "2020-12-21", "2020-12-22", "2020-12-23", "2020-12-24", "2020-12-28", "2020-12-29", "2021-01-04", "2021-01-06", "2021-01-07",
    ]
    assert study_code.is_bank_day(D("2015-07-03")) and not study_code.is_bank_day(D("2021-07-23"))  # US and Japanese holidays


def test_a_year_without_a_holiday_list_is_refused() -> None:
    with pytest.raises(ValueError, match="no list"):
        study_code.is_bank_day(D("2028-01-04"))


# The files' clock


@pytest.mark.parametrize("clock", ["standard", "new_york", "london"])
def test_the_clock_is_read_from_the_times_alone_and_the_right_minutes_are_used(clock: str, short) -> None:
    bars = _made_up("2015-01-01", "2016-01-01", clock)
    found = {season: group["hours"] for (year, season), group in clock_of(bars["stamp"]).items() if year == 2015}
    assert found == {
        "standard": {"winter": 5, "summer": 5, "New York alone": 5}, "new_york": {"winter": 5, "summer": 4, "New York alone": 4},
        "london": {"winter": 5, "summer": 4, "New York alone": 5},
    }[clock]
    listed, _ = prepare(bars, TEST)
    assert all(day.state == "usable" for day in listed)
    plain, _ = prepare(_made_up("2015-01-01", "2016-01-01", "standard"), TEST)
    assert [(day.entry, day.exit) for day in listed] == [(day.entry, day.exit) for day in plain]


@pytest.mark.parametrize("clock", ["standard", "new_york", "london"])
def test_the_weeks_around_each_clock_change_can_be_read_in_every_year(clock: str) -> None:
    # In some years New York alone is on summer time for three weeks only, and one of them starts with the change.
    found = clock_of(_made_up("2010-01-01", "2021-01-01", clock)["stamp"])
    assert len(found) == 33 and all(group["hours"] is not None for group in found.values())
    assert min(sum(group["votes"].values()) for (_, season), group in found.items() if season == "New York alone") >= 3


def test_weeks_that_do_not_agree_on_the_clock_leave_the_days_without_prices(short) -> None:
    bars = _made_up("2015-01-01", "2016-01-01")
    summer = (bars["stamp"] >= "2015-04-01") & (bars["stamp"] < "2015-06-28 10:00")  # about a third of the summer an hour out
    bars.loc[summer, "stamp"] += pd.Timedelta(1, "h")
    listed, source = prepare(bars, TEST)
    assert source["clock"]["2015 summer"]["hours"] is None and source["clock"]["2015 winter"]["hours"] == 5
    assert {day.state for day in listed if D("2015-04-01") < day.day < D("2015-10-20")} == {"no_clock"}
    report = study(bars, TEST)
    assert report["no_test"] and not report["passed"] and "result" not in report and "every_trade" not in report


def test_a_few_odd_weeks_do_not_change_the_clock() -> None:
    bars = _made_up("2015-01-01", "2016-01-01")
    fridays = [pd.Timestamp("2015-06-05 15:59"), pd.Timestamp("2015-06-12 15:59"), pd.Timestamp("2015-08-07 15:59")]
    ended, without = bars["stamp"].isin(fridays), len(fridays)  # three weeks that end too early
    assert ended.sum() == without
    found = clock_of(bars.loc[~ended, "stamp"])[(2015, "summer")]
    assert found["hours"] == 5 and sum(found["votes"].values()) == found["weeks"] - without


# The trade


def test_a_trade_and_its_cost_by_hand(short) -> None:
    bars = _made_up("2015-01-01", "2016-01-01")
    for minute, price in (("00:55", 125.40), ("00:56", 125.30), ("01:21", 125.00)):
        bars.loc[_at(bars, "2015-06-10", minute), ["open", "high", "low", "close"]] = price
    between = (bars["stamp"] > pd.Timestamp("2015-06-09 19:56")) & (bars["stamp"] < pd.Timestamp("2015-06-09 20:21"))
    assert between.sum() == 24
    bars.loc[between, ["open", "high", "low", "close"]] = [125.1, 125.45, 125.0, 125.1]
    day = _find(prepare(bars, TEST)[0], "2015-06-10")
    assert (day.label, day.state, day.entry, day.exit, day.at_the_fix, day.highest) == ("10", "usable", 125.30, 125.00, 125.40, 125.45)
    assert gain(day, 0.0) == pytest.approx(0.0024) and gain(day) == pytest.approx(0.002325)
    assert gain(day, at_the_fix=True) == pytest.approx(0.0032 - 0.000075)


def test_a_rising_dollar_loses(short) -> None:
    bars = _made_up("2015-01-01", "2016-01-01", paid=-0.002, spread=0.0)
    gains = [gain(day) for day in prepare(bars, TEST)[0] if day.label]
    assert gains == pytest.approx([-0.002 - 0.000075] * len(gains))


def test_days_with_gaps_and_prices_that_cannot_be_right_are_left_out(short) -> None:
    bars = _made_up("2015-01-01", "2016-01-01")
    drop = _at(bars, "2015-02-10", "00:56") | _at(bars, "2015-02-20", "01:21")  # a fill is missing
    for minute in ("00:58", "00:59", "01:00"):  # three others are missing: 24 left
        drop |= _at(bars, "2015-03-05", minute)
    for minute in ("00:58", "00:59"):  # two: 25 left
        drop |= _at(bars, "2015-03-10", minute)
    bars.loc[_at(bars, "2015-03-20", "00:56"), "high"] = 90.0  # outside its own range
    twice = bars[_at(bars, "2015-03-25", "01:21")].assign(high=101.0)  # the same minute with another high
    bars.loc[_at(bars, "2015-04-10", "01:21"), ["open", "low"]] = 99.0  # jumps down and back in one price
    bars.loc[_at(bars, "2015-04-15", "01:21"), ["open", "high", "low", "close"]] = 99.0  # moves and stays
    listed, source = prepare(pd.concat([bars[~drop], twice, bars[_at(bars, "2015-04-24", "01:21")]]), TEST)
    states = {day.day.isoformat(): day.state for day in listed if day.label}
    gone = {"2015-02-10", "2015-02-20", "2015-03-05", "2015-03-20", "2015-03-25", "2015-04-10"}
    assert {day for day, state in states.items() if state != "usable"} == gone
    assert source["bars_left_out"] == {"impossible": 1, "given_twice": 2}
    covered = study_code.coverage(listed)
    assert (covered["payment_days"], covered["usable"], covered["gaps"], covered["enough_days"]) == (71, 65, 6, False)
    assert set(covered["skipped_days"]) == gone


def test_the_limit_on_days_without_prices_at_its_edge() -> None:
    def listed(missing: int):
        return [study_code.Day(D("2015-01-05"), "5", "gaps" if at < missing else "usable") for at in range(100)]

    assert study_code.coverage(listed(5))["enough_days"] and not study_code.coverage(listed(6))["enough_days"]


def test_the_later_years_change_nothing_in_the_test_years(short) -> None:
    alone, longer = _made_up("2015-01-01", "2016-01-01"), _made_up("2016-01-01", "2016-06-01", seed=9)
    whole = prepare(pd.concat([alone, longer]), TEST)[0]
    assert [vars(day) for day in whole] == [vars(day) for day in prepare(alone, TEST)[0]]


# Whole runs


@pytest.mark.parametrize("seed", range(4))
def test_whole_runs_match_a_plain_recomputation(seed: int, short) -> None:
    generator = np.random.default_rng(seed)
    bars = _made_up("2015-01-01", "2016-01-01", ("standard", "new_york", "london")[seed % 3], seed, paid=0.0003, other=0.0001)
    bars = bars[(generator.random(len(bars)) > 0.002) | bars["stamp"].isin(bars["stamp"].iloc[[0, -1]])]
    clock = ("standard", "new_york", "london")[seed % 3]
    prices = {(row.stamp, name): getattr(row, name) for row in bars.itertuples() for name in ("open", "close")}
    gains = []
    for day in payment_days(D("2015-01-01"), D("2016-01-01")):
        start = pd.Timestamp(day) + pd.Timedelta(55, "min")
        start -= pd.Timedelta(_hours(start, clock), "h")
        minutes = [start + pd.Timedelta(at, "min") for at in range(27)]
        if all((at, "open") in prices for at in (minutes[1], minutes[26])) and sum((at, "open") in prices for at in minutes) >= 25:
            gains.append(prices[minutes[1], "open"] / prices[minutes[26], "open"] - 1 - 0.000075)
    report = study(bars, TEST)
    assert len(report["every_trade"]) == len(gains) == report["days"]["usable"]
    assert report["result"]["mean_bps"] == pytest.approx(statistics.mean(gains) * 1e4, abs=1e-3)
    assert report["result"]["error_bps"] == pytest.approx(statistics.stdev(gains) / math.sqrt(len(gains)) * 1e4, abs=1e-3)
    total, top, worst = 0.0, 0.0, 0.0
    for change in gains:
        total += change
        top, worst = max(top, total), max(worst, max(top, total) - total)
    assert report["result"]["worst_fall_pct_of_position"] == pytest.approx(worst * 100, abs=1e-3)


def test_the_report_adds_up(short) -> None:
    report = study(_made_up("2015-01-01", "2016-01-01", paid=0.0006), TEST)
    assert report["passed"] and all(report["mark"].values())
    beside, count = report["no_mark"], report["result"]["trades"]
    assert sum(entry["trades"] for entry in beside["kinds"].values()) == sum(entry["trades"] for entry in beside["years"].values()) == count == 71
    assert beside["other_costs"]["1.5"]["mean_bps"] == pytest.approx(report["result"]["mean_bps"] - 0.75, abs=2e-3)
    assert beside["other_costs"]["0.375"]["mean_bps"] == pytest.approx(report["result"]["mean_bps"] + 0.375, abs=2e-3)
    assert beside["other_days"]["trades"] == report["days"]["other_days"] and report["alone"]["trades"] < count
    text = json.dumps(report)
    assert "100.0" not in text.replace('"share_gaining_pct": 100.0', "")  # no price in the report


# The mark


def test_a_gain_that_other_days_have_too_does_not_pass(short) -> None:
    report = study(_made_up("2015-01-01", "2016-01-01", paid=0.0006, other=0.0008), TEST)
    assert report["result"]["errors_above_zero"] > 2 and not report["mark"]["better_than_other_days"] and not report["passed"]


def test_the_draws_take_as_many_other_days_in_each_year_as_payment_days(monkeypatch) -> None:
    # 2015: other days +1 and 2016: -1. With 2 payment days in 2015 and 1 in 2016 every draw's mean is a third.
    def day(text: str, label: str, result: float):
        return study_code.Day(D(text), label, "usable", entry=1.0 + result + 0.000075, exit=1.0)

    others = [day(f"2015-03-{at:02d}", "", 1.0) for at in range(2, 8)] + [day(f"2016-03-{at:02d}", "", -1.0) for at in range(1, 7)]
    unusable = study_code.Day(D("2015-03-09"), "", "gaps")

    def beaten(result: float) -> float:
        return study_code.share_beaten([*others, unusable, day("2015-01-05", "5", result), day("2015-01-09", "10", result), day("2016-01-05", "5", result)])

    assert beaten(0.34) == 1.0 and beaten(0.33) == 0.0
    with pytest.raises(ValueError, match="fewer other days"):
        study_code.share_beaten([day("2015-01-05", "5", 0.1)])


def test_the_mark_at_its_edges() -> None:
    good = [0.001, 0.0002] * 50
    passed = mark(good, good, 0.95, True, TEST)
    assert passed["passed"] and "2010_to_2018_above_zero" in passed and "last_two_years_above_zero" in mark(good, good, 0.95, True, HELD_BACK)
    for changed in (
        mark(good, good, 0.9499, True, TEST), mark(good, good, 0.95, False, TEST), mark(good, [-0.001, 0.001], 0.95, True, TEST),
        mark(good, [], 0.95, True, HELD_BACK), mark([0.001] * 80 + [-0.0011] * 19 + [0.0], good, 0.0, True, TEST),
    ):
        assert not changed["passed"]
    spread = statistics.stdev([1.0, -1.0] * 50) / 10  # the error of 100 trades of +1 and -1
    for errors, expected in ((2.001, True), (1.999, False)):
        gains = [(side + errors * spread) * 1e-4 for side in [1.0, -1.0] * 50]
        assert mark(gains, gains, 1.0, True, TEST)["two_errors_above_zero"] is expected


def test_the_worst_fall_is_added_up_from_the_start() -> None:
    assert study_code.worst_fall([-0.01, 0.005, -0.015, 0.1]) == pytest.approx(0.02)
    assert study_code.worst_fall([0.01, -0.005, 0.02, -0.007]) == pytest.approx(0.007)
    good = [0.001] * 60 + [-0.0101, -0.0098] + [0.002] * 60
    assert mark(good, good, 1.0, True, TEST)["worst_fall_in_limit"] and not mark([*good, -0.0201], good, 1.0, True, TEST)["worst_fall_in_limit"]


def test_the_test_years_refuse_held_back_bars() -> None:
    with pytest.raises(ValueError, match="held-back"):
        study(_made_up("2020-12-01", "2021-01-15"), TEST)


# The runner


def _zip(bars: pd.DataFrame) -> bytes:
    text = "\n".join(f"{row.stamp:%Y%m%d %H%M%S};{row.open:.6f};{row.high:.6f};{row.low:.6f};{row.close:.6f};0" for row in bars.itertuples())
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as packed:
        packed.writestr("DAT_ASCII_USDJPY_M1.csv", text + "\n")
        packed.writestr("DAT_ASCII_USDJPY_M1.txt", "status")
    return out.getvalue()


def _page(part: str, **changes: str) -> bytes:
    year, _, month = part.partition("/")
    fields = {"tk": "abc", "date": year, "datemonth": f"{year}{int(month):02d}" if month else year, "platform": "ASCII", "timeframe": "M1", "fxpair": "USDJPY"} | changes
    inputs = "".join(f'<input type="hidden" name="{name}" id="{name}" value="{value}" />' for name, value in fields.items())
    return f'<html><form id="file_down" action="/get.php" method="POST">{inputs}</form></html>'.encode()


@pytest.fixture
def ready(monkeypatch, tmp_path):
    """Two made-up years, one of them held back, in the runner's files; an empty log; committed code."""

    monkeypatch.setitem(study_code.PERIODS, TEST, (D("2020-01-01"), D("2021-01-01")))
    monkeypatch.setitem(study_code.ALONE, TEST, (D("2020-01-01"), D("2020-07-01")))
    monkeypatch.setitem(study_code.PERIODS, HELD_BACK, (D("2021-01-01"), D("2021-12-01")))
    monkeypatch.setitem(study_code.ALONE, HELD_BACK, (D("2021-06-01"), D("2021-12-01")))
    monkeypatch.setattr(runner, "PARTS", ["2020", "2021"])
    monkeypatch.setattr(runner, "LOG", tmp_path / "log.md")
    runner.LOG.write_text("")
    monkeypatch.setattr(runner, "code_state", lambda: {"commit": "abc", "clean": True})
    monkeypatch.setattr(runner, "same_study_code", lambda commit: commit == "abc")
    bars = _made_up("2020-01-01", "2022-01-01", paid=0.0006)
    asked = []

    def ask(url: str, *, form=None, referer=None) -> bytes:
        asked.append((url, form, referer))
        if form is None:
            return _page(url.rpartition("usdjpy/")[2])
        return _zip(bars[bars["stamp"].dt.year == int(form["date"])])

    directory = tmp_path / "prices"
    return directory, ask, asked


def _run(monkeypatch, step: str, directory) -> int:
    monkeypatch.setattr(runner.sys, "argv", ["research", step, "--dir", str(directory)])
    return runner.main()


def _log(*paths) -> None:
    runner.LOG.write_text(runner.LOG.read_text() + "\n".join(hashlib.sha256(path.read_bytes()).hexdigest() for path in paths) + "\n")


def test_the_files_asked_for_are_every_year_and_every_month_of_the_last() -> None:
    assert (len(runner.PARTS), runner.PARTS[0], runner.PARTS[15], runner.PARTS[-1]) == (27, "2010", "2025", "2026/11")
    assert [runner.file_name(part) for part in ("2010", "2026/3")] == ["USDJPY_2010.zip", "USDJPY_202603.zip"]


def test_a_form_for_another_file_is_refused() -> None:
    assert runner.form_of(_page("2026/3").decode(), "2026/3")["datemonth"] == "202603"
    for page in (_page("2019"), _page("2020", fxpair="EURUSD"), _page("2020", timeframe="T"), b"<html></html>"):
        with pytest.raises(runner.Stopped):
            runner.form_of(page.decode(), "2020")


def test_the_fetch_prints_no_price_and_goes_on_where_it_stopped(ready, capsys) -> None:
    directory, ask, asked = ready

    def refusing(url: str, **kwargs) -> bytes:
        if "2021" in url:
            raise runner.Stopped("the site answered 403")
        return ask(url, **kwargs)

    assert runner.fetch(directory, refusing) == 5 and not (directory / runner.MANIFEST).exists()
    assert "403" in capsys.readouterr().out
    before = len(asked)
    assert runner.fetch(directory, ask) == 0 and len(asked) == before + 2
    printed = capsys.readouterr().out
    assert "USDJPY_2020.zip" in printed and "100." not in printed and "99." not in printed
    assert runner.fetch(directory, ask) == 6


def test_a_line_that_cannot_be_read_is_not_shown() -> None:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as packed:
        packed.writestr("a.csv", "20200102 000000;123.456;x;1;1;0\n")
    with pytest.raises(ValueError, match="cannot be read") as caught:
        runner.read_minutes(out.getvalue(), "a.zip")
    assert "123.456" not in str(caught.value) and caught.value.__cause__ is None


def test_every_step_in_its_order_and_no_held_back_file_opened_early(ready, monkeypatch, capsys) -> None:
    directory, ask, _ = ready
    assert _run(monkeypatch, "test", directory) == 12
    assert runner.fetch(directory, ask) == 0
    _log(directory / runner.MANIFEST)
    assert _run(monkeypatch, "test", directory) == 9  # the days are not counted yet
    capsys.readouterr()
    assert _run(monkeypatch, "coverage", directory) == 0
    printed = capsys.readouterr().out
    assert '"payment_days": 70' in printed and "bps" not in printed and "99." not in printed
    assert _run(monkeypatch, "coverage", directory) == 14
    assert _run(monkeypatch, "test", directory) == 9  # nor logged
    _log(directory / runner.COVERAGE)
    opened = []
    plain = runner.read_minutes
    monkeypatch.setattr(runner, "read_minutes", lambda raw, name, **kwargs: opened.append(name) or plain(raw, name, **kwargs))
    assert _run(monkeypatch, "test", directory) == 0
    assert opened == ["USDJPY_2020.zip"] and _run(monkeypatch, "test", directory) == 4
    assert _run(monkeypatch, "held-back", directory) == 2  # the test figures are not logged
    _log(directory / runner.TEST_REPORT)
    assert _run(monkeypatch, "held-back", directory) == 0
    report = json.loads((directory / runner.HELD_BACK_REPORT).read_text())
    assert report["passed_both"] and report["period"] == HELD_BACK and report["result"]["trades"] == report["days"]["usable"]
    assert _run(monkeypatch, "held-back", directory) == 7


def test_the_held_back_years_stay_unread_when_the_test_years_fail(ready, monkeypatch, capsys) -> None:
    directory, ask, _ = ready
    monkeypatch.setattr(study_code, "MIN_ERRORS", 1000.0)
    assert runner.fetch(directory, ask) == 0 and _run(monkeypatch, "coverage", directory) == 0
    _log(directory / runner.MANIFEST, directory / runner.COVERAGE)
    assert _run(monkeypatch, "test", directory) == 0
    _log(directory / runner.TEST_REPORT)
    assert _run(monkeypatch, "held-back", directory) == 3 and "stay unread" in capsys.readouterr().out


def test_changed_files_or_code_are_refused(ready, monkeypatch) -> None:
    directory, ask, _ = ready
    assert runner.fetch(directory, ask) == 0 and _run(monkeypatch, "coverage", directory) == 0
    _log(directory / runner.MANIFEST, directory / runner.COVERAGE)
    monkeypatch.setattr(runner, "code_state", lambda: {"commit": "abc", "clean": False})
    assert _run(monkeypatch, "test", directory) == 8
    monkeypatch.setattr(runner, "code_state", lambda: {"commit": "abc", "clean": True})
    assert _run(monkeypatch, "test", directory) == 0
    _log(directory / runner.TEST_REPORT)
    monkeypatch.setattr(runner, "same_study_code", lambda commit: False)
    assert _run(monkeypatch, "held-back", directory) == 10
    monkeypatch.setattr(runner, "same_study_code", lambda commit: True)
    path = directory / "USDJPY_2020.zip"
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="not the file in the manifest"):
        _run(monkeypatch, "held-back", directory)


def test_too_many_days_without_prices_give_no_figures(ready, monkeypatch, capsys) -> None:
    directory, ask, _ = ready
    monkeypatch.setattr(study_code, "LEAST_MINUTES", 28)
    assert runner.fetch(directory, ask) == 0 and _run(monkeypatch, "coverage", directory) == 0
    _log(directory / runner.MANIFEST, directory / runner.COVERAGE)
    assert _run(monkeypatch, "test", directory) == 13
    assert not (directory / runner.TEST_REPORT).exists() and "no trade was worked out" in capsys.readouterr().out
