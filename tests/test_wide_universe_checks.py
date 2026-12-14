"""Tests the second mutation check of the wide-universe study asks for (roadmap stage 3,
candidate 5; app/research/wide_universe.py and scripts/research_wide_universe.py).

The check of the reworked code (2026-12-12) broke it in 272 ways, one point at a time, and
tests/test_wide_universe.py with tests/test_wide_universe_rules.py let 60 through. These tests
catch 52 of them; the other 8 cannot change any output (OPS_LOG 2026-12-14). Made-up prices
only; nothing is fetched (the one request is a stand-in)."""

from __future__ import annotations

import json
from concurrent.futures import Future
from contextlib import contextmanager
from datetime import UTC, date, datetime

import pandas as pd
import pytest

from app.research import wide_universe as wide
from app.research.wide_universe import (
    HELD_BACK,
    KEYS,
    TEST,
    Unreadable,
    bars_from_chart,
    period_frame,
)
from tests.test_wide_universe import (
    TODAY,
    Scripted,
    _frame,
    _gather,
    _payload,
    _result,
    _run,
    _runner,
    _sessions,
    _spread,
    _trades,
    _walk_payload,
)


def _bars(closes, opens=None, highs=None, lows=None) -> tuple[list[date], dict]:
    """A chart answer for made-up closes; by default each bar opens at its close and its high
    and low are its open and close."""

    days = _sessions("2010-01-04", len(closes))
    opens = list(closes) if opens is None else opens
    highs = [max(o, c) for o, c in zip(opens, closes, strict=True)] if highs is None else highs
    lows = [min(o, c) for o, c in zip(opens, closes, strict=True)] if lows is None else lows
    return days, _payload(days, opens, highs, lows, closes)


# --- a price that is not a number, and the volume -------------------------------------------


def test_a_true_a_list_or_a_dict_in_place_of_a_price_is_a_missing_price() -> None:
    days = _sessions("2010-01-04", 400)
    opens: list = [10.0] * 400
    highs: list = [10.0] * 400
    lows: list = [10.0] * 400
    opens[3] = True  # not the number 1
    highs[4] = [10.0]
    lows[5] = {"raw": 10.0}
    frame, counts = bars_from_chart(_payload(days, opens, highs, lows, [10.0] * 400), today=TODAY)
    assert counts["missing"] == 3 and counts["widened"] == 0 and len(frame) == 397
    assert not {days[3], days[4], days[5]} & set(frame["date"])


def test_a_price_written_as_a_number_in_a_string_is_read_as_that_number() -> None:
    """Pins the present reading: only what cannot be read as a finite number is missing."""

    days = _sessions("2010-01-04", 5)
    opens: list = [10.0] * 5
    opens[2] = "10.5"
    frame, counts = bars_from_chart(_payload(days, opens, [11.0] * 5, [9.0] * 5, [10.0] * 5), today=TODAY)
    assert counts["missing"] == 0 and list(frame["open"]) == [10.0, 10.0, 10.5, 10.0, 10.0]


def test_a_volume_of_zero_is_a_volume_and_an_infinite_or_true_one_is_missing() -> None:
    days = _sessions("2010-01-04", 5)
    flat = [10.0] * 5
    frame, counts = bars_from_chart(
        _payload(days, flat, flat, flat, flat, volumes=[0, float("inf"), 5, float("-inf"), True]), today=TODAY
    )
    assert counts["volume_missing"] == 3 and list(frame["volume"]) == [0.0, 0.0, 5.0, 0.0, 0.0]


def test_an_infinite_adjusted_close_is_a_missing_price() -> None:
    days = _sessions("2010-01-04", 300)
    adjusted: list = [10.0] * 300
    adjusted[7] = float("inf")
    adjusted[9] = float("-inf")
    frame, counts = bars_from_chart(
        _payload(days, [10.0] * 300, [10.0] * 300, [10.0] * 300, [10.0] * 300, adjusted=adjusted), today=TODAY
    )
    assert counts["missing"] == 2 and len(frame) == 298 and not {days[7], days[9]} & set(frame["date"])


