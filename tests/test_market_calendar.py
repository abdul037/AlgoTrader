"""The US equity session calendar against the exchange's published dates.

Published list: NYSE Group, "2026, 2027 and 2028 Holiday and Early Closings Calendar"
(released 2025-12-23). Earlier years are from the exchange's past calendars.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.utils import market_calendar as mc

NEW_YORK = ZoneInfo("America/New_York")
UTC = ZoneInfo("UTC")

PUBLISHED_HOLIDAYS = {
    2026: [
        "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
        "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    ],
    2027: [
        "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31",
        "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
    ],
    # New Year's Day 2028 is a Saturday: "no New Year's Day holiday is observed".
    2028: [
        "2028-01-17", "2028-02-21", "2028-04-14", "2028-05-29", "2028-06-19",
        "2028-07-04", "2028-09-04", "2028-11-23", "2028-12-25",
    ],
}
PUBLISHED_EARLY_CLOSES = {
    2026: ["2026-11-27", "2026-12-24"],
    2027: ["2027-11-26"],
    2028: ["2028-07-03", "2028-11-24"],
}


@pytest.mark.parametrize("year", sorted(PUBLISHED_HOLIDAYS))
def test_holidays_match_the_published_calendar(year: int) -> None:
    assert sorted(day.isoformat() for day in mc.holidays(year)) == PUBLISHED_HOLIDAYS[year]


@pytest.mark.parametrize("year", sorted(PUBLISHED_EARLY_CLOSES))
def test_early_closes_match_the_published_calendar(year: int) -> None:
    assert sorted(day.isoformat() for day in mc.early_closes(year)) == PUBLISHED_EARLY_CLOSES[year]


def test_earlier_years_follow_the_same_rules() -> None:
    # 2021: Independence Day on a Sunday (kept Monday), Christmas on a Saturday (kept Friday),
    # no Juneteenth yet, and 31 Dec 2021 open although New Year's Day 2022 was a Saturday.
    assert date(2021, 7, 5) in mc.holidays(2021)
    assert date(2021, 12, 24) in mc.holidays(2021)
    assert date(2021, 6, 18) not in mc.holidays(2021)
    assert mc.is_session_day(date(2021, 12, 31))
    assert date(2022, 1, 3) not in mc.holidays(2022)
    # 2022: first Juneteenth closure, a Sunday kept on Monday; Christmas a Sunday, kept Monday.
    assert date(2022, 6, 20) in mc.holidays(2022)
    assert date(2022, 12, 26) in mc.holidays(2022)
    # 2023: New Year's Day a Sunday, kept on Monday 2 January.
    assert date(2023, 1, 2) in mc.holidays(2023)
    # 2024 and 2025: three early closes each.
    assert sorted(mc.early_closes(2024)) == [date(2024, 7, 3), date(2024, 11, 29), date(2024, 12, 24)]
    assert sorted(mc.early_closes(2025)) == [date(2025, 7, 3), date(2025, 11, 28), date(2025, 12, 24)]


def test_no_holiday_or_early_close_falls_on_a_weekend() -> None:
    for year in range(2015, 2041):
        for day in mc.holidays(year) | mc.early_closes(year):
            assert day.weekday() < 5, day
            assert day.year == year
        assert not (mc.holidays(year) & mc.early_closes(year))


def test_session_day_and_close() -> None:
    assert mc.is_session_day(date(2026, 12, 23))
    assert mc.session_close(date(2026, 12, 23)) == time(16, 0)
    assert mc.session_close(date(2026, 12, 24)) == time(13, 0)  # Christmas Eve, a Thursday
    assert mc.session_close(date(2026, 12, 25)) is None  # Christmas Day
    assert mc.session_close(date(2026, 12, 26)) is None  # a Saturday
    assert not mc.is_session_day(date(2026, 11, 26))  # Thanksgiving
    assert mc.session_close(date(2026, 11, 27)) == time(13, 0)


def test_session_stepping_skips_holidays_and_weekends() -> None:
    assert mc.next_session_day(date(2026, 12, 25)) == date(2026, 12, 28)
    assert mc.next_session_day(date(2026, 12, 24)) == date(2026, 12, 24)
    assert mc.previous_session_day(date(2026, 12, 28)) == date(2026, 12, 24)
    assert mc.previous_session_day(date(2026, 11, 27)) == date(2026, 11, 25)
    assert mc.add_sessions(date(2026, 12, 24), 0) == date(2026, 12, 24)
    assert mc.add_sessions(date(2026, 12, 24), 1) == date(2026, 12, 28)
    # From a closed day the count starts at the next session.
    assert mc.add_sessions(date(2026, 12, 25), 1) == date(2026, 12, 29)
    # 24 Dec to 4 Jan: 28, 29, 30, 31 Dec and 4 Jan (Christmas, New Year's Day and two weekends out).
    assert mc.sessions_between(date(2026, 12, 24), date(2027, 1, 4)) == 5
    assert mc.sessions_between(date(2026, 12, 24), date(2026, 12, 27)) == 0
    assert mc.sessions_between(date(2026, 12, 24), date(2026, 12, 24)) == 0


def test_is_session_open_reads_any_timezone() -> None:
    # Winter time: New York is UTC-5.
    assert mc.is_session_open(datetime(2026, 12, 23, 14, 30, tzinfo=UTC))
    assert not mc.is_session_open(datetime(2026, 12, 23, 14, 29, tzinfo=UTC))
    assert mc.is_session_open(datetime(2026, 12, 23, 20, 59, tzinfo=UTC))
    assert not mc.is_session_open(datetime(2026, 12, 23, 21, 0, tzinfo=UTC))
    # The half day ends at 13:00 New York, 18:00 UTC.
    assert mc.is_session_open(datetime(2026, 12, 24, 17, 59, tzinfo=UTC))
    assert not mc.is_session_open(datetime(2026, 12, 24, 18, 0, tzinfo=UTC))
    # Christmas Day and a Saturday.
    assert not mc.is_session_open(datetime(2026, 12, 25, 16, 0, tzinfo=UTC))
    assert not mc.is_session_open(datetime(2026, 12, 26, 16, 0, tzinfo=UTC))
    # A naive value is read as New York wall-clock time.
    assert mc.is_session_open(datetime(2026, 12, 24, 12, 59))
    assert not mc.is_session_open(datetime(2026, 12, 24, 13, 0))


def test_last_closed_session() -> None:
    assert mc.last_closed_session(datetime(2026, 12, 23, 16, 0, tzinfo=NEW_YORK)) == date(2026, 12, 23)
    assert mc.last_closed_session(datetime(2026, 12, 23, 15, 59, tzinfo=NEW_YORK)) == date(2026, 12, 22)
    # The half day counts as closed from 13:00.
    assert mc.last_closed_session(datetime(2026, 12, 24, 12, 59, tzinfo=NEW_YORK)) == date(2026, 12, 23)
    assert mc.last_closed_session(datetime(2026, 12, 24, 13, 0, tzinfo=NEW_YORK)) == date(2026, 12, 24)
    # Christmas evening and the weekend after still point at the half day.
    assert mc.last_closed_session(datetime(2026, 12, 25, 20, 0, tzinfo=NEW_YORK)) == date(2026, 12, 24)
    assert mc.last_closed_session(datetime(2026, 12, 27, 9, 0, tzinfo=NEW_YORK)) == date(2026, 12, 24)
    assert mc.last_closed_session(datetime(2026, 12, 28, 9, 0, tzinfo=NEW_YORK)) == date(2026, 12, 24)


def test_close_relative_keeps_the_distance_to_an_early_close() -> None:
    def at(day: int, hour: int, minute: int) -> datetime:
        return datetime(2026, 12, day, hour, minute, tzinfo=NEW_YORK)

    assert mc.early_close_shift(date(2026, 12, 24)) == timedelta(hours=3)
    assert mc.early_close_shift(date(2026, 12, 23)) == timedelta(0)
    assert mc.early_close_shift(date(2026, 12, 25)) == timedelta(0)
    # A full day and a closed day: unchanged.
    assert mc.close_relative(at(23, 15, 30)) == at(23, 15, 30)
    assert mc.close_relative(at(25, 15, 30)) == at(25, 15, 30)
    # The half day: afternoon times keep their distance to the close.
    assert mc.close_relative(at(24, 15, 30)) == at(24, 12, 30)
    assert mc.close_relative(at(24, 15, 50)) == at(24, 12, 50)
    assert mc.close_relative(at(24, 16, 10)) == at(24, 13, 10)
    # Morning times, and the close itself, stay where they are.
    assert mc.close_relative(at(24, 9, 35)) == at(24, 9, 35)
    assert mc.close_relative(at(24, 10, 0)) == at(24, 10, 0)
    assert mc.close_relative(at(24, 13, 0)) == at(24, 13, 0)
    # A UTC value is read on New York's clock and stays in its own zone.
    moved = mc.close_relative(datetime(2026, 12, 24, 20, 30, tzinfo=UTC))
    assert moved == datetime(2026, 12, 24, 17, 30, tzinfo=UTC)
    assert moved.tzinfo is UTC
