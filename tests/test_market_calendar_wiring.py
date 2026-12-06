"""The session calendar where the bot uses it (2026-12-06).

The scan schedule, the exploration lane's last intraday entry and promotion's regular hours on a
market holiday (Christmas Day 2026, a Friday) and on an early-close day (Christmas Eve 2026, a
Thursday that ends at 13:00 New York). New York is UTC-5 on these dates.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.screener import scan_promotion
from app.workflow import exploration, schedule
from app.workflow.service import SignalWorkflowService

NEW_YORK = ZoneInfo("America/New_York")


def _ny(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=NEW_YORK)


class _Service:
    """Only what the schedule helpers read: a clock, the settings and the last-run marks."""

    def __init__(self, now: datetime) -> None:
        self.now = now
        self.runtime_state: dict[str, str] = {}
        self.settings = SimpleNamespace(
            schedule_timezone="America/New_York",
            intraday_repeated_scan_enabled=True,
            intraday_scan_start_local="10:00",
            intraday_scan_end_local="15:30",
            intraday_scan_interval_minutes=15,
            intelligent_scan_enabled=True,
            intelligent_scan_start_local="09:45",
            intelligent_scan_end_local="15:45",
            intelligent_scan_interval_minutes=15,
        )

    def _local_now(self) -> datetime:
        return self.now

    def _schedule_zone(self) -> ZoneInfo:
        return NEW_YORK

    def _parse_time(self, raw: str) -> tuple[int, int]:
        return schedule.parse_time(raw)

    def _combine_local_time(self, current: datetime, raw: str) -> datetime:
        return schedule.combine_local_time(self, current, raw)

    def _is_due(self, state_key: str, interval_minutes: int) -> bool:
        return True

    _next_named_due_at = SignalWorkflowService._next_named_due_at
    _next_interval_due_at = SignalWorkflowService._next_interval_due_at


def test_a_holiday_is_not_a_market_day() -> None:
    assert schedule.is_market_day(_ny(23, 11))
    assert schedule.is_market_day(_ny(24, 11))  # the half day is a session
    assert not schedule.is_market_day(_ny(25, 11))  # Christmas Day
    assert not schedule.is_market_day(_ny(26, 11))  # Saturday
    assert not schedule.is_market_day(datetime(2026, 11, 26, 11, tzinfo=NEW_YORK))  # Thanksgiving
    assert schedule.next_market_day(_ny(25, 11)).date() == _ny(28, 0).date()


def test_no_scan_is_due_on_a_holiday() -> None:
    for day, due in ((23, True), (25, False)):
        service = _Service(_ny(day, 11))
        assert schedule.intraday_scan_due(service) is due, day
        assert schedule.intelligent_scan_due(service) is due, day
        assert schedule.named_scan_due(service, "workflow:last_market_open_scan_at", True, "09:35") is due
        assert schedule.named_scan_due(service, "workflow:last_premarket_scan_at", True, "08:30") is due


@pytest.mark.parametrize(
    "day, moment, intraday, intelligent, end_of_day",
    [
        # A full session: the windows end at 15:30 and 15:45, the last scan is at 15:50.
        (23, (12, 31), True, True, False),
        (23, (15, 30), True, True, False),
        (23, (15, 31), False, True, False),
        (23, (15, 46), False, False, False),
        (23, (15, 50), False, False, True),
        # The half day ends at 13:00: every one of those is three hours earlier.
        (24, (12, 30), True, True, False),
        (24, (12, 31), False, True, False),
        (24, (12, 46), False, False, False),
        (24, (12, 49), False, False, False),
        (24, (12, 50), False, False, True),
        # After the early close nothing intraday is due (it kept scanning until 15:30 before).
        (24, (13, 30), False, False, True),
        (24, (15, 0), False, False, True),
    ],
)
def test_the_scan_windows_end_with_an_early_close(
    day, moment, intraday, intelligent, end_of_day
) -> None:
    service = _Service(_ny(day, *moment))
    assert schedule.intraday_scan_due(service) is intraday
    assert schedule.intelligent_scan_due(service) is intelligent
    assert (
        schedule.named_scan_due(service, "workflow:last_end_of_day_scan_at", True, "15:50")
        is end_of_day
    )


def test_morning_times_do_not_move_on_an_early_close_day() -> None:
    service = _Service(_ny(24, 9, 34))
    assert not schedule.named_scan_due(service, "workflow:last_market_open_scan_at", True, "09:35")
    service.now = _ny(24, 9, 35)
    assert schedule.named_scan_due(service, "workflow:last_market_open_scan_at", True, "09:35")
    assert schedule.combine_local_time(service, _ny(24, 0), "10:00") == _ny(24, 10, 0)
    assert schedule.combine_local_time(service, _ny(24, 0), "15:30") == _ny(24, 12, 30)
    assert schedule.combine_local_time(service, _ny(23, 0), "15:30") == _ny(23, 15, 30)


def test_the_next_due_time_skips_the_holiday_and_knows_the_early_close() -> None:
    service = _Service(_ny(24, 10))
    # Christmas Eve morning: the end-of-day scan is due at 12:50 that day.
    assert service._next_named_due_at("15:50", _ny(24, 10)) == _ny(24, 12, 50).isoformat()
    # After it: the next one is Monday 28 December (Christmas Day and the weekend have none).
    assert service._next_named_due_at("15:50", _ny(24, 13, 30)) == _ny(28, 15, 50).isoformat()
    assert service._next_named_due_at("09:35", _ny(25, 8)) == _ny(28, 9, 35).isoformat()
    # The intraday rotation: over at 12:30 on the half day, back on Monday at 10:00.
    assert (
        service._next_interval_due_at("workflow:last_intraday_scan_at", 15, "10:00", "15:30", _ny(24, 12, 31))
        == _ny(28, 10, 0).isoformat()
    )
    assert (
        service._next_interval_due_at("workflow:last_intraday_scan_at", 15, "10:00", "15:30", _ny(25, 11))
        == _ny(28, 10, 0).isoformat()
    )


def test_the_exploration_lane_s_last_intraday_entry_moves_with_an_early_close() -> None:
    assert not exploration._late_for_intraday(_ny(23, 15, 29))
    assert exploration._late_for_intraday(_ny(23, 15, 30))
    # The half day: the flatten is ten minutes before 13:00, so the last entry is 12:30.
    assert not exploration._late_for_intraday(_ny(24, 12, 29))
    assert exploration._late_for_intraday(_ny(24, 12, 30))
    assert exploration._late_for_intraday(_ny(24, 14, 0))


def test_promotion_s_regular_hours_follow_the_calendar(monkeypatch) -> None:
    required = SimpleNamespace(paper_exploration_require_regular_hours=True)
    for moment, expected in (
        (_ny(23, 9, 29), False),
        (_ny(23, 9, 30), True),
        (_ny(23, 15, 59), True),
        (_ny(23, 16, 0), False),
        (_ny(24, 12, 59), True),
        (_ny(24, 13, 0), False),  # the early close
        (_ny(25, 11, 0), False),  # Christmas Day
        (_ny(26, 11, 0), False),  # Saturday
    ):
        monkeypatch.setattr(scan_promotion, "utc_now", lambda moment=moment: moment)
        assert scan_promotion._regular_market_hours_open(required) is expected, moment
    monkeypatch.setattr(scan_promotion, "utc_now", lambda: _ny(25, 11, 0))
    not_required = SimpleNamespace(paper_exploration_require_regular_hours=False)
    assert scan_promotion._regular_market_hours_open(not_required) is True