def test_the_share_of_bars_missing_a_price_is_taken_over_the_periods_own_bars() -> None:
    before = [stamp.date() for stamp in pd.bdate_range(end="2023-11-30", periods=150)]
    days = before + _sessions("2023-12-01", 100)
    flat = [10.0] * 250
    early: list = list(flat)
    early[3] = early[4] = None  # 2 of the 150 bars before the held-back date (1.3%), 2 of all 250 (0.8%)
    payload = _payload(days, flat, flat, flat, early)
    frame, counts = bars_from_chart(payload, today=TODAY)
    assert counts["missing"] == 2 and len(frame) == 248
    with pytest.raises(Unreadable, match="2 of 150 bars miss a price"):
        bars_from_chart(payload, today=TODAY, until=wide.HELD_BACK_FROM)
    late: list = list(flat)
    late[200] = late[201] = late[202] = None  # 3 of 250 (1.2%), none of them in the test period
    payload = _payload(days, flat, flat, flat, late)
    with pytest.raises(Unreadable, match="3 of 250 bars miss a price"):
        bars_from_chart(payload, today=TODAY)
    frame, counts = bars_from_chart(payload, today=TODAY, until=wide.HELD_BACK_FROM)
    assert counts == {"bars": 150, "missing": 0, "widened": 0, "bad_prints": 0, "volume_missing": 0} and list(frame["date"]) == before
    # the held-back run reads the whole history and judges the rule on its own bars only
    with pytest.raises(Unreadable, match="3 of 100 bars miss a price"):
        bars_from_chart(payload, today=TODAY, judged_from=wide.HELD_BACK_FROM)
    payload = _payload(days, flat, flat, flat, early)  # 2 missing, both before the held-back date
    frame, counts = bars_from_chart(payload, today=TODAY, judged_from=wide.HELD_BACK_FROM)
    assert counts["missing"] == 2 and len(frame) == 248  # dropped and counted, not judged against the period


# --- a stamp that is not a time -------------------------------------------------------------


@pytest.mark.parametrize("stamp", [None, [1262615400], 10**30, 10**17, float("inf"), float("nan")])
def test_any_stamp_that_is_not_a_time_leaves_the_stock_out(stamp) -> None:
    """None and a list (TypeError), a number past the platform's clock (OverflowError, and
    OSError on Linux), infinity and NaN: each is a stamp that is not a time."""

    payload = _payload(_sessions("2010-01-04", 5), [10.0] * 5, [10.0] * 5, [10.0] * 5, [10.0] * 5)
    payload["chart"]["result"][0]["timestamp"][3] = stamp
    with pytest.raises(Unreadable, match="a stamp that is not a time"):
        bars_from_chart(payload, today=TODAY)


def test_a_stamp_written_as_a_whole_number_in_a_string_is_read() -> None:
    """Pins the present reading: the stamp is made a whole number first."""

    days = _sessions("2010-01-04", 5)
    payload = _payload(days, [10.0] * 5, [10.0] * 5, [10.0] * 5, [10.0] * 5)
    stamps = payload["chart"]["result"][0]["timestamp"]
    stamps[3] = str(stamps[3])
    assert list(bars_from_chart(payload, today=TODAY)[0]["date"]) == days


# --- a price ten times or a tenth of the one beside it --------------------------------------


def test_a_close_a_tenth_of_the_close_before_leaves_the_stock_out_and_the_day_is_named() -> None:
    """A fall that stays down: only the close against the close before can see it."""

    days, payload = _bars([10.0, 10.0, 0.9, 0.9, 0.9, 0.9])
    with pytest.raises(Unreadable, match=f"ten times or a tenth of the one beside it on {days[2].isoformat()}$"):
        bars_from_chart(payload, today=TODAY)


def test_the_screen_names_the_first_bar_it_finds_wrong() -> None:
    days, payload = _bars([10.0, 10.0, 10.0, 101.0, 101.0, 0.5])  # the fourth bar and the last
    with pytest.raises(Unreadable, match=f"on {days[3].isoformat()}$"):
        bars_from_chart(payload, today=TODAY)


