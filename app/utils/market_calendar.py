"""US equity session calendar: full-day holidays and 13:00 early closes (2026-12-06).

Until now the bot's schedule read every weekday as a full 09:30-16:00 New York session. On
Thanksgiving (2026-11-26) and after the 13:00 close the day after, it kept scanning the last
session's prices. No order could come from that, because every automatic entry, the intraday
close and the SPY reserve ask the broker's clock first, but the scans, their alerts and the
freshness report were wrong for the day. This module is the schedule's calendar.

The dates are computed from the New York Stock Exchange's rules, not listed by hand:

* Holidays: New Year's Day, Martin Luther King Jr. Day (third Monday of January), Washington's
  Birthday (third Monday of February), Good Friday, Memorial Day (last Monday of May),
  Juneteenth (from 2022), Independence Day, Labor Day (first Monday of September), Thanksgiving
  (fourth Thursday of November) and Christmas Day. A fixed-date holiday on a Sunday is kept on
  the Monday; on a Saturday, on the Friday before, except New Year's Day (that Friday is 31
  December, a year-end accounting day, so the exchange stays open: 2021-12-31, 2027-12-31).
* Early closes at 13:00 New York: the day after Thanksgiving; 3 July and 24 December when they
  fall on a Monday to Thursday (the holiday itself is then a Tuesday to Friday).

Checked against the exchange's published 2026, 2027 and 2028 calendars in
``tests/test_market_calendar.py``.

What it does not know: a closure the exchange announces at short notice (a day of mourning, a
storm). On such a day the bot behaves as it did before this module: it scans, and the broker's
clock still stops every order. The broker's clock (``AlpacaClient.is_regular_market_open`` and
``market_clock``) stays the authority for anything that places or closes an order; this
calendar only decides when the bot looks.

All dates are New York calendar dates. No network, no settings, no state.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
REGULAR_OPEN = time(9, 30)
REGULAR_CLOSE = time(16, 0)
EARLY_CLOSE = time(13, 0)
JUNETEENTH_FROM = 2022  # the exchange first closed for it on 2022-06-20

_MONDAY, _THURSDAY, _SATURDAY, _SUNDAY = 0, 3, 5, 6


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """The ``n``-th ``weekday`` (Monday = 0) of a month."""

    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    following = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    last = following - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _easter(year: int) -> date:
    """Easter Sunday (Gregorian; the anonymous algorithm)."""

    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    return date(year, month, day + 1)


def _observed(day: date) -> date:
    """Saturday -> the Friday before; Sunday -> the Monday after."""

    if day.weekday() == _SATURDAY:
        return day - timedelta(days=1)
    if day.weekday() == _SUNDAY:
        return day + timedelta(days=1)
    return day


@lru_cache(maxsize=128)
def holidays(year: int) -> frozenset[date]:
    """The weekdays of ``year`` on which the exchange is closed all day."""

    days: set[date] = set()
    new_year = date(year, 1, 1)
    if new_year.weekday() == _SUNDAY:
        days.add(date(year, 1, 2))
    elif new_year.weekday() != _SATURDAY:  # a Saturday New Year's Day is not observed
        days.add(new_year)
    days.add(_nth_weekday(year, 1, _MONDAY, 3))
    days.add(_nth_weekday(year, 2, _MONDAY, 3))
    days.add(_easter(year) - timedelta(days=2))
    days.add(_last_weekday(year, 5, _MONDAY))
    if year >= JUNETEENTH_FROM:
        days.add(_observed(date(year, 6, 19)))
    days.add(_observed(date(year, 7, 4)))
    days.add(_nth_weekday(year, 9, _MONDAY, 1))
    days.add(_nth_weekday(year, 11, _THURSDAY, 4))
    days.add(_observed(date(year, 12, 25)))
    return frozenset(days)


@lru_cache(maxsize=128)
def early_closes(year: int) -> frozenset[date]:
    """The session days of ``year`` that end at 13:00 New York."""

    days = {_nth_weekday(year, 11, _THURSDAY, 4) + timedelta(days=1)}
    for eve in (date(year, 7, 3), date(year, 12, 24)):
        if eve.weekday() <= _THURSDAY:
            days.add(eve)
    return frozenset(days - holidays(year))


def is_session_day(day: date) -> bool:
    """A weekday that is not an exchange holiday."""

    return day.weekday() < _SATURDAY and day not in holidays(day.year)


def session_close(day: date) -> time | None:
    """New York wall-clock close of ``day``'s regular session; None when there is none."""

    if not is_session_day(day):
        return None
    return EARLY_CLOSE if day in early_closes(day.year) else REGULAR_CLOSE


