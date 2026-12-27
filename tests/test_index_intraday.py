"""Candidate 14 (roadmap stage 3; app/research/index_intraday.py). Made-up minutes only: the clock, the lines,
each kind of trade and its costs by hand, no look-ahead, whole runs against a plain re-computation, the days
left out, the mark's edges and the runner's guards."""

from __future__ import annotations

import io
import json
import statistics
import zipfile
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

import scripts.research_index_intraday as runner
from app.research import index_intraday as study_code
from app.research.index_intraday import DECISIONS, day_return, mark, prepare, size_of, study
from app.research.vol_managed import CLOSED_AT_SHORT_NOTICE
from app.utils import market_calendar

END = date(2015, 9, 1)


def _days(first: str, count: int) -> list[date]:
    day, out = date.fromisoformat(first), []
    while len(out) < count:
        if market_calendar.is_session_day(day) and day not in CLOSED_AT_SHORT_NOTICE:
            out.append(day)
        day += timedelta(days=1)
    return out


def _stamps(day: date, minutes: int = 390) -> pd.DatetimeIndex:
    """The minutes of a New York session as the files write them: New York's own time, from 2019 London's
    less five hours."""

    opens = pd.Timestamp(datetime(day.year, day.month, day.day, 9, 30), tz="America/New_York")
    return _written(pd.date_range(opens, periods=minutes, freq="min"))


def _written(moments: pd.DatetimeIndex) -> pd.DatetimeIndex:
    if moments[0].year < 2019:
        return moments.tz_localize(None)
    return moments.tz_convert("Europe/London").tz_localize(None) - pd.Timedelta(5, "h")


def _frame(day: date, closes: np.ndarray, first: float = 100.0, fills: dict[int, float] | None = None) -> pd.DataFrame:
    """A session's bars: each opens at the close before it, but for ``fills`` (by the minute it starts)."""

    opens = np.concatenate([[first], closes[:-1]]).astype(float)
    for minute, price in (fills or {}).items():
        opens[minute] = price
    return pd.DataFrame(
        {"stamp": _stamps(day, len(closes)), "open": opens, "high": np.maximum(opens, closes), "low": np.minimum(opens, closes), "close": closes}
    )


def _before(days: list[date], move: float = 0.01) -> list[pd.DataFrame]:
    """Sessions that open at 100 and stand ``move`` above it all day, then below it, in turn; the last one
    below. So every average move is ``move`` and yesterday's close is 100 x (1 - move)."""

    return [_frame(day, np.full(390, 100.0 * (1 + (move if (len(days) - at) % 2 == 0 else -move)))) for at, day in enumerate(days)]


def _path(*steps: tuple[int, float]) -> np.ndarray:
    """Closes that change to a price at a minute and stay there."""

    closes = np.empty(390)
    for (start, price), end in zip(steps, [*(step[0] for step in steps[1:]), 390], strict=True):
        closes[start:end] = price
    return closes


def _one_day(closes: np.ndarray, fills: dict[int, float] | None = None, move: float = 0.01):
    """The session traded after sixteen quiet ones. With ``move`` 0.01: upper line 101, lower 98.01."""

    days = _days("2015-06-01", 17)
    listed, _ = prepare(pd.concat([*_before(days[:-1], move), _frame(days[-1], closes, fills=fills)]), days[-1] + timedelta(days=1))
    assert listed[-1].kind == "traded" and listed[-1].moves == pytest.approx([move] * 12)
    return listed[-1]


def _trades(session) -> list[tuple]:
    return [(trade["side"], trade["in"], trade["out"], trade["entry"], trade["exit"]) for trade in session.trades]


def test_the_rule_is_the_one_written_down() -> None:
    assert [study_code.clock(at) for at in DECISIONS] == [f"{h}:{m}" for h in range(10, 16) for m in ("00", "30")]
    assert study_code.TRIES == ("sp500_1x", "sp500_by_volatility", "nasdaq100_1x", "nasdaq100_by_volatility")
    assert (study_code.LOOKBACK, study_code.TARGET, study_code.MOST, study_code.COST_BPS) == (14, 0.02, 4.0, 2.5)
    assert study_code.SHOWN_COSTS_BPS == (0.4, 1.5, 4.0, 7.0)
    assert (study_code.MIN_ERRORS, study_code.WORST_FALL, study_code.RISK_KEPT) == (3.0, 0.25, 0.5)
    assert (study_code.MOST_MISSING, study_code.MOST_SKIPPED) == (10, 0.05)
    assert (str(study_code.HELD_BACK_FROM), str(study_code.HELD_BACK_END)) == ("2023-12-01", "2026-12-01")