def test_the_first_bar_is_screened_against_its_own_open_and_close() -> None:
    flat = [10.0] * 4
    for opens in ([101.0, 10.0, 10.0, 10.0], [0.99, 10.0, 10.0, 10.0]):
        days, payload = _bars(flat, opens=opens, highs=[max(o, 10.0) for o in opens], lows=[min(o, 10.0) for o in opens])
        with pytest.raises(Unreadable, match=f"ten times or a tenth of the one beside it on {days[0].isoformat()}$"):
            bars_from_chart(payload, today=TODAY)
    # its high and low alone are bad prints: set to its open or close and counted
    for highs, lows in (([101.0, 10.0, 10.0, 10.0], flat), (flat, [0.9, 10.0, 10.0, 10.0])):
        _, payload = _bars(flat, highs=highs, lows=lows)
        frame, counts = bars_from_chart(payload, today=TODAY)
        assert counts["bad_prints"] == 1 and list(frame["high"]) == flat and list(frame["low"]) == flat


def test_exactly_ten_times_and_exactly_a_tenth_are_kept() -> None:
    for closes in ([10.0, 100.0, 100.0], [10.0, 1.0, 1.0]):
        _, payload = _bars(closes)
        assert list(bars_from_chart(payload, today=TODAY)[0]["close"]) == closes
    _, payload = _bars([10.0] * 3, highs=[10.0, 100.0, 10.0], lows=[10.0, 1.0, 10.0])
    frame, _ = bars_from_chart(payload, today=TODAY)
    assert list(frame["high"]) == [10.0, 100.0, 10.0] and list(frame["low"]) == [10.0, 1.0, 10.0]


def test_a_fall_of_85_percent_and_a_bar_nine_times_as_tall_are_kept() -> None:
    _, payload = _bars([10.0, 1.5, 1.5, 1.5])
    assert len(bars_from_chart(payload, today=TODAY)[0]) == 4
    _, payload = _bars([10.0] * 3, highs=[10.0, 90.0, 10.0], lows=[10.0, 1.2, 10.0])
    frame, _ = bars_from_chart(payload, today=TODAY)
    assert list(frame["high"]) == [10.0, 90.0, 10.0] and list(frame["low"]) == [10.0, 1.2, 10.0]


def test_two_falls_of_80_percent_running_are_kept() -> None:
    """Each close is held against the close before it, not the one two bars back."""

    _, payload = _bars([10.0, 2.0, 0.4, 0.4])
    assert len(bars_from_chart(payload, today=TODAY)[0]) == 4


def test_the_high_is_held_against_the_higher_of_open_and_close_and_the_low_against_the_lower() -> None:
    # opens at 17 and closes at 30: a high of 175 is under six times the close (over ten times the open)
    _, payload = _bars([30.0] * 3, opens=[30.0, 17.0, 30.0], highs=[30.0, 175.0, 30.0], lows=[30.0, 17.0, 30.0])
    frame, counts = bars_from_chart(payload, today=TODAY)
    assert list(frame["high"]) == [30.0, 175.0, 30.0] and counts["bad_prints"] == 0
    # opens at 17 and closes at 10: a low of 1.6 is 0.16 of the close (under a tenth of the open)
    _, payload = _bars([10.0] * 3, opens=[10.0, 17.0, 10.0], highs=[10.0, 17.0, 10.0], lows=[10.0, 1.6, 10.0])
    frame, counts = bars_from_chart(payload, today=TODAY)
    assert list(frame["low"]) == [10.0, 1.6, 10.0] and counts["bad_prints"] == 0


def test_it_is_the_close_not_the_open_that_is_held_against_the_close_before() -> None:
    # opens at twice the close before and closes at 10.1 times it
    _, payload = _bars([10.0, 101.0, 101.0], opens=[10.0, 20.0, 101.0])
    with pytest.raises(Unreadable, match="ten times or a tenth"):
        bars_from_chart(payload, today=TODAY)


# --- what a strategy is shown ---------------------------------------------------------------