def next_session_day(day: date) -> date:
    """``day`` itself when it has a session, else the next day that has one."""

    while not is_session_day(day):
        day += timedelta(days=1)
    return day


def previous_session_day(day: date) -> date:
    """The newest session day strictly before ``day``."""

    day -= timedelta(days=1)
    while not is_session_day(day):
        day -= timedelta(days=1)
    return day


def add_sessions(day: date, count: int) -> date:
    """The session day ``count`` sessions after ``next_session_day(day)`` (itself for 0)."""

    day = next_session_day(day)
    for _ in range(max(int(count), 0)):
        day = next_session_day(day + timedelta(days=1))
    return day


def sessions_between(after: date, through: date) -> int:
    """Session days later than ``after``, up to and including ``through``."""

    count = 0
    day = after + timedelta(days=1)
    while day <= through:
        if is_session_day(day):
            count += 1
        day += timedelta(days=1)
    return count


def _new_york(moment: datetime) -> datetime:
    return moment.astimezone(NEW_YORK) if moment.tzinfo else moment.replace(tzinfo=NEW_YORK)


def is_session_open(moment: datetime) -> bool:
    """Whether ``moment`` is inside a regular session (a naive value is read as New York)."""

    ny = _new_york(moment)
    close = session_close(ny.date())
    return close is not None and REGULAR_OPEN <= ny.time() < close


def last_closed_session(moment: datetime) -> date:
    """New York date of the newest session whose close is at or before ``moment``."""

    ny = _new_york(moment)
    close = session_close(ny.date())
    if close is not None and ny.time() >= close:
        return ny.date()
    return previous_session_day(ny.date())


def early_close_shift(day: date) -> timedelta:
    """How much earlier than 16:00 ``day``'s session ends (zero on a full or a closed day)."""

    close = session_close(day)
    if close is None or close >= REGULAR_CLOSE:
        return timedelta(0)
    return datetime.combine(day, REGULAR_CLOSE) - datetime.combine(day, close)


def close_relative(moment: datetime) -> datetime:
    """Keep a time's distance to the close on an early-close day.

    ``moment`` is a time of day planned for a full session (15:30, 15:50, 16:10 New York). On
    an early-close day a time later than that day's close is moved earlier by the hours the
    session lost, so 15:30 becomes 12:30 and 16:10 becomes 13:10. A time at or before the
    early close, and any time on a full or a closed day, is returned unchanged.

    The bot's windows start in the morning (10:00 at the latest) and end near the close, so
    they stay windows. One that started after 10:00 and ended before 16:00 could end before it
    starts on such a day (12:00-14:30 becomes 12:00-11:30): it is then empty for the day, which
    is what the callers' ``now < start or now > end`` reads, and nothing raises.
    """

    ny = _new_york(moment)
    shift = early_close_shift(ny.date())
    close = session_close(ny.date())
    if not shift or close is None or ny.time() <= close:
        return moment
    return moment - shift


__all__ = [
    "EARLY_CLOSE",
    "NEW_YORK",
    "REGULAR_CLOSE",
    "REGULAR_OPEN",
    "add_sessions",
    "close_relative",
    "early_close_shift",
    "early_closes",
    "holidays",
    "is_session_day",
    "is_session_open",
    "last_closed_session",
    "next_session_day",
    "previous_session_day",
    "session_close",
    "sessions_between",
]
