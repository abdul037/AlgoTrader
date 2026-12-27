"""Candidate 14 (roadmap stage 3; app/research/index_intraday.py). Made-up minutes only: the volume-weighted
average, each kind of trade and its costs by hand, no look-ahead, whole runs against a plain re-computation, the days
left out, the mark's edges and the runner's guards."""

from __future__ import annotations

import json
import statistics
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
    """The minutes of a New York session, in New York's own time as the files have them."""

    return pd.date_range(datetime(day.year, day.month, day.day, 9, 30), periods=minutes, freq="min")


def _frame(
    day: date, closes: np.ndarray, first: float = 100.0, fills: dict[int, float] | None = None, volumes: np.ndarray | float = 1000.0,
) -> pd.DataFrame:
    """A session's bars: each opens at the close before it, but for ``fills`` (by the minute it starts)."""

    opens = np.concatenate([[first], closes[:-1]]).astype(float)
    for minute, price in (fills or {}).items():
        opens[minute] = price
    return pd.DataFrame({
        "stamp": _stamps(day, len(closes)), "open": opens, "high": np.maximum(opens, closes), "low": np.minimum(opens, closes),
        "close": closes, "volume": volumes,
    })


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


def _one_day(closes: np.ndarray, fills: dict[int, float] | None = None, move: float = 0.01, volumes: np.ndarray | float = 1000.0):
    """The session traded after sixteen quiet ones. With ``move`` 0.01: upper line 101, lower 98.01."""

    days = _days("2015-06-01", 17)
    listed, _ = prepare(pd.concat([*_before(days[:-1], move), _frame(days[-1], closes, fills=fills, volumes=volumes)]), days[-1] + timedelta(days=1))
    assert listed[-1].kind == "traded" and listed[-1].moves == pytest.approx([move] * 12)
    return listed[-1]


def _trades(session) -> list[tuple]:
    return [(trade["side"], trade["in"], trade["out"], trade["entry"], trade["exit"]) for trade in session.trades]


def test_the_rule_is_the_one_written_down() -> None:
    assert [study_code.clock(at) for at in DECISIONS] == [f"{h}:{m}" for h in range(10, 16) for m in ("00", "30")]
    assert study_code.TRIES == ("spy_1x", "spy_by_volatility", "qqq_1x", "qqq_by_volatility")
    assert (study_code.LOOKBACK, study_code.TARGET, study_code.MOST, study_code.COST_BPS) == (14, 0.02, 4.0, 2.5)
    assert study_code.SHOWN_COSTS_BPS == (0.4, 1.5, 4.0, 7.0)
    assert (study_code.MIN_ERRORS, study_code.WORST_FALL, study_code.RISK_KEPT) == (2.0, 0.25, 0.5)
    assert (study_code.MOST_MISSING, study_code.MOST_SKIPPED) == (10, 0.05)
    assert (str(study_code.HELD_BACK_FROM), str(study_code.HELD_BACK_END)) == ("2023-12-01", "2026-12-01")


def test_the_volume_weighted_average_by_hand() -> None:
    # (101 + 99 + 100) / 3 = 100 on 100 shares, (105 + 99 + 102) / 3 = 102 on 300, (108 + 100 + 107) / 3 = 105 on 100.
    bars = pd.DataFrame({
        "stamp": _stamps(date(2015, 6, 1), 4), "open": [100.0, 100.0, 103.0, 110.0], "high": [101.0, 105.0, 108.0, 200.0],
        "low": [99.0, 99.0, 100.0, 90.0], "close": [100.0, 102.0, 107.0, 110.0], "volume": [100.0, 300.0, 100.0, 9e9],
    })
    session = study_code.sessions_of(bars, date(2015, 6, 2))[0][0]
    assert study_code.average_price(session, 1) == 100.0
    assert study_code.average_price(session, 2) == pytest.approx((10_000 + 30_600) / 400)  # 101.5
    assert study_code.average_price(session, 3) == pytest.approx((10_000 + 30_600 + 10_500) / 500)  # 102.2, not the fourth
    without = study_code.sessions_of(bars.drop(index=1), date(2015, 6, 2))[0][0]
    assert study_code.average_price(without, 3) == pytest.approx((10_000 + 10_500) / 200)  # a missing minute weighs nothing