def test_each_bars_indicators_are_worked_out_once_inside_the_repositorys_cache(monkeypatch) -> None:
    """The shared pass opens the repository's indicator cache once a traded bar, on the frame
    that bar's strategies are shown, and asks every strategy inside it (two hours' run, not ten)."""

    days = _sessions("2010-01-04", 600)
    data, first = period_frame(_frame(days, [100.0] * 600), TEST)
    opened: list[tuple[int, pd.Timestamp]] = []
    state = {"open": False}
    asked: list[bool] = []

    @contextmanager
    def recording(source: pd.DataFrame):
        opened.append((len(source), source["timestamp"].iloc[-1]))
        state["open"] = True
        try:
            yield
        finally:
            state["open"] = False

    class Asking:
        name = "asking"
        required_bars = 1

        def generate_signal(self, shown: pd.DataFrame, symbol: str) -> None:
            asked.append(state["open"] and opened[-1] == (len(shown), shown["timestamp"].iloc[-1]))

    monkeypatch.setattr(wide, "precomputed_indicators", recording)
    signals, errors = wide.signals_for(data, first, {"a": Asking(), "b": Asking()}, symbol="MADE")
    assert errors == {} and signals == {"a": {}, "b": {}}
    assert len(opened) == len(data) - first == 350 and len(asked) == 700 and all(asked)
    assert [length for length, _ in opened[:2]] == [251, 252] and opened[-1] == (400, data["timestamp"].iloc[-1])


def test_a_strategy_that_writes_into_the_frame_it_is_shown_spoils_nobody_elses() -> None:
    """Writing values in place (not a new column): each strategy has its own values, as the
    engine's slice gives it, and the period's bars are untouched."""

    days = _sessions("2010-01-04", 600)
    data, first = period_frame(_frame(days, [100.0 + 0.01 * index for index in range(600)]), TEST)
    seen: dict[str, list[float]] = {"a": [], "b": []}

    class Writing:
        required_bars = 1

        def __init__(self, name: str) -> None:
            self.name = name

        def generate_signal(self, shown: pd.DataFrame, symbol: str) -> None:
            seen[self.name].append(float(shown["close"].iloc[-1]))
            shown.loc[:, "close"] = 0.0
            shown.iloc[:, shown.columns.get_loc("open")] = 0.0

    signals, errors = wide.signals_for(data, first, {"a": Writing("a"), "b": Writing("b")}, symbol="MADE")
    assert errors == {} and seen["a"] == seen["b"] == list(data["close"].iloc[first:]) and min(seen["a"]) > 100
    assert (data["close"] >= 100).all() and (data["open"] >= 100).all()


# --- a stop or a target at the open ---------------------------------------------------------


def test_a_stop_or_a_target_five_cents_from_the_open_was_not_reached_at_the_open() -> None:
    days = _sessions("2010-01-04", 600)
    closes = [100.0] * 600
    plan = {300: ("buy", 95.0, 110.0, None)}
    # opens five cents over the stop and falls through it inside the bar
    opens = [100.0] * 600
    opens[303] = 95.05
    lows = [100.0] * 600
    lows[303] = 90.0
    stopped = _run(_frame(days, closes, opens=opens, lows=lows), plan)
    assert [(t["reason"], t["sessions"]) for t in stopped] == [("stop_loss", 2.5)]
    # opens five cents under the target and rises through it inside the bar
    opens = [100.0] * 600
    opens[302] = 109.95
    highs = [100.0] * 600
    highs[302] = 120.0
    reached = _run(_frame(days, closes, opens=opens, highs=highs), plan)
    assert [(t["reason"], t["sessions"]) for t in reached] == [("take_profit", 1.5)]


def test_an_exit_at_the_open_is_seen_through_the_rounding_of_the_spread() -> None:
    """Taking the half-spread off a price and putting it back does not always give the price
    again: 81.365 comes back one step lower, 121.6 one step higher. Both are still at the open."""

    half = wide.engine_config().cost_model.half_spread_fraction()
    assert 81.365 * (1.0 - half) / (1.0 - half) < 81.365 and 121.6 * (1.0 - half) / (1.0 - half) > 121.6
    days = _sessions("2010-01-04", 600)
    closes = [100.0] * 600
    opens = [100.0] * 600
    opens[303] = 81.365  # the stop (95) is jumped at the open
    gap = _run(_frame(days, closes, opens=opens), {300: ("buy", 95.0, 110.0, None)})
    assert [(t["reason"], t["sessions"]) for t in gap] == [("stop_loss", 2.0)]
    opens = [100.0] * 600
    opens[302] = 121.6  # the open is exactly the target
    over = _run(_frame(days, closes, opens=opens), {300: ("buy", 95.0, 121.6, None)})
    assert [(t["reason"], t["sessions"]) for t in over] == [("take_profit", 1.0)]