def test_the_files_clock_on_both_sides_of_each_clock_change() -> None:
    # To 2018 the files carry New York's own time; from 2019 London's less five hours, which is New York's too
    # but for the weeks when New York alone is on summer time (from 10 March and from 27 October 2019).
    for day, source in (
        ("2015-03-06", "09:30"), ("2015-03-09", "09:30"), ("2015-10-30", "09:30"), ("2015-11-02", "09:30"),
        ("2019-03-08", "09:30"), ("2019-03-11", "08:30"), ("2019-03-29", "08:30"), ("2019-04-01", "09:30"),
        ("2019-10-25", "09:30"), ("2019-10-28", "08:30"), ("2019-11-01", "08:30"), ("2019-11-04", "09:30"),
    ):
        stamps = pd.Series(pd.to_datetime([f"{day} {source}", f"{day} {source}"])) + pd.to_timedelta([-1, 0], unit="min")
        local = study_code.in_new_york(stamps)
        assert list(local.dt.strftime("%Y-%m-%d %H:%M")) == [f"{day} 09:29", f"{day} 09:30"]
        bars = pd.DataFrame({"stamp": stamps, "open": [7.0, 8.0], "high": 9.0, "low": 6.0, "close": [7.0, 8.0]})
        listed, _ = study_code.sessions_of(bars, date.fromisoformat(day) + timedelta(days=1))
        assert listed[0].opens[0] == 8.0 and np.isfinite(listed[0].opens).sum() == 1
    assert study_code.in_new_york(pd.Series(pd.to_datetime(["2015-03-08 02:30", "2015-11-01 01:30"]))).isna().all()


def test_a_long_kept_to_the_close_by_hand() -> None:
    # 102 at 10:00 is over 101: bought at 10:01's 102.5, and closed at 16:00's 104.
    session = _one_day(_path((0, 100.0), (29, 102.0), (31, 103.0), (389, 104.0)), {31: 102.5})
    assert _trades(session) == [(1, "10:01", "16:00", 102.5, 104.0)]
    assert session.decisions == [1] * 12
    assert day_return(session, "1x", 0.0) == pytest.approx(0.015)
    assert day_return(session, "1x", 2.5) == pytest.approx((1.5 - 0.00025 * 102.5) / 100.0)


def test_a_short_kept_to_the_close_by_hand() -> None:
    # 98.01 is not under the lower line, 98 is: sold at 10:31, bought back at 16:00.
    session = _one_day(_path((0, 100.0), (29, 98.5), (59, 98.0), (61, 97.0), (389, 96.0)), {61: 97.9})
    assert _trades(session) == [(-1, "10:31", "16:00", 97.9, 96.0)]
    assert day_return(session, "1x", 2.5) == pytest.approx((1.9 - 0.00025 * 97.9) / 100.0)


def test_a_turn_round_and_a_close_with_nothing_after_it_by_hand() -> None:
    steps = _path((0, 100.0), (29, 102.0), (89, 97.0), (149, 99.5), (209, 99.6))
    session = _one_day(steps, {31: 102.2, 91: 97.3, 151: 99.4})
    # Long at 10:01; at 11:00 the price is under the lower line: closed and sold short at the same 97.3; at
    # 12:00 it is back over the lower line: closed, and between the lines nothing is opened.
    assert _trades(session) == [(1, "10:01", "11:01", 102.2, 97.3), (-1, "11:01", "12:01", 97.3, 99.4)]
    assert session.decisions == [1, 1, -1, -1, *[0] * 8]
    assert day_return(session, "1x", 2.5) == pytest.approx((-4.9 - 2.1 - 0.00025 * (102.2 + 97.3)) / 100.0)
    assert day_return(session, "1x", 2.5, side=1) == pytest.approx((-4.9 - 0.00025 * 102.2) / 100.0)
    assert day_return(session, "1x", 2.5, side=-1) == pytest.approx((-2.1 - 0.00025 * 97.3) / 100.0)


def test_a_long_is_closed_under_the_day_s_average_though_it_is_over_the_line() -> None:
    # At 11:00 the price, 101.5, is over the line but under the average of a day that stood at 104.
    session = _one_day(_path((0, 100.0), (5, 104.0), (89, 101.5)))
    assert _trades(session) == [(1, "10:01", "11:01", 104.0, 101.5)] and session.decisions[2:] == [0] * 10
    # And never opened there: the rule would close it at the same time.
    assert not _one_day(_path((0, 100.0), (1, 104.0), (29, 101.5))).trades