def test_the_volume_decides_where_the_average_stands() -> None:
    # Ten minutes at 100, then 104, and 101.5 at 10:00: over the upper line, 101. The plain average is about 102.6
    # and the price under it. With the first minutes' volume a hundred times the rest it is about 100: bought.
    closes = _path((0, 100.0), (10, 104.0), (29, 101.5))
    heavy = np.where(np.arange(390) < 10, 100_000.0, 1000.0)
    assert _one_day(closes).decisions[0] == 0
    bought = _one_day(closes, volumes=heavy)
    assert bought.decisions[0] == 1 and _trades(bought)[0][:2] == (1, "10:01")
    # And it closes: at 11:00 the price is 103, over the line. Two million shares at 105 before it put the average above.
    closes = _path((0, 100.0), (29, 102.0), (40, 105.0), (89, 103.0))
    assert _one_day(closes).decisions[2] == 1
    late = np.where(np.arange(390) == 50, 2_000_000.0, 1000.0)
    assert _trades(_one_day(closes, volumes=late)) == [(1, "10:01", "11:01", 102.0, 103.0)]


def test_the_minute_that_starts_at_a_decision_is_not_in_its_average() -> None:
    # Over the line at 10:00. The bar that starts then trades at 150 with nearly all of the day's volume: the average
    # it makes is far over the price, but is known only a minute later, so 10:00 buys and 10:30 closes.
    closes = _path((0, 100.0), (29, 102.0), (30, 150.0), (31, 102.0))
    session = _one_day(closes, volumes=np.where(np.arange(390) == 30, 1e9, 1000.0))
    assert _trades(session) == [(1, "10:01", "10:31", 150.0, 102.0)]
    assert session.decisions[:2] == [1, 0]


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
        length = 390 - int(market_calendar.early_close_shift(day).total_seconds() // 60)
        bars = _frame(day, closes[:length], first=price, volumes=np.round(rng.lognormal(10, 1, length)))
        bars["high"] *= 1 + rng.uniform(0, 0.0005, length)
        bars["low"] *= 1 - rng.uniform(0, 0.0005, length)
        frames.append(bars)
        price = closes[length - 1]
    return pd.concat(frames, ignore_index=True)


@pytest.mark.parametrize("seed", range(6))
def test_no_later_minute_changes_an_earlier_decision(seed) -> None:
    bars, rng = _random(seed), np.random.default_rng(100 + seed)
    until = date(2015, 4, 1)
    base, _ = prepare(bars, until)
    traded = [session for session in base if session.kind == "traded"]
    assert sum(len(session.trades) for session in traded) > 20
    for _ in range(8):
        chosen = traded[int(rng.integers(len(traded)))]
        minute = int(rng.choice(DECISIONS))
        cut = _stamps(chosen.day)[minute]  # the bar that starts at the decision, and everything after it
        moved = bars.copy()
        later = moved["stamp"] >= cut
        moved.loc[later, ["open", "high", "low", "close"]] = moved.loc[later, ["open", "high", "low", "close"]].mul(rng.uniform(0.9, 1.1, int(later.sum())), axis=0)
        moved.loc[later, "volume"] *= 1e6 * rng.uniform(0.5, 2.0, int(later.sum()))  # any of it in an average would decide it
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

    opens, closes, weighed = {}, {}, {}
    for moment, first, high, low, last, volume in bars.itertuples(index=False):
        minute = moment.strftime("%H:%M")
        opens.setdefault(moment.date(), {})[minute] = first
        closes.setdefault(moment.date(), {})[minute] = last
        weighed.setdefault(moment.date(), {})[minute] = ((high + low + last) / 3, volume)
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
                so_far = [pair for minute, pair in weighed[day].items() if minute <= seen]
                average, price = sum(typical * volume for typical, volume in so_far) / sum(volume for _, volume in so_far), closes[day][seen]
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
    bars = _random(seed, first="2015-10-20", count=50)  # with two early closes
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
    # The page gives the minutes after 13:00 too, when a few trades still print: they are not the day's close.
    after = _frame(friday.day, np.full(390, 250.0), first=250.0, volumes=5.0).iloc[210:]
    again = {session.day: session for session in prepare(pd.concat([bars, after]), date(2015, 12, 9))[0]}
    assert again[monday.day].before == friday.close and again[monday.day].trades == monday.trades


def _gappy(day_at: int, minutes: list[int]) -> list:
    bars, days = _random(5, count=30), _days("2015-01-02", 30)
    gone = _stamps(days[day_at])[minutes]
    return prepare(bars[~bars["stamp"].isin(gone)], days[-1] + timedelta(days=1))[0]


def test_days_with_gaps_are_skipped_and_counted() -> None:
    ten = [at for at in range(100, 120) if at % 30 not in (1, 29)][:10]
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
    day, following = (session.day.isoformat() for session in listed[20:22])
    assert study_code.skipped(listed) == {day: "390 minutes missing, 26 trading times among them", following: "no close the session before"}
    assert list(study_code.skipped(_gappy(20, [*ten, 125])).values()) == ["11 minutes missing"]
    assert list(study_code.skipped(_gappy(20, [31])).values()) == ["1 minutes missing, 10:01 among them"]


def test_a_morning_far_from_the_close_before_stops_the_test() -> None:
    bars = _random(5, count=60)
    day = _days("2015-01-02", 60)[40]
    halved = bars.copy()
    halved.loc[halved["stamp"] >= pd.Timestamp(day), ["open", "high", "low", "close"]] /= 2.0
    until = date(2015, 4, 1)
    assert study_code.far_mornings(prepare(bars, until)[0]) == []
    assert study_code.far_mornings(prepare(halved, until)[0]) == [day.isoformat()]
    with pytest.raises(ValueError, match=f"spy: a split or a fault on {day}"):
        study_code.market_report(halved, "spy", "test")


def test_a_skipped_day_is_not_in_the_averages_of_the_ones_after_it() -> None:
    listed = _gappy(20, [0])
    whole = [session for at, session in enumerate(listed[:25]) if at != 20][-14:]
    moves = np.mean([[abs(session.closes[at - 1] / session.opens[0] - 1) for at in DECISIONS] for session in whole], axis=0)
    assert listed[25].moves == pytest.approx(moves)


def test_bars_that_cannot_be_right_count_as_missing() -> None:
    bars = _frame(date(2015, 6, 1), np.full(390, 100.0))
    bars.loc[5, "close"], bars.loc[6, "low"], bars.loc[7, "open"] = 120.0, 0.0, np.nan
    bars.loc[8, "volume"], bars.loc[9, "volume"] = 0.0, np.nan
    twice = pd.concat([bars, bars.iloc[[10]], bars.iloc[[11]].assign(volume=7.0)])
    good, counts = study_code.tidy(twice)
    assert counts == {"impossible": 5, "given_twice": 2} and len(good) == 384  # an exact repeat is one bar


@pytest.mark.parametrize(("minute", "column", "price", "named"), [
    (50, "close", 103.0, "10:20 close"), (31, "open", 98.0, "10:01 open"), (200, "high", 101.1, "12:50 high"), (200, "low", 98.9, "12:50 low"),
    (0, "open", 102.0, "09:30 open"), (0, "low", 98.0, "09:30 low"), (0, "close", 97.0, "09:30 close"),
    (389, "close", 102.0, "15:59 close"), (389, "open", 98.0, "15:59 open"), (389, "high", 102.0, "15:59 high"),
])
def test_a_price_far_from_the_minutes_beside_it_is_named_by_day_and_time(minute, column, price, named) -> None:
    bars = _frame(date(2015, 6, 1), np.full(390, 100.0))
    bars.loc[minute, column] = price
    bars["high"], bars["low"] = bars[["open", "high", "low", "close"]].max(axis=1), bars[["open", "high", "low", "close"]].min(axis=1)
    listed = study_code.sessions_of(bars, date(2015, 6, 2))[0]
    edge = {"open": "", "close": "", "high": None, "low": None}[column]
    if edge is not None:  # an open or a close out there takes its minute's high or low with it
        beyond = "high" if price > 100 else "low"
        named = named.replace(column, ", ".join(name for name in ("open", "high", "low", "close") if name in (column, beyond)))
    assert study_code.far_prices(listed) == {"2015-06-01": [named]}
    assert np.isfinite(listed[0].closes).all()  # named, not removed


def test_what_is_not_far_is_not_named() -> None:
    def named(closes: np.ndarray, **changed) -> dict:
        bars = _frame(date(2015, 6, 1), closes)
        for column, (minute, price) in changed.items():
            bars.loc[minute, column] = price
        return study_code.far_prices(study_code.sessions_of(bars, date(2015, 6, 2))[0])

    assert named(_path((0, 100.0), (50, 103.0))) == {}  # it moved and stayed
    assert named(np.full(390, 100.0), high=(200, 100.9), low=(300, 99.1)) == {}  # under 1%
    whole = named(np.full(390, 100.0), open=(200, 103.0), high=(200, 103.0), low=(200, 103.0), close=(200, 103.0))
    assert whole == {"2015-06-01": ["12:50 open, high, low, close"]}  # a whole minute out there
    # On an early close the minutes after 13:00 are not read.
    friday = _frame(date(2015, 11, 27), np.full(390, 100.0))
    friday.loc[300, "high"] = 150.0
    assert study_code.far_prices(study_code.sessions_of(friday, date(2015, 11, 28))[0]) == {}


def _halted(day: date, gone: list[str]) -> dict:
    """Sessions from February 2020 on; ``day`` has no bar at the times in ``gone``."""

    bars = _random(9, first="2020-02-03", count=35)
    out = bars["stamp"].isin([pd.Timestamp(f"{day} {time}") for time in gone])
    return {session.day: session for session in prepare(bars[~out], date(2020, 3, 24))[0]}


def _times(first: str, last: str) -> list[str]:
    return [study_code.clock(at) for at in range(390) if first <= study_code.clock(at) <= last]


def test_the_halted_minutes_by_hand() -> None:
    # 09:34:13 to 09:49:13 and so on: the fourteen minutes wholly inside, not the two it began and ended in.
    for day, first, last in ((9, "09:35", "09:48"), (12, "09:36", "09:49"), (16, "09:31", "09:44"), (18, "12:57", "13:10")):
        halted = study_code.in_halt(date(2020, 3, day))
        assert [study_code.clock(at) for at in np.flatnonzero(halted)] == _times(first, last) and halted.sum() == 14
    assert not study_code.in_halt(date(2020, 3, 10)).any() and len(study_code.HALTS) == 4


@pytest.mark.parametrize(("day", "first", "last"), [(9, "09:35", "09:48"), (12, "09:36", "09:49"), (16, "09:31", "09:44")])
def test_a_halted_day_counts_and_its_other_missing_minutes_still_do(day, first, last) -> None:
    halted, when = _times(first, last), date(2020, 3, day)
    others = _times("14:02", "14:11")  # ten, none of them a trading time
    assert _halted(when, halted)[when].kind == "traded"
    assert _halted(when, [*halted, *others])[when].kind == "traded"
    over = _halted(when, [*halted, *others, "14:12"])
    assert over[when].kind == "gaps" and study_code.skipped(list(over.values())) == {str(when): "11 minutes missing"}
    assert _halted(when, [*halted, "10:01"])[when].kind == "gaps"  # it needs its trading times
    # The same minutes on the day after are missing.
    after = _days(str(when), 2)[1]
    assert _halted(after, halted)[after].kind == "gaps"


MARCH_18 = date(2020, 3, 18)
HALT_18 = range(207, 221)  # 12:57 to 13:10


def _day_of_halt(day: date, closes: np.ndarray, gone, fills: dict[int, float] | None = None, extra: pd.DataFrame | None = None):
    """``day`` after sixteen quiet sessions (upper line 101, lower 98.01), without the bars that start in ``gone``."""

    days = [each for each in _days("2020-02-03", 40) if each <= day][-17:]
    last = _frame(day, closes, fills=fills)
    listed, _ = prepare(pd.concat([*_before(days[:-1]), last.drop(index=list(gone)), *([] if extra is None else [extra])]), day + timedelta(days=1))
    assert days[-1] == day and listed[-1].day == day
    return listed[-1]


def test_a_position_held_into_the_halt_is_closed_at_the_first_price_after_it() -> None:
    # Bought at 10:01. 97 at 12:56, the last price before the halt: at 13:00 it is under both lines, so the long is
    # closed and a short opened, both at the 95 the 13:11 bar opens at. The short is bought back at 16:00's 94.
    closes = _path((0, 100.0), (29, 102.0), (206, 97.0), (221, 95.5), (389, 94.0))
    session = _day_of_halt(MARCH_18, closes, HALT_18, fills={221: 95.0})
    assert session.kind == "traded"
    assert _trades(session) == [(1, "10:01", "13:11", 102.0, 95.0), (-1, "13:11", "16:00", 95.0, 94.0)]
    assert session.decisions == [1] * 6 + [-1] * 6  # 13:00 is the seventh
    assert day_return(session, "1x", 2.5) == pytest.approx((-7.0 + 1.0 - 0.00025 * (102.0 + 95.0)) / 100.0)


def test_a_position_held_through_the_halt() -> None:
    # Still over the line at 12:56: nothing is done at 13:00, though it opens far lower after the halt. 13:30 closes it.
    closes = _path((0, 100.0), (29, 102.0), (206, 103.0), (221, 96.0))
    session = _day_of_halt(MARCH_18, closes, HALT_18)
    assert session.decisions[:8] == [1] * 7 + [-1]
    assert _trades(session) == [(1, "10:01", "13:31", 102.0, 96.0), (-1, "13:31", "16:00", 96.0, 96.0)]


def test_a_decision_in_the_halt_opens_after_it_and_never_at_a_price_from_before_or_inside() -> None:
    # Quiet to 12:55, 102 at 12:56: bought at 13:00, filled at 13:11's open.
    closes = _path((0, 100.0), (206, 102.0), (221, 104.0))
    assert _trades(_day_of_halt(MARCH_18, closes, HALT_18, fills={221: 103.5})) == [(1, "13:11", "16:00", 103.5, 104.0)]
    # No bar at 12:56 and none until 13:14: the last before is 12:55's, the first after 13:14's.
    closes = _path((0, 100.0), (205, 102.0), (221, 104.0))
    late = _day_of_halt(MARCH_18, closes, [*range(206, 224)], fills={224: 105.0})
    assert _trades(late) == [(1, "13:14", "16:00", 105.0, 104.0)]
    # Bars that print inside the halt are neither read nor filled on, though 12:59 and 13:01 are among them.
    closes = _path((0, 100.0), (206, 102.0), (207, 90.0), (221, 104.0))
    assert _trades(_day_of_halt(MARCH_18, closes, [], fills={221: 103.5})) == [(1, "13:11", "16:00", 103.5, 104.0)]
    for day, (_, last) in study_code.HALTS.items():
        session = _day_of_halt(day, np.full(390, 100.0), np.flatnonzero(study_code.in_halt(day)))
        for at, seen, fill in zip(DECISIONS, session.seen, session.fills, strict=True):
            if study_code.in_halt(day)[at]:
                assert (day, study_code.clock(at), study_code.clock(seen)) == (MARCH_18, "13:00", "12:56") and study_code.clock(fill) > last
            else:
                assert (seen, fill) == (at - 1, at + 1)


def test_the_averages_of_the_days_after_read_the_same_last_price() -> None:
    bars = _random(9, first="2020-02-20", count=35)
    bars = bars[~bars["stamp"].isin([pd.Timestamp(f"2020-03-18 {time}") for time in _times("12:57", "13:10")])]
    listed = {session.day: session for session in prepare(bars, date(2020, 4, 1))[0]}
    after = [session for day, session in listed.items() if day < date(2020, 3, 25)][-14:]
    assert MARCH_18 in [session.day for session in after] and listed[date(2020, 3, 25)].kind == "traded"
    moves = [abs(session.closes[206 if session.day == MARCH_18 else 209] / session.opens[0] - 1) for session in after]
    assert listed[date(2020, 3, 25)].moves[6] == pytest.approx(np.mean(moves))


def test_without_a_first_bar_the_day_opens_at_its_first_price_on_the_halt_dates_only() -> None:
    # 16 March: the first bar is 09:45's, which opens at 98. The lines are 99 (yesterday's close) x 1.01 and 98 x 0.99.
    closes = _path((0, 100.0), (15, 98.0), (29, 99.98), (59, 100.0), (89, 97.0), (389, 96.0))
    session = _day_of_halt(date(2020, 3, 16), closes, range(15), fills={15: 98.0, 61: 100.5, 91: 97.1})
    assert session.kind == "traded" and session.open == 98.0
    # 99.98 at 10:00 is under 99.99, 100 at 10:30 over it, 97 at 11:00 under 97.02.
    assert _trades(session) == [(1, "10:31", "11:01", 100.5, 97.1), (-1, "11:01", "16:00", 97.1, 96.0)]
    assert day_return(session, "1x", 0.0) == pytest.approx((-3.4 + 1.1) / 98.0)  # of the day's open
    # The day after, the same gap is a gap; so is 09:30 alone.
    assert _day_of_halt(date(2020, 3, 17), closes, range(15)).kind == "gaps"
    alone = _day_of_halt(date(2020, 3, 17), closes, [0])
    assert alone.kind == "gaps" and study_code.skipped([alone]) == {"2020-03-17": "1 minutes missing, 09:30 among them"}


def _returns(errors: float) -> list[float]:
    """Two hundred days whose mean is that many standard errors above zero."""

    base = np.array([0.01, -0.01] * 100)
    return list(base + errors * base.std(ddof=1) / np.sqrt(200))


def test_the_test_years_mark_at_its_edges() -> None:
    assert mark(_returns(2.001), "test", True) == {
        "enough_days": True, "enough_errors_above_zero": True, "worst_fall_in_limit": True, "passed": True,
    }
    assert not mark(_returns(1.999), "test", True)["passed"]
    assert not mark(_returns(2.001), "test", False)["passed"]  # too many days skipped: no test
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
        report = study_code.market_report(bars, "spy", "test")
    listed = [session for session in prepare(bars, date(2015, 4, 1))[0] if session.kind == "traded"]
    small, large = report["tries"]["spy_1x"], report["tries"]["spy_by_volatility"]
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
    assert report["held_no_dividends"]["total_pct"] == pytest.approx(100 * (closes[-1] / start - 1), abs=6e-3)


def test_the_test_years_refuse_held_back_bars() -> None:
    bars = _random(1, first="2023-11-20", count=12)
    with pytest.raises(ValueError, match="bars of the held-back ones"):
        study({"spy": bars, "qqq": bars}, "test")
    with pytest.raises(ValueError, match="judged against the test years"):
        study({"spy": bars, "qqq": bars}, "held_back")


# The runner, on made-up files in the page's own layout.

SECRET = "7731.3"  # a price that must never be printed
HEADER = "minute,open,high,low,close,volume,vwap"


def _csv(bars: pd.DataFrame) -> bytes:
    page = bars.assign(minute=bars["stamp"].dt.strftime("%Y-%m-%d %H:%M"), vwap=bars["close"])
    return page[HEADER.split(",")].to_csv(index=False).encode()


@pytest.fixture(scope="module")
def made_up() -> dict[str, bytes]:
    """Both funds, September 2023 to February 2024, each day going on the way it began: every try passes."""

    files = {}
    for seed, symbol in enumerate(("SPY", "QQQ")):
        bars = _random(seed, first="2023-09-01", count=122, pull=0.0001)
        for month, chosen in bars.groupby(bars["stamp"].dt.strftime("%Y-%m")):
            files[f"{symbol}_{month}.csv"] = _csv(chosen)
    return files


@pytest.fixture
def ready(monkeypatch, tmp_path, made_up):
    log, directory = tmp_path / "OPS_LOG.md", tmp_path / "prices"
    log.write_text("nothing yet")
    directory.mkdir()
    for name, raw in made_up.items():
        (directory / name).write_bytes(raw)
    monkeypatch.setattr(runner, "MONTHS", ["2023-09", "2023-10", "2023-11", "2023-12", "2024-01", "2024-02"])
    monkeypatch.setattr(runner, "LOG", log)
    monkeypatch.setattr(runner, "code_state", lambda: {"commit": "abc", "clean": True})
    monkeypatch.setattr(runner, "same_study_code", lambda commit: commit == "abc")
    monkeypatch.setattr(study_code, "HELD_BACK_END", date(2024, 3, 1))
    return directory, log


def _main(monkeypatch, directory, step) -> int:
    monkeypatch.setattr(runner.sys, "argv", ["research_index_intraday.py", step, "--dir", str(directory)])
    return runner.main()


def test_the_files_are_both_funds_every_month() -> None:
    assert (runner.MONTHS[0], runner.MONTHS[-1], 2 * len(runner.MONTHS)) == ("2016-01", "2026-11", 262)
    assert runner.file_name("SPY", "2016-01") == "SPY_2016-01.csv"
    assert [month for month in runner.MONTHS if month < runner.HELD_BACK_MONTH][-1] == "2023-11"


def test_a_file_is_read_as_the_page_writes_it() -> None:
    raw = f"{HEADER}\n2016-01-04 09:30,200.5,200.7,200.1,200.6,1234567,200.44\n2016-01-29 15:59,190,191,189,190.5,10,190.1\n".encode()
    bars = runner.read_minutes(raw, "SPY_2016-01.csv")
    assert list(bars.columns) == ["stamp", "open", "high", "low", "close", "volume"]
    assert bars.iloc[0].tolist() == [pd.Timestamp("2016-01-04 09:30"), 200.5, 200.7, 200.1, 200.6, 1234567.0]
    assert bars["stamp"].iloc[1] == pd.Timestamp("2016-01-29 15:59")


@pytest.mark.parametrize(("text", "why"), [
    ('{"error": "not while the market is open or about to open"}', "the first line is not the page's"),
    ("minute,open,high,low,close,volume\n2016-01-04 09:30,1,1,1,1,1", "the first line is not the page's"),
    (HEADER + "\n", "no minute"),
    (f"{HEADER}\n2016-01-04 09:30,{SECRET}x,1,1,1,1,1", "a line that cannot be read"),
    (f"{HEADER}\n2016-01-04 0930,{SECRET},1,1,1,1,1", "a line that cannot be read"),
    (f"{HEADER}\n2016-02-01 09:30,{SECRET},1,1,1,1,1", "a minute of another month"),
    (f"{HEADER}\n,{SECRET},1,1,1,1,1", "a minute of another month"),
    (f"{HEADER}\n2016-01-04 09:29,{SECRET},1,1,1,1,1", "a minute outside the session"),
    (f"{HEADER}\n2016-01-04 16:00,{SECRET},1,1,1,1,1", "a minute outside the session"),
])
def test_a_file_that_is_not_right_is_refused_without_showing_a_line(text, why) -> None:
    with pytest.raises(ValueError) as error:
        runner.read_minutes(text.encode(), "SPY_2016-01.csv")
    assert str(error.value) == f"SPY_2016-01.csv: {why}" and (error.value.__cause__ is None)


def test_the_manifest_needs_every_file_and_each_only_once(ready, monkeypatch, capsys, made_up) -> None:
    directory, _ = ready
    (directory / "QQQ_2023-10.csv").unlink()
    assert _main(monkeypatch, directory, "coverage") == 6
    assert "1 of 12 files are not there, the first QQQ_2023-10.csv" in capsys.readouterr().out
    (directory / "QQQ_2023-10.csv").write_bytes(made_up["SPY_2023-10.csv"])  # the wrong fund's file
    assert _main(monkeypatch, directory, "coverage") == 5
    assert "QQQ_2023-10.csv is the same file as SPY_2023-10.csv" in capsys.readouterr().out
    (directory / "QQQ_2023-10.csv").write_bytes(b'{"error": "one month at a time"}')
    assert _main(monkeypatch, directory, "coverage") == 5
    assert not (directory / runner.MANIFEST).exists()
    (directory / "QQQ_2023-10.csv").write_bytes(made_up["QQQ_2023-10.csv"])
    assert _main(monkeypatch, directory, "coverage") == 0
    manifest = json.loads((directory / runner.MANIFEST).read_text())
    assert len(manifest) == 12 and manifest["SPY_2023-09.csv"] == {"rows": 7800, "days": 20, "sha256": runner._sha(directory / "SPY_2023-09.csv")}
    first = runner._sha(directory / runner.MANIFEST)
    assert _main(monkeypatch, directory, "coverage") == 0 and runner._sha(directory / runner.MANIFEST) == first  # written once


def test_the_test_step_opens_no_later_file_and_is_refused_until_all_is_in_place(ready, monkeypatch, capsys) -> None:
    directory, log = ready
    assert _main(monkeypatch, directory, "test") == 12  # no manifest
    assert _main(monkeypatch, directory, "coverage") == 0
    assert _main(monkeypatch, directory, "test") == 9  # not in the log
    log.write_text(runner._sha(directory / runner.MANIFEST))
    monkeypatch.setattr(runner, "code_state", lambda: {"commit": "abc", "clean": False})
    assert _main(monkeypatch, directory, "test") == 8
    monkeypatch.setattr(runner, "code_state", lambda: {"commit": "abc", "clean": True})
    for name in ("SPY_2023-12.csv", "QQQ_2024-02.csv"):
        (directory / name).unlink()
    capsys.readouterr()
    assert _main(monkeypatch, directory, "test") == 0
    saved = json.loads((directory / runner.TEST_REPORT).read_text())
    assert saved["markets"]["spy"]["days"]["to"] == "2023-11-30" and all(saved["passed"].values())
    out = capsys.readouterr().out
    assert runner._sha(directory / runner.TEST_REPORT) in out and "every_trade" not in out
    assert _main(monkeypatch, directory, "test") == 4


def test_a_fund_with_too_many_days_skipped_gets_no_figures(ready, monkeypatch, capsys) -> None:
    directory, log = ready
    assert _main(monkeypatch, directory, "coverage") == 0
    log.write_text(runner._sha(directory / runner.MANIFEST))
    capsys.readouterr()
    with monkeypatch.context() as patch:
        patch.setattr(study_code, "MOST_SKIPPED", -0.01)
        patch.setattr(study_code, "trade_day", lambda _: pytest.fail("a trade was worked out"))
        assert _main(patch, directory, "test") == 13
    assert "bps" not in capsys.readouterr().out and not (directory / runner.TEST_REPORT).exists()
    # One fund alone: it has its days and no figure, cannot pass, and the other is judged.
    whole = {market: runner._bars(directory, held_back=False)[market] for market in study_code.MARKETS}
    opens = whole["qqq"]["stamp"].dt.strftime("%H%M") == "0930"
    whole["qqq"] = whole["qqq"][~(opens & (whole["qqq"]["stamp"].dt.day < 5))]
    result = study(whole, "test")
    left = result["markets"]["qqq"]
    assert set(left) == {"no_test", "days", "bars_left_out", "tries"} and left["no_test"] and left["tries"] == {}
    assert result["passed"] == {"spy_1x": True, "spy_by_volatility": True, "qqq_1x": False, "qqq_by_volatility": False}


def test_the_held_back_step(ready, monkeypatch) -> None:
    directory, log = ready
    assert _main(monkeypatch, directory, "coverage") == 0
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
    days = saved["markets"]["qqq"]["days"]
    assert (days["from"], days["to"], days["warm_up"]) == ("2023-12-01", "2024-02-29", 0)
    ours, theirs = (report["markets"]["spy"]["tries"]["spy_1x"] for report in (saved, test))
    assert ours["mark"]["half_the_test_years_per_risk"] == (ours["per_risk_exact"] >= theirs["per_risk_exact"] / 2)
    assert saved["passed_both"] == saved["passed"]
    assert _main(monkeypatch, directory, "held-back") == 7


def test_the_held_back_years_stay_unread_when_nothing_passed(ready, monkeypatch, capsys) -> None:
    directory, log = ready
    assert _main(monkeypatch, directory, "coverage") == 0
    monkeypatch.setattr(study_code, "MIN_ERRORS", 1000.0)
    log.write_text(runner._sha(directory / runner.MANIFEST))
    assert _main(monkeypatch, directory, "test") == 0
    log.write_text(log.read_text() + runner._sha(directory / runner.TEST_REPORT))
    assert _main(monkeypatch, directory, "held-back") == 3
    assert "stay unread" in capsys.readouterr().out and not (directory / runner.HELD_BACK_REPORT).exists()


def test_a_changed_file_is_refused(ready, monkeypatch, made_up) -> None:
    directory, log = ready
    assert _main(monkeypatch, directory, "coverage") == 0
    log.write_text(runner._sha(directory / runner.MANIFEST))
    (directory / "SPY_2023-10.csv").write_bytes(made_up["QQQ_2023-10.csv"])
    with pytest.raises(ValueError, match="SPY_2023-10.csv is not the file in the manifest"):
        _main(monkeypatch, directory, "test")


def test_the_busiest_half_hours_show_a_clock_fault() -> None:
    def around(first: str, late: int = 0) -> pd.DataFrame:
        busy = np.where(np.arange(390) < 30, 5000.0, np.where(np.arange(390) >= 360, 9000.0, 1000.0))
        return pd.concat([_frame(day, np.full(390, 100.0), volumes=np.roll(busy, late)) for day in _days(first, 5)])

    right = pd.concat([around("2016-01-11"), around("2016-07-11")])
    assert runner.busiest(right) == {"2016 summer": ["15:30", "09:30"], "2016 winter": ["15:30", "09:30"]}
    wrong = pd.concat([around("2016-01-11"), around("2016-07-11", late=60)])  # summer an hour late
    assert runner.busiest(wrong)["2016 summer"] == ["10:00", "10:30"] and runner.busiest(wrong)["2016 winter"] == ["15:30", "09:30"]


def test_the_coverage_step_shows_counts_dates_and_times_only(ready, monkeypatch, capsys) -> None:
    directory, _ = ready
    name = "SPY_2023-10.csv"
    lines = (directory / name).read_text().split("\n")
    gone = [f"2023-10-17 {study_code.clock(at)}" for at in range(100, 115)]
    (directory / name).write_text("\n".join(line for line in lines if line[:16] not in gone))
    assert _main(monkeypatch, directory, "coverage") == 0
    out = capsys.readouterr().out
    lines = out.strip().split("\n")
    assert len(lines) == 17 and lines[-1] == f"manifest sha256 {runner._sha(directory / runner.MANIFEST)}"
    assert '"rows": 24375' in lines[1] and '"traded": 46' in lines[1] and '"early_close": 1' in lines[1] and '"skipped_pct": 1.61' in lines[1]
    assert lines[2] == 'spy test skipped: {"2023-10-17": "15 minutes missing"}' and lines[10] == "qqq test skipped: {}"
    assert lines[3] == "spy test far from the minutes beside them, 0 minutes: {}"
    assert not any(word in out for word in ("bps", "return", "price", "fall"))