# --- the test period ends at its own last bar -----------------------------------------------


def test_a_position_open_at_the_last_test_bar_is_closed_at_that_close_whatever_comes_after() -> None:
    """The engine is given the period's bars and nothing else: with later bars in the history a
    position still open at the last test bar ends at that close, not in the held-back bars."""

    days = _sessions("2021-06-01", 800)
    frame = _frame(days, [100.0] * 800)
    data, _ = period_frame(frame, TEST)
    last = len(data) - 1
    assert len(data) < 800 and days[last] < wide.HELD_BACK_FROM <= days[last + 1]
    plan = {last - 5: ("buy", 95.0, 110.0, None)}  # in at bar last - 4, never stopped, never at its target
    (trade,) = _run(frame, plan)
    assert (trade["entry"], trade["reason"], trade["sessions"]) == (days[last - 4].isoformat(), "end_of_data", 5.0)
    poisoned = frame.copy()
    poisoned.loc[poisoned["date"] >= wide.HELD_BACK_FROM, ["open", "high", "low", "close"]] = 1e9
    assert _run(poisoned, plan) == [trade] == _run(frame.loc[frame["date"] < wide.HELD_BACK_FROM], plan)
    out = wide.run_keys(frame, TEST, symbol="MADE", strategies={"scripted": Scripted(plan, days)})
    assert out["errors"] == {} and len(out["trades"]["scripted"]) == 1


# --- one key never stops the others ---------------------------------------------------------


def test_a_key_the_engine_fails_on_is_listed_and_the_other_keys_still_run(monkeypatch) -> None:
    days = _sessions("2010-01-04", 600)
    frame = _frame(days, [100.0] * 600)
    plan = {300: ("buy", 95.0, 110.0, {"max_hold_bars": 3})}
    real = wide.BacktestEngine

    class Failing(real):
        def run(self, **kwargs):
            if kwargs["strategy"].name == "bad":
                raise KeyError("engine broke")
            return super().run(**kwargs)

    monkeypatch.setattr(wide, "BacktestEngine", Failing)
    out = wide.run_keys(
        frame, TEST, symbol="MADE",
        strategies={"first": Scripted(plan, days), "bad": Scripted(plan, days), "last": Scripted(plan, days)},
    )
    assert out["errors"] == {"bad": "KeyError: 'engine broke'"} and out["warnings"] == {}
    assert list(out["trades"]) == ["first", "last"]
    assert [[trade["sessions"] for trade in rows] for rows in out["trades"].values()] == [[3.0], [3.0]]
    with pytest.raises(RuntimeError, match="engine broke"):
        wide.run_stock(frame, "bad", TEST, symbol="MADE", strategy_factory=lambda: Scripted(plan, days))


def test_a_key_with_two_engine_warnings_is_counted_twice() -> None:
    days = _sessions("2010-01-04", 600)
    closes = [100.0] * 302 + [190.0] * 100 + [361.0] * 198  # nearly doubles inside each of two holds
    plan = {300: ("buy", 95.0, 400.0, {"max_hold_bars": 4}), 400: ("buy", 180.0, 800.0, {"max_hold_bars": 4})}
    out = wide.run_keys(_frame(days, closes), TEST, symbol="MADE", strategies={"scripted": Scripted(plan, days)})
    assert [trade["reason"] for trade in out["trades"]["scripted"]] == ["time_stop", "time_stop"]
    assert out["warnings"] == {"scripted": 2}


# --- the runner: the stamps -----------------------------------------------------------------


def test_the_code_stamp_follows_either_code_file(tmp_path, monkeypatch) -> None:
    runner = _runner()
    (tmp_path / "app").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "app" / "one.py").write_text("x = 1\n")
    (tmp_path / "scripts" / "research_wide_universe.py").write_text("y = 2\n")
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    before = runner.code_stamp()
    (tmp_path / "app" / "one.py").write_text("x = 2\n")  # any file of app/: the engine, a strategy, the study
    first_changed = runner.code_stamp()
    (tmp_path / "app" / "one.py").write_text("x = 1\n")
    assert runner.code_stamp() == before
    (tmp_path / "scripts" / "research_wide_universe.py").write_text("y = 3\n")
    assert len({before, first_changed, runner.code_stamp()}) == 3
    # a file's name is part of the stamp: the same contents under another name is other code
    (tmp_path / "scripts" / "research_wide_universe.py").write_text("y = 2\n")
    (tmp_path / "app" / "one.py").rename(tmp_path / "app" / "uno.py")
    assert runner.code_stamp() != before