def test_a_price_on_the_line_neither_opens_nor_closes() -> None:
    wanted = study_code._wanted
    assert wanted(0, 101.0, 101.0, 98.0, 100.0) == 0 and wanted(1, 101.0, 101.0, 98.0, 100.0) == 1
    assert wanted(0, 98.0, 101.0, 98.0, 100.0) == 0 and wanted(-1, 98.0, 101.0, 98.0, 100.0) == -1
    assert wanted(1, 97.0, 101.0, 98.0, 100.0) == -1 and wanted(-1, 102.0, 101.0, 98.0, 100.0) == 1


def test_the_size_and_the_cost_at_four_times_by_hand() -> None:
    session = _one_day(_path((0, 100.0), (29, 102.0)))
    closes = [101.0, 99.0] * 7 + [101.0]
    spread = statistics.stdev(now / then - 1.0 for then, now in zip(closes, closes[1:], strict=False))
    assert session.volatility == pytest.approx(spread, rel=1e-3)  # fourteen returns, about 2.1% a day
    assert size_of(session, "by_volatility") == pytest.approx(0.02 / session.volatility) and size_of(session, "1x") == 1.0
    # A quiet index (about 0.2% a day) would be nine times: held at four, costs on all of it.
    quiet = _one_day(_path((0, 100.0), (29, 100.2), (389, 100.7)), move=0.001)
    assert 0.02 / quiet.volatility > 9.0 and size_of(quiet, "by_volatility") == 4.0
    assert _trades(quiet) == [(1, "10:01", "16:00", 100.2, 100.7)]
    assert day_return(quiet, "by_volatility", 2.5) == pytest.approx(4.0 * (0.5 - 0.00025 * 100.2) / 100.0)
    assert day_return(quiet, "by_volatility", 0.0) - day_return(quiet, "by_volatility", 2.5) == pytest.approx(4 * 0.00025 * 1.002)