def test_the_parameters_stamp_follows_every_keys_class_and_every_keys_settings(monkeypatch) -> None:
    runner = _runner()

    class Plain:
        def __init__(self, window: int = 5) -> None:
            self.window = window

    class Other(Plain):
        pass

    def stamp(build) -> str:
        monkeypatch.setattr(runner.study_module, "strategy_for", lambda key, settings: build(key))
        return runner.parameters_stamp(None)

    plain = stamp(lambda key: Plain())
    assert plain == stamp(lambda key: Plain()) and len(plain) == 64
    for changed in KEYS:
        assert stamp(lambda key, changed=changed: Other() if key == changed else Plain()) != plain, changed
        assert stamp(lambda key, changed=changed: Plain(6) if key == changed else Plain()) != plain, changed


# --- the runner: which results stand --------------------------------------------------------


def test_a_result_from_another_gathering_date_or_a_file_that_is_no_result_is_run_again(tmp_path, monkeypatch) -> None:
    runner = _runner()
    manifest = _gather(
        tmp_path, {symbol: _payload([date(2010, 1, 4)], [1], [1], [1], [1], volumes=[index]) for index, symbol in enumerate("ABCDE")}
    )
    monkeypatch.setattr(runner, "GROUPS", {"outside": lambda: list("ABCDE"), "own": lambda: []})
    (tmp_path / "test").mkdir()
    standing = {"stamp": runner._stamp(manifest, "A")}
    (tmp_path / "test/A.json").write_text(json.dumps(standing))
    (tmp_path / "test/B.json").write_text(json.dumps({"stamp": {**runner._stamp(manifest, "B"), "gathered_on": "2026-12-11"}}))
    (tmp_path / "test/C.json").write_text("[1, 2]")
    (tmp_path / "test/D.json").write_text('"a word"')
    (tmp_path / "test/E.json").write_text("null")
    assert runner._current(tmp_path, TEST, "A", manifest) == standing
    assert [runner._current(tmp_path, TEST, symbol, manifest) for symbol in "BCDE"] == [None] * 4
    assert runner._todo(tmp_path, TEST, "outside", manifest) == list("BCDE")


def test_whatever_goes_wrong_in_one_stock_is_written_down_and_not_raised(tmp_path, monkeypatch) -> None:
    runner = _runner()
    _gather(tmp_path, {"AA": _walk_payload(600, "2019-01-02")[1]})
    monkeypatch.setattr(runner.study_module, "KEYS", ("ma_crossover",))
    for error in (KeyError("gone"), RuntimeError("stopped"), OSError("disk")):

        def failing(*args, error=error, **kwargs):
            raise error

        monkeypatch.setattr(runner.study_module, "run_keys", failing)
        assert runner._one_stock(str(tmp_path), "AA", TEST) == "AA"
        failed = json.loads((tmp_path / "test/AA.json").read_text())
        assert failed["failed"].startswith(type(error).__name__) and "left_out" not in failed and failed["trades"] == {}


class _Inline:
    """A pool that runs each job where it is submitted."""

    def __init__(self, max_workers: int) -> None:
        self.max_workers = max_workers

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def submit(self, function, *args):
        future: Future = Future()
        future.set_result(function(*args))
        return future


def test_run_queues_and_runs_the_period_it_is_given(tmp_path, monkeypatch, capsys) -> None:
    runner = _runner()
    manifest = _gather(
        tmp_path, {symbol: _payload([date(2010, 1, 4)], [1], [1], [1], [1], volumes=[index]) for index, symbol in enumerate("ABC")}
    )
    monkeypatch.setattr(runner, "GROUPS", {"outside": lambda: ["A", "B", "C"], "own": lambda: []})
    for folder, symbol in (("test", "A"), ("held_back", "B")):  # A is run for the test period only, B held back only
        (tmp_path / folder).mkdir()
        (tmp_path / folder / f"{symbol}.json").write_text(json.dumps({"stamp": runner._stamp(manifest, symbol)}))
    calls: list = []
    monkeypatch.setattr(runner, "ProcessPoolExecutor", _Inline)
    monkeypatch.setattr(runner, "_one_stock", lambda *args: calls.append(args) or args[1])
    assert runner.run(tmp_path, HELD_BACK, "outside", 2, 60.0) == 0
    code = runner.code_stamp()
    assert calls == [(str(tmp_path), "A", "held_back", code), (str(tmp_path), "C", "held_back", code)]
    assert "held_back outside: ran 2 stocks" in capsys.readouterr().out
    calls.clear()
    assert runner.run(tmp_path, TEST, "outside", 2, 60.0) == 0
    assert calls == [(str(tmp_path), "B", "test", code), (str(tmp_path), "C", "test", code)]


# --- the runner: the report -----------------------------------------------------------------


def test_each_group_is_queued_and_pooled_from_its_own_stocks(tmp_path, monkeypatch, capsys) -> None:
    runner = _runner()
    blank = _payload([date(2010, 1, 4)], [1], [1], [1], [1])
    manifest = _gather(tmp_path, {symbol: {**blank, "n": index} for index, symbol in enumerate(["AA", "OO", "PP"])})
    monkeypatch.setattr(runner, "GROUPS", {"outside": lambda: ["AA"], "own": lambda: ["OO", "PP"]})
    assert runner._todo(tmp_path, TEST, "own", manifest) == ["OO", "PP"]
    assert runner._todo(tmp_path, TEST, "outside", manifest) == ["AA"]
    good, quarters = _spread(0.2)
    key = KEYS[0]
    (tmp_path / "test").mkdir()
    for symbol, count in (("AA", 400), ("OO", 30), ("PP", 20)):
        rows = _trades(good[:count], quarters[:count], symbol=symbol)
        (tmp_path / f"test/{symbol}.json").write_text(json.dumps(_result(runner, manifest, symbol, "test", {key: rows})))
    runner.report(tmp_path, "own", False)
    own = json.loads((tmp_path / "report_own.json").read_text())
    assert own["group"] == "own" and own["notes"]["test"]["stocks_run"] == 2 and own["notes"]["not_fetched"] == []
    assert (own["study"]["keys"][key]["test"]["trades"], own["study"]["keys"][key]["test"]["stocks"]) == (50, 2)
    runner.report(tmp_path, "outside", False)
    outside = json.loads((tmp_path / "report_outside.json").read_text())
    assert outside["notes"]["test"]["stocks_run"] == 1 and outside["study"]["keys"][key]["test"]["trades"] == 400


def test_a_key_that_raised_on_two_stocks_is_listed_for_both(tmp_path, monkeypatch, capsys) -> None:
    runner = _runner()
    blank = _payload([date(2010, 1, 4)], [1], [1], [1], [1])
    manifest = _gather(tmp_path, {symbol: {**blank, "n": index} for index, symbol in enumerate(["AA", "BB", "CC"])})
    monkeypatch.setattr(runner, "GROUPS", {"outside": lambda: ["AA", "BB", "CC"], "own": lambda: []})
    key, other = KEYS[0], KEYS[1]
    (tmp_path / "test").mkdir()
    for symbol, errors in (("AA", {other: "ValueError: bad"}), ("BB", {other: "KeyError: 'x'", key: "RuntimeError: y"}), ("CC", {})):
        (tmp_path / f"test/{symbol}.json").write_text(json.dumps(_result(runner, manifest, symbol, "test", {}, errors=errors)))
    runner.report(tmp_path, "outside", False)
    note = json.loads((tmp_path / "report_outside.json").read_text())["notes"]["test"]
    assert note["key_errors"] == {other: {"AA": "ValueError: bad", "BB": "KeyError: 'x'"}, key: {"BB": "RuntimeError: y"}}
    assert note["stocks_run"] == 3