def _random(seed: int, first: str = "2015-01-02", count: int = 45, pull: float = 0.0) -> pd.DataFrame:
    """Sessions of a random walk with a gap overnight; ``pull`` drifts each on in its first half hour's way."""

    rng, price, frames = np.random.default_rng(seed), 100.0, []
    for day in _days(first, count):
        price *= 1 + rng.normal(0, 0.004)
        steps = rng.normal(0, 0.0006, 390)
        steps[30:] += pull * np.sign(steps[:30].sum())
        closes = price * np.exp(np.cumsum(steps))
        frames.append(_frame(day, closes[: 390 - int(market_calendar.early_close_shift(day).total_seconds() // 60)], first=price))
        price = closes[-1]
    return pd.concat(frames, ignore_index=True)


@pytest.mark.parametrize("seed", range(6))
def test_no_later_minute_changes_an_earlier_decision(seed) -> None:
    bars, rng = _random(seed), np.random.default_rng(100 + seed)
    until = date(2015, 4, 1)
    base, _ = prepare(bars, until)
    traded = [session for session in base if session.kind == "traded"]
    assert sum(len(session.trades) for session in traded) > 20
    for _ in range(4):
        chosen = traded[int(rng.integers(len(traded)))]
        minute = int(rng.choice(DECISIONS))
        cut = _stamps(chosen.day)[minute]  # the bar that starts at the decision, and everything after it
        moved = bars.copy()
        later = moved["stamp"] >= cut
        moved.loc[later, ["open", "high", "low", "close"]] = moved.loc[later, ["open", "high", "low", "close"]].mul(rng.uniform(0.9, 1.1, int(later.sum())), axis=0)
        other, _ = prepare(moved, until)
        known = DECISIONS.index(minute) + 1
        for before, after in zip(base, other, strict=True):
            if before.day < chosen.day:
                assert (before.decisions, before.trades, before.volatility) == (after.decisions, after.trades, after.volatility)
            elif before.day == chosen.day:
                assert before.decisions[:known] == after.decisions[:known]
                assert (before.volatility, list(before.moves)) == (after.volatility, list(after.moves))
        assert any(before.decisions != after.decisions for before, after in zip(base, other, strict=True))


def _plain(bars: pd.DataFrame) -> dict[date, list[tuple]]:
    """The trades again from the rule's words, minute by minute from a dictionary of prices."""

    opens, closes = {}, {}
    local = bars["stamp"]  # before 2019: New York's own time
    for moment, first, last in zip(local, bars["open"], bars["close"], strict=True):
        opens.setdefault(moment.date(), {})[moment.strftime("%H:%M")] = first
        closes.setdefault(moment.date(), {})[moment.strftime("%H:%M")] = last
    half_hours = [("09:59", "10:01"), ("10:29", "10:31"), ("10:59", "11:01"), ("11:29", "11:31"), ("11:59", "12:01"), ("12:29", "12:31"),
                  ("12:59", "13:01"), ("13:29", "13:31"), ("13:59", "14:01"), ("14:29", "14:31"), ("14:59", "15:01"), ("15:29", "15:31")]
    days, full, out = sorted(opens), [], {}
    for at, day in enumerate(days):
        if "15:59" not in closes[day]:
            continue
        if len(full) >= 14 and at >= 15:
            start, was = opens[day]["09:30"], closes[days[at - 1]][max(closes[days[at - 1]])]
            position, trades = None, []
            for seen, fill in half_hours:
                usual = sum(abs(closes[d][seen] / opens[d]["09:30"] - 1) for d in full[-14:]) / 14
                high, low = max(start, was) * (1 + usual), min(start, was) * (1 - usual)
                so_far = [price for minute, price in closes[day].items() if minute <= seen]
                average, price = sum(so_far) / len(so_far), closes[day][seen]
                if position and ((position[0] == "long" and price < max(high, average)) or (position[0] == "short" and price > min(low, average))):
                    trades.append((*position, fill, opens[day][fill]))
                    position = None
                if not position and price > high and price > average:
                    position = ("long", fill, opens[day][fill])
                elif not position and price < low and price < average:
                    position = ("short", fill, opens[day][fill])
            if position:
                trades.append((*position, "16:00", closes[day]["15:59"]))
            out[day] = trades
        full.append(day)
    return out


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_whole_runs_match_a_plain_recomputation(seed) -> None:
    bars = _random(seed, first="2015-10-20", count=50)  # across a clock change and two early closes
    listed, _ = prepare(bars, date(2016, 1, 4))
    ours = {s.day: [("long" if side == 1 else "short", came, entry, went, left) for side, came, went, entry, left in _trades(s)] for s in listed if s.kind == "traded"}
    plain = _plain(bars)
    assert set(ours) == set(plain) and sum(map(len, ours.values())) > 20
    assert {side for trades in ours.values() for side, *_ in trades} == {"long", "short"}
    for day, trades in plain.items():
        assert [trade[:2] + trade[3:4] for trade in ours[day]] == [trade[:2] + trade[3:4] for trade in trades]
        assert [trade[2::2] for trade in ours[day]] == [pytest.approx(trade[2::2]) for trade in trades]


def test_early_closes_are_left_out_but_give_yesterday_s_close() -> None:
    bars = _random(4, first="2015-10-20", count=35)
    listed = {session.day: session for session in prepare(bars, date(2015, 12, 9))[0]}
    friday, monday = listed[date(2015, 11, 27)], listed[date(2015, 11, 30)]
    assert friday.kind == "early_close" and not friday.trades and monday.kind == "traded"
    assert monday.before == friday.close == friday.closes[209]  # 12:59's
    assert date(2015, 11, 26) not in listed  # Thanksgiving


def _gappy(day_at: int, minutes: list[int]) -> list:
    bars, days = _random(5, count=30), _days("2015-01-02", 30)
    gone = _stamps(days[day_at])[minutes]
    return prepare(bars[~bars["stamp"].isin(gone)], days[-1] + timedelta(days=1))[0]


def test_days_with_gaps_are_skipped_and_counted() -> None:
    ten = [at for at in range(100, 120) if at not in study_code.NEEDED][:10]
    assert _gappy(20, ten)[20].kind == "traded"  # ten missing minutes are allowed
    assert _gappy(20, [*ten, 125])[20].kind == "gaps"  # eleven are not
    for needed in (0, 29, 31, 359, 361, 389):  # nor is any trading time
        assert _gappy(20, [needed])[20].kind == "gaps", needed
    listed = _gappy(20, list(range(380, 390)))  # no price at the end of the day: none for the next one either
    assert [listed[at].kind for at in (19, 20, 21, 22)] == ["traded", "gaps", "no_close_before", "traded"]
    listed = _gappy(20, list(range(390)))  # no bar at all is a day with gaps, not a day off
    assert [listed[at].kind for at in (20, 21)] == ["gaps", "no_close_before"]
    counted = study_code.coverage(listed)
    assert (counted["sessions"], counted["gaps"], counted["no_close_before"], counted["warm_up"]) == (30, 1, 1, 15)
    assert counted["skipped_pct"] == 6.67 and counted["enough_days"] is False
    assert study_code.coverage(_gappy(20, [0]))["enough_days"] is True  # one of thirty


def test_a_skipped_day_is_not_in_the_averages_of_the_ones_after_it() -> None:
    listed = _gappy(20, [0])
    whole = [session for at, session in enumerate(listed[:25]) if at != 20][-14:]
    moves = np.mean([[abs(session.closes[at - 1] / session.opens[0] - 1) for at in DECISIONS] for session in whole], axis=0)
    assert listed[25].moves == pytest.approx(moves)


def test_bars_that_cannot_be_right_count_as_missing() -> None:
    bars = _frame(date(2015, 6, 1), np.full(390, 100.0))
    bars.loc[5, "close"], bars.loc[6, "low"], bars.loc[7, "open"] = 120.0, 0.0, np.nan
    twice = pd.concat([bars, bars.iloc[[10]], bars.iloc[[11]].assign(open=100.0, high=101.0)])
    good, counts = study_code.tidy(twice)
    assert counts == {"impossible": 3, "given_twice": 2} and len(good) == 386  # an exact repeat is one bar


def test_a_jump_that_comes_back_is_named_by_its_day() -> None:
    closes = np.full(390, 100.0)
    closes[50] = 103.0
    session = _one_day(closes)
    assert study_code.jumps([session]) == [session.day.isoformat()]
    assert study_code.jumps([_one_day(_path((0, 100.0), (50, 103.0)))]) == []  # it stayed


def _returns(errors: float) -> list[float]:
    """Two hundred days whose mean is that many standard errors above zero."""

    base = np.array([0.01, -0.01] * 100)
    return list(base + errors * base.std(ddof=1) / np.sqrt(200))


def test_the_test_years_mark_at_its_edges() -> None:
    assert mark(_returns(3.001), "test", True) == {
        "enough_days": True, "three_errors_above_zero": True, "worst_fall_in_limit": True, "passed": True,
    }
    assert not mark(_returns(2.999), "test", True)["passed"]
    assert not mark(_returns(3.001), "test", False)["passed"]  # too many days skipped: no test
    assert mark([0.05, -0.25, 0.05], "test", True)["worst_fall_in_limit"]
    assert not mark([0.05, -0.2501, 0.05], "test", True)["worst_fall_in_limit"]
    assert not mark([0.05, -0.15, 0.01, -0.13], "test", True)["worst_fall_in_limit"]  # 25.3% in steps
    assert not mark([0.0] * 5, "test", True)["passed"]  # nothing traded


def test_the_held_back_mark_at_its_edges() -> None:
    returns = _returns(1.0)
    ratio = study_code.exact(returns)["per_risk"]
    assert mark(returns, "held_back", True, 1.999 * ratio) == {
        "enough_days": True, "above_zero": True, "half_the_test_years_per_risk": True, "worst_fall_in_limit": True, "passed": True,
    }
    assert not mark(returns, "held_back", True, 2.001 * ratio)["passed"]
    assert not mark(returns, "held_back", True, None)["passed"]
    assert not mark(_returns(-0.1), "held_back", True, -1.0)["passed"]


def test_the_report_adds_up() -> None:
    bars = _random(7, count=65)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(study_code, "HELD_BACK_FROM", date(2015, 4, 1))
        report = study_code.market_report(bars, "sp500", "test")
    listed = [session for session in prepare(bars, date(2015, 4, 1))[0] if session.kind == "traded"]
    small, large = report["tries"]["sp500_1x"], report["tries"]["sp500_by_volatility"]
    returns = [day_return(session, "1x", 2.5) for session in listed]
    assert small["days"] == len(listed) == report["days"]["traded"]
    assert small["mean_day_bps"] == pytest.approx(1e4 * np.mean(returns), abs=6e-4)
    assert small["error_bps"] == pytest.approx(1e4 * np.std(returns, ddof=1) / np.sqrt(len(returns)), abs=6e-4)
    assert small["total_pct"] == pytest.approx(100 * (np.prod(1 + np.array(returns)) - 1), abs=6e-3)
    assert small["longs"]["mean_day_bps"] + small["shorts"]["mean_day_bps"] == pytest.approx(small["mean_day_bps"], abs=2e-3)
    assert small["longs"]["trades"] + small["shorts"]["trades"] == report["trades"] == len(report["every_trade"])
    cheap, dear = (small["other_costs_no_mark"][cost]["mean_day_bps"] for cost in ("0.4", "7.0"))
    assert cheap > small["mean_day_bps"] > dear and list(small["years"]) == ["2015"]
    assert large["mean_size"] == pytest.approx(np.mean([size_of(session, "by_volatility") for session in listed]), abs=6e-4)
    closes = [session.close for session in prepare(bars, date(2015, 4, 1))[0]]
    start = closes[[session.day for session in prepare(bars, date(2015, 4, 1))[0]].index(listed[0].day) - 1]
    assert report["index_held_no_dividends"]["total_pct"] == pytest.approx(100 * (closes[-1] / start - 1), abs=6e-3)


def test_the_test_years_refuse_held_back_bars() -> None:
    bars = _random(1, first="2023-11-20", count=12)
    with pytest.raises(ValueError, match="bars of the held-back ones"):
        study({"sp500": bars, "nasdaq100": bars}, "test")
    with pytest.raises(ValueError, match="judged against the test years"):
        study({"sp500": bars, "nasdaq100": bars}, "held_back")


# The runner, on made-up files in the source's own layout.

SECRET = "7731.3"  # a price that must never be printed


def _zip(bars: pd.DataFrame, name: str) -> bytes:
    text = "\n".join(f"{s:%Y%m%d %H%M%S};{o:.6f};{h:.6f};{lo:.6f};{c:.6f};0" for s, o, h, lo, c in bars.itertuples(index=False))
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        archive.writestr(f"DAT_ASCII_{name}.csv", text)
        archive.writestr(f"DAT_ASCII_{name}.txt", "about this file")
    return packed.getvalue()


def _page(symbol: str, part: str, token: str = "abc") -> bytes:
    year, _, month = part.partition("/")
    fields = {"tk": token, "date": year, "datemonth": f"{year}{int(month):02d}" if month else year, "platform": "ASCII", "timeframe": "M1", "fxpair": symbol}
    inputs = "\n".join(f'<input type="hidden" name="{name}" id="{name}" value="{value}" />' for name, value in fields.items())
    return f'<html><form id="file_down" name="file_down" method="POST" action="/get.php">{inputs}</form></html>'.encode()


class _Site:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files, self.asked = files, []

    def __call__(self, url, *, form=None, referer=None):
        self.asked.append(url)
        if form is None:
            _, _, rest = url.partition("quotes/")
            symbol, _, part = rest.partition("/")
            return _page(symbol.upper(), part, token=f"{symbol}-{part}")
        year, month = form["date"], form["datemonth"][4:]
        assert form["tk"] == f"{form['fxpair'].lower()}-{year}{f'/{int(month)}' if month else ''}" and referer
        return self.files[f"{form['fxpair']}_{form['datemonth']}.zip"]


@pytest.fixture(scope="module")
def made_up() -> dict[str, bytes]:
    """Both indexes, September 2023 to February 2024, each day going on the way it began: every try passes."""

    files = {}
    for seed, symbol in enumerate(("SPXUSD", "NSXUSD")):
        bars = _random(seed, first="2023-09-01", count=122, pull=0.0001)
        for name, chosen in (("2023", bars["stamp"].dt.year == 2023), ("202401", bars["stamp"].dt.month == 1), ("202402", bars["stamp"].dt.month == 2)):
            files[f"{symbol}_{name}.zip"] = _zip(bars[chosen], f"{symbol}_M1_{name}")
    return files


@pytest.fixture
def ready(monkeypatch, tmp_path, made_up):
    log = tmp_path / "OPS_LOG.md"
    log.write_text("nothing yet")
    monkeypatch.setattr(runner, "PARTS", ["2023", "2024/1", "2024/2"])
    monkeypatch.setattr(runner, "LOG", log)
    monkeypatch.setattr(runner, "code_state", lambda: {"commit": "abc", "clean": True})
    monkeypatch.setattr(runner, "same_study_code", lambda commit: commit == "abc")
    monkeypatch.setattr(study_code, "HELD_BACK_END", date(2024, 3, 1))
    return tmp_path / "prices", log, _Site(dict(made_up))


def _main(monkeypatch, directory, step) -> int:
    monkeypatch.setattr(runner.sys, "argv", ["research_index_intraday.py", step, "--dir", str(directory)])
    return runner.main()


def test_the_files_asked_for_are_every_year_and_every_month_of_the_last() -> None:
    assert runner.PARTS[0] == "2010" and runner.PARTS[15:17] == ["2025", "2026/1"] and runner.PARTS[-1] == "2026/11" and len(runner.PARTS) == 27
    assert runner.file_name("SPXUSD", "2026/7") == "SPXUSD_202607.zip" and runner.file_name("NSXUSD", "2015") == "NSXUSD_2015.zip"
    assert runner.PAUSE >= 3.0


def test_a_form_for_another_file_is_refused() -> None:
    assert runner.form_of(_page("SPXUSD", "2026/7").decode(), "SPXUSD", "2026/7")["datemonth"] == "202607"
    for page in (_page("NSXUSD", "2015"), _page("SPXUSD", "2014"), b"<html></html>"):
        with pytest.raises(runner.Stopped):
            runner.form_of(page.decode(), "SPXUSD", "2015")


def test_the_fetch_prints_no_price_and_goes_on_where_it_stopped(ready, capsys) -> None:
    directory, _, site = ready
    whole = site.files["NSXUSD_202401.zip"]
    site.files["NSXUSD_202401.zip"] = b"<html>later</html>"
    assert runner.fetch(directory, site) == 5 and not (directory / runner.MANIFEST).exists()
    assert "NSXUSD_202401.zip: the answer is not a zip file" in capsys.readouterr().out
    asked, site.files["NSXUSD_202401.zip"] = len(site.asked), whole
    assert runner.fetch(directory, site) == 0
    assert len(site.asked) == asked + 4  # two files left, a page and a file each
    *lines, last = capsys.readouterr().out.strip().split("\n")
    assert last == f"manifest sha256 {runner._sha(directory / runner.MANIFEST)}" and len(lines) == 6
    assert lines[0].split() == ["SPXUSD_2023.zip", lines[0].split()[1], "2023-09-01", "2023-12-29"]
    assert all(len(line.split()) == 4 and "." not in line.split()[1] for line in lines)
    assert runner.fetch(directory, site) == 6


def test_a_line_that_cannot_be_read_is_not_shown() -> None:
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        archive.writestr("a.csv", f"20230901 093000;1;1;1;1;0\n20231201 093000;{SECRET}x;1;1;1;0")
    with pytest.raises(ValueError) as error:
        runner.read_minutes(packed.getvalue(), "a.zip")
    assert str(error.value) == "a.zip: a line that cannot be read" and error.value.__suppress_context__
    assert len(runner.read_minutes(packed.getvalue(), "a.zip", before="20231201")) == 1  # dropped unread


def test_the_test_step_opens_no_later_file_and_is_refused_until_all_is_in_place(ready, monkeypatch, capsys) -> None:
    directory, log, site = ready
    assert _main(monkeypatch, directory, "test") == 12  # nothing fetched
    assert runner.fetch(directory, site) == 0
    assert _main(monkeypatch, directory, "test") == 9  # not in the log
    log.write_text(runner._sha(directory / runner.MANIFEST))
    monkeypatch.setattr(runner, "code_state", lambda: {"commit": "abc", "clean": False})
    assert _main(monkeypatch, directory, "test") == 8
    monkeypatch.setattr(runner, "code_state", lambda: {"commit": "abc", "clean": True})
    for name in ("SPXUSD_202401.zip", "NSXUSD_202402.zip"):
        (directory / name).unlink()
    capsys.readouterr()
    assert _main(monkeypatch, directory, "test") == 0
    saved = json.loads((directory / runner.TEST_REPORT).read_text())
    assert saved["markets"]["sp500"]["days"]["to"] == "2023-11-30" and all(saved["passed"].values())
    out = capsys.readouterr().out
    assert runner._sha(directory / runner.TEST_REPORT) in out and "every_trade" not in out
    assert _main(monkeypatch, directory, "test") == 4


def test_an_index_with_too_many_days_skipped_gets_no_figures(ready, monkeypatch, capsys) -> None:
    directory, log, site = ready
    assert runner.fetch(directory, site) == 0
    log.write_text(runner._sha(directory / runner.MANIFEST))
    capsys.readouterr()
    with monkeypatch.context() as patch:
        patch.setattr(study_code, "MOST_SKIPPED", -0.01)
        patch.setattr(study_code, "trade_day", lambda _: pytest.fail("a trade was worked out"))
        assert _main(patch, directory, "test") == 13
    assert "bps" not in capsys.readouterr().out and not (directory / runner.TEST_REPORT).exists()
    # One index alone: it has its days and no figure, cannot pass, and the other is judged.
    whole = {market: runner._bars(directory, held_back=False)[market] for market in study_code.MARKETS}
    opens = whole["nasdaq100"]["stamp"].dt.strftime("%H%M") == "0930"
    whole["nasdaq100"] = whole["nasdaq100"][~(opens & (whole["nasdaq100"]["stamp"].dt.day < 5))]
    result = study(whole, "test")
    left = result["markets"]["nasdaq100"]
    assert set(left) == {"no_test", "days", "bars_left_out", "tries"} and left["no_test"] and left["tries"] == {}
    assert result["passed"] == {"sp500_1x": True, "sp500_by_volatility": True, "nasdaq100_1x": False, "nasdaq100_by_volatility": False}


def test_the_held_back_step(ready, monkeypatch) -> None:
    directory, log, site = ready
    assert runner.fetch(directory, site) == 0
    log.write_text(runner._sha(directory / runner.MANIFEST))
    assert _main(monkeypatch, directory, "test") == 0
    path = directory / runner.TEST_REPORT
    assert _main(monkeypatch, directory, "held-back") == 2  # the report is not in the log
    log.write_text(log.read_text() + runner._sha(path))
    monkeypatch.setattr(runner, "same_study_code", lambda _: False)
    assert _main(monkeypatch, directory, "held-back") == 10
    monkeypatch.setattr(runner, "same_study_code", lambda _: True)
    assert _main(monkeypatch, directory, "held-back") == 0
    saved, test = json.loads((directory / runner.HELD_BACK_REPORT).read_text()), json.loads(path.read_text())
    days = saved["markets"]["nasdaq100"]["days"]
    assert (days["from"], days["to"], days["warm_up"]) == ("2023-12-01", "2024-02-29", 0)
    ours, theirs = (report["markets"]["sp500"]["tries"]["sp500_1x"] for report in (saved, test))
    assert ours["mark"]["half_the_test_years_per_risk"] == (ours["per_risk_exact"] >= theirs["per_risk_exact"] / 2)
    assert saved["passed_both"] == saved["passed"]
    assert _main(monkeypatch, directory, "held-back") == 7


def test_the_held_back_years_stay_unread_when_nothing_passed(ready, monkeypatch, capsys) -> None:
    directory, log, site = ready
    assert runner.fetch(directory, site) == 0
    monkeypatch.setattr(study_code, "MIN_ERRORS", 1000.0)
    log.write_text(runner._sha(directory / runner.MANIFEST))
    assert _main(monkeypatch, directory, "test") == 0
    log.write_text(log.read_text() + runner._sha(directory / runner.TEST_REPORT))
    assert _main(monkeypatch, directory, "held-back") == 3
    assert "stay unread" in capsys.readouterr().out and not (directory / runner.HELD_BACK_REPORT).exists()


def test_a_changed_file_is_refused(ready, monkeypatch) -> None:
    directory, log, site = ready
    assert runner.fetch(directory, site) == 0
    log.write_text(runner._sha(directory / runner.MANIFEST))
    (directory / "SPXUSD_2023.zip").write_bytes(site.files["NSXUSD_2023.zip"])
    with pytest.raises(ValueError, match="SPXUSD_2023.zip is not the file in the manifest"):
        _main(monkeypatch, directory, "test")


def test_the_daily_pause_shows_whether_the_clock_is_read_rightly() -> None:
    def around(first: str, count: int, *, as_the_site_says: bool = False) -> pd.Series:
        kept = []
        for day in _days(first, count):
            local = pd.date_range(pd.Timestamp(day, tz="America/New_York"), periods=1440, freq="min")
            local = local[local.hour != 17]  # shut from 17:00 to 18:00 in New York
            kept.append(local.tz_convert("Etc/GMT+5").tz_localize(None) if as_the_site_says else _written(local))
        return pd.Series(np.concatenate(kept))

    weeks = (("2015-01-12", 8), ("2015-07-06", 8), ("2020-01-13", 8), ("2020-07-06", 8), ("2020-03-10", 8))
    names = ("2015 winter", "2015 summer", "2020 winter", "2020 summer", "2020 New York alone")
    assert runner.pause_times(pd.concat([around(*week) for week in weeks])) == dict.fromkeys(names, "17:00 to 18:00")
    wrong = runner.pause_times(pd.concat([around(*week, as_the_site_says=True) for week in weeks]))
    assert [wrong[name] for name in names] == ["17:00 to 18:00", "16:00 to 17:00"] * 2 + ["17:00 to 18:00"]


def test_the_coverage_step_shows_counts_dates_and_times_only(ready, monkeypatch, capsys) -> None:
    directory, _, site = ready
    assert runner.fetch(directory, site) == 0
    capsys.readouterr()
    assert _main(monkeypatch, directory, "coverage") == 0
    lines = capsys.readouterr().out.strip().split("\n")
    assert len(lines) == 8 and '"traded": 47' in lines[1] and '"early_close": 1' in lines[1]
    assert not any(word in "\n".join(lines) for word in ("bps", "return", "price", "fall"))