def test_a_group_whose_every_stock_is_left_out_is_a_finished_report_with_no_trades(tmp_path, monkeypatch, capsys) -> None:
    runner = _runner()
    blank = _payload([date(2010, 1, 4)], [1], [1], [1], [1])
    manifest = _gather(tmp_path, {"AA": blank, "BB": {**blank, "n": 1}})
    monkeypatch.setattr(runner, "GROUPS", {"outside": lambda: ["AA", "BB"], "own": lambda: []})
    (tmp_path / "test").mkdir()
    base = {"period": "test", "trades": {}}
    (tmp_path / "test/AA.json").write_text(json.dumps({**base, "symbol": "AA", "stamp": runner._stamp(manifest, "AA"), "left_out": "no bars"}))
    (tmp_path / "test/BB.json").write_text(json.dumps({**base, "symbol": "BB", "stamp": runner._stamp(manifest, "BB"), "no_run": True}))
    runner.report(tmp_path, "outside", False)
    saved = json.loads((tmp_path / "report_outside.json").read_text())
    assert saved["complete"] is True and saved["study"]["judged"] is True and saved["study"]["met_test_mark"] == []
    assert (saved["notes"]["test"]["stocks_run"], saved["notes"]["test"]["parameters"]) == (0, [])
    import hashlib

    log = tmp_path / "OPS_LOG.md"
    log.write_text(hashlib.sha256((tmp_path / "report_outside.json").read_bytes()).hexdigest())
    monkeypatch.setattr(runner, "LOG", log)
    assert runner.held_back_allowed(tmp_path, "outside", True) is None


# --- the runner: the guard and the gathering ------------------------------------------------


def test_the_guard_stops_only_a_held_back_run_and_a_held_back_report(tmp_path, monkeypatch) -> None:
    """``--period`` is the run's and ``--held-back`` is the report's: neither, on another step,
    reads the held-back period, so neither is stopped (no report saved, no flag given)."""

    runner = _runner()
    called: list = []
    for name in ("fetch", "run", "report"):
        monkeypatch.setattr(runner, name, lambda *args, name=name: called.append((name, args)) or 0)

    def attempt(*extra: str) -> int:
        monkeypatch.setattr("sys.argv", ["x", *extra, "--dir", str(tmp_path)])
        return runner.main()

    assert attempt("report", "--period", "held_back") == 0
    assert attempt("run", "--held-back") == 0
    assert attempt("fetch", "--period", "held_back", "--held-back") == 0
    assert called == [
        ("report", (tmp_path, "outside", False)), ("run", (tmp_path, "test", "outside", 4, 3600.0, False)), ("fetch", (tmp_path,)),
    ]
    assert attempt("run", "--period", "held_back") == 2 and attempt("report", "--held-back") == 2 and len(called) == 3


class _Answer:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self) -> bytes:
        return self.body


class _Died(BaseException):
    """The work session stopped in the middle of a request (an interrupt, not an error)."""


def test_a_gathering_that_dies_mid_request_has_counted_the_try_and_kept_what_it_had(tmp_path, monkeypatch) -> None:
    runner = _runner()
    monkeypatch.setattr(runner, "GROUPS", {"outside": lambda: ["AA", "BB", "CC"], "own": lambda: []})
    monkeypatch.setattr(runner.time, "sleep", lambda seconds: None)
    (tmp_path / "manifest.json").write_text(json.dumps({"gathered_on": "2026-11-02", "files": {}}))
    good = json.dumps(_payload([date(2010, 1, 4)], [1], [1], [1], [1])).encode()
    urls: list[str] = []

    def urlopen(request, timeout):
        urls.append(request.full_url)
        if "/BB?" in request.full_url:
            raise _Died()
        return _Answer(good)

    monkeypatch.setattr(runner.urllib.request, "urlopen", urlopen)
    with pytest.raises(_Died):  # not swallowed as a failed try
        runner.fetch(tmp_path)
    assert len(urls) == 2
    # BB's try was written before its request, and AA's file was listed as soon as it was kept
    assert json.loads((tmp_path / "tries.json").read_text()) == {"AA": 1, "BB": 1}
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert list(manifest["files"]) == ["AA"] and manifest["gathered_on"] == "2026-11-02"
    # the request ends at the manifest's gathering date, whatever the day it is made
    end = int(datetime(2026, 11, 2, tzinfo=UTC).timestamp())
    assert urls[0].endswith(f"/AA?period1=1104710400&period2={end}&interval=1d&events=div%2Csplits")
