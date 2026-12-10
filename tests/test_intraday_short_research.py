"""Intraday short research (roadmap stage 3, 2026-12-10; research and display only).

Covers ``app/backtesting/intraday_short_research.py`` and its hook in the minute-bar pass: with
the flag off the pass is what it was; with it on every long row, run log and the summary are
still the same and one relabelled short row is added per researched key; no evidence gate,
verdict, decay baseline or backtest lookup can read such a row; and the strategy review shows
them in a section of their own.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.backtesting import batch as batch_module
from app.backtesting.batch import BatchBacktestService
from app.backtesting.intraday_short_research import (
    RESEARCH_NAME_SUFFIX,
    RESEARCH_OOS_PATTERN,
    RESEARCH_OOS_SUFFIX,
    RESEARCH_TIMEFRAMES,
    lane_key,
    research_strategies,
)
from app.backtesting.venue_costs import COST_PROFILES_FIELD, VENUE_PROFILE_NAMES
from app.performance import strategy_review as review
from app.performance.strategy_evidence import (
    SHORT_VERDICTS_KEY,
    VERDICTS_KEY,
    compute_verdicts,
    evidence_blocker,
    refresh_short_verdicts,
    refresh_verdicts,
)
from app.runtime_settings import AppSettings
from app.storage.db import Database
from app.storage.repositories import BacktestRepository, RuntimeStateRepository
from app.strategies.vwap_reclaim import VWAPReclaimStrategy
from app.utils.time import utc_now
from tests.conftest import make_settings
from tests.test_backtest_long_parity import SYMBOL, _Bars, _intraday_frame, _Logs, _Rows

FLAG = "backtest_intraday_short_research_enabled"
STRATEGIES = ["vwap_reclaim", "intraday_vwap_trend", "ema_trend_stack"]
RESEARCHED_15M = {"vwap_reclaim", "intraday_vwap_trend"}
MONDAY = datetime(2026, 12, 14, 17, 0, tzinfo=UTC)  # 12:00 New York, a session day


def _run(tmp_path, *, on: bool, seed: int = 5, **kwargs):
    settings = make_settings(tmp_path, **{FLAG: on})
    rows, logs = _Rows(), _Logs()
    service = BatchBacktestService(
        settings=settings,
        market_data_engine=_Bars(_intraday_frame(seed), seed),
        backtest_repository=rows,
        run_log_repository=logs,
    )
    summary = service.run(symbols=[SYMBOL], timeframes=["15m"], strategy_names=STRATEGIES, **kwargs)
    return service, summary, rows.rows, logs.events


def _persisted(row: dict) -> str:
    """What ``BacktestRepository.create`` would write, minus the row id and the stamps."""

    return json.dumps([row["symbol"], row["strategy_name"], row["file_path"], row["metrics"], row["trades"]])


def _research(rows: list[dict]) -> list[dict]:
    return [row for row in rows if row["file_path"].endswith(RESEARCH_OOS_SUFFIX)]


# --------------------------------------------------------------------------- which keys


def test_it_is_off_by_default_and_names_the_lanes_four_short_keys(tmp_path) -> None:
    assert AppSettings.model_fields[FLAG].default is False
    off, on = make_settings(tmp_path), make_settings(tmp_path, **{FLAG: True})
    for timeframe in ("5m", "10m", "15m", "1h", "1d"):
        assert research_strategies(off, timeframe) == frozenset()
    assert research_strategies(on, "5m") == {"vwap_reclaim"}
    assert research_strategies(on, "10m") == {"vwap_reclaim"}
    assert research_strategies(on, "15M") == RESEARCHED_15M
    assert research_strategies(on, "1h") == research_strategies(on, "1d") == frozenset()
    # Exactly the short keys of the practice lane's default focus, in the lane's own names.
    focus = AppSettings.model_fields["paper_exploration_lane_focus"].default_factory()
    keys = {f"{name}:short:{tf}" for name, tfs in RESEARCH_TIMEFRAMES.items() for tf in tfs}
    assert keys == {key for key in focus if ":short:" in key}
    assert lane_key(f"vwap_reclaim{RESEARCH_NAME_SUFFIX}:5m") == "vwap_reclaim:short:5m"


# --------------------------------------------------------------------------- the pass


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("intraday_short")
    return {"off": _run(tmp, on=False), "on": _run(tmp, on=True)}


def test_off_the_pass_writes_no_research_row_and_logs_nothing_new(runs) -> None:
    _, _, rows, events = runs["off"]
    assert sorted(row["strategy_name"] for row in rows) == sorted(STRATEGIES)
    assert all(row["file_path"].endswith(":walk_forward_oos") for row in rows)
    (run_log,) = [payload for event, payload in events if event == "batch_backtest_run"]
    assert "intraday_short_research" not in run_log


def test_on_every_long_row_log_and_the_summary_stay_exactly_what_they_were(runs) -> None:
    _, summary_off, rows_off, events_off = runs["off"]
    _, summary_on, rows_on, events_on = runs["on"]
    long_on = [row for row in rows_on if row not in _research(rows_on)]
    assert [_persisted(row) for row in long_on] == [_persisted(row) for row in rows_off]
    assert any(row["trades"] for row in rows_off)  # not an empty comparison
    assert summary_on.model_dump(exclude={"generated_at"}) == summary_off.model_dump(exclude={"generated_at"})

    def without_tally(events):
        return [
            (event, {key: value for key, value in payload.items() if key != "intraday_short_research"})
            for event, payload in events
        ]

    assert without_tally(events_on) == events_off
    (run_log,) = [payload for event, payload in events_on if event == "batch_backtest_run"]
    tally = run_log["intraday_short_research"]
    assert (tally["units"], tally["failed"], tally["skipped_deadline"]) == (2, 0, 0)
    assert tally["seconds"] >= 0


def test_on_each_researched_key_gets_one_short_row_priced_like_its_long_mirror(runs) -> None:
    _, _, rows_on, _ = runs["on"]
    research = _research(rows_on)
    assert {row["strategy_name"] for row in research} == {f"{name}{RESEARCH_NAME_SUFFIX}" for name in RESEARCHED_15M}
    assert len(research) == 2
    traded = 0
    for row in research:
        (long_row,) = [
            other for other in rows_on
            if other["strategy_name"] == row["strategy_name"].removesuffix(RESEARCH_NAME_SUFFIX)
        ]
        assert row["file_path"] == long_row["file_path"].removesuffix(":walk_forward_oos") + RESEARCH_OOS_SUFFIX
        metrics, mirror = row["metrics"], long_row["metrics"]
        # The same folds and sealed holdout, the same profiles, the sum of squares the review needs.
        assert metrics["out_of_sample"] is True and metrics["fold_count"] == mirror["fold_count"] > 0
        assert metrics["holdout_evaluated"] is mirror["holdout_evaluated"] is True
        assert set(metrics[COST_PROFILES_FIELD]) == set(mirror[COST_PROFILES_FIELD]) == set(VENUE_PROFILE_NAMES)
        assert review.SUMSQ_FIELD in metrics
        assert metrics["number_of_trades"] == len(row["trades"])
        # Shorts only, flattened by the session's last bar like the long ones.
        assert all(trade.get("side") == "short" for trade in row["trades"])
        assert all(trade.get("side") != "short" for trade in long_row["trades"])
        traded += len(row["trades"])
        assert not [trade for trade in row["trades"] if trade["entry_time"][:10] != trade["exit_time"][:10]]
    assert traded > 0  # the frames do produce short trades


def test_the_short_run_replays_the_long_units_signals(tmp_path, monkeypatch) -> None:
    calls = {"n": 0}
    original = VWAPReclaimStrategy.generate_signal

    def counted(self, data, symbol):
        calls["n"] += 1
        return original(self, data, symbol)

    monkeypatch.setattr(VWAPReclaimStrategy, "generate_signal", counted)
    _run(tmp_path, on=False)
    off, calls["n"] = calls["n"], 0
    _run(tmp_path, on=True)
    assert off > 0 and calls["n"] == off  # the strategy is not evaluated a second time


def test_a_unit_past_the_deadline_is_skipped_not_run_late(tmp_path) -> None:
    service, _, rows, _ = _run(tmp_path, on=True)
    before = len(rows)
    tally = {"units": 0, "failed": 0, "skipped_deadline": 0, "seconds": 0.0}
    service._run_intraday_short_research(
        batch_module.EngineConfig(), {}, SYMBOL, SimpleNamespace(name="vwap_reclaim"), None, "15m", None,
        tally=tally, late=True,
    )
    assert tally == {"units": 0, "failed": 0, "skipped_deadline": 1, "seconds": 0.0}
    assert len(rows) == before


def test_a_failing_short_run_never_touches_the_long_pass(tmp_path, monkeypatch) -> None:
    _, summary_off, rows_off, _ = _run(tmp_path, on=False)
    original = BatchBacktestService._run_strategy

    def failing(self, **kwargs):
        if str(kwargs.get("row_name") or "").endswith(RESEARCH_NAME_SUFFIX):
            raise RuntimeError("boom")
        return original(self, **kwargs)

    monkeypatch.setattr(BatchBacktestService, "_run_strategy", failing)
    _, summary_on, rows_on, events = _run(tmp_path, on=True)
    assert [_persisted(row) for row in rows_on] == [_persisted(row) for row in rows_off]
    assert summary_on.model_dump(exclude={"generated_at"}) == summary_off.model_dump(exclude={"generated_at"})
    (run_log,) = [payload for event, payload in events if event == "batch_backtest_run"]
    assert run_log["intraday_short_research"]["failed"] == 2
    failures = [payload for event, payload in events if event == "backtest_intraday_short_research_failed"]
    assert {payload["strategy_name"] for payload in failures} == RESEARCHED_15M
    assert all(payload["error"] == "RuntimeError: boom" for payload in failures)


def test_daily_hourly_and_in_sample_runs_never_research(tmp_path) -> None:
    settings = make_settings(tmp_path, **{FLAG: True})
    rows, logs = _Rows(), _Logs()
    service = BatchBacktestService(
        settings=settings, market_data_engine=_Bars(_intraday_frame(5), 5),
        backtest_repository=rows, run_log_repository=logs,
    )
    service.run(symbols=[SYMBOL], timeframes=["15m"], strategy_names=STRATEGIES, walk_forward=False)
    service.run(symbols=[SYMBOL], timeframes=["1h"], strategy_names=STRATEGIES)
    assert not _research(rows.rows)
    assert not [p for event, p in logs.events if event == "batch_backtest_run" and "intraday_short_research" in p]


# --------------------------------------------------------------------------- isolation


def _db(tmp_path, **overrides):
    settings = make_settings(tmp_path, **overrides)
    db = Database(settings)
    db.initialize()
    return settings, db


def _row(repo, *, symbol, name, tf="5m", suffix=RESEARCH_OOS_SUFFIX, results=None, age_hours=0.0, **metrics):
    results = results if results is not None else [150.0, -50.0] * 15  # 30 trades, mean +50
    completed = (utc_now() - timedelta(hours=age_hours)).isoformat()
    repo.create(
        backtest_id=f"bt_{symbol}_{name}_{tf}_{suffix}_{age_hours}",
        symbol=symbol,
        strategy_name=name,
        file_path=f"alpaca:{tf}:{symbol}{suffix}",
        started_at=completed,
        completed_at=completed,
        metrics={
            "number_of_trades": len(results),
            "expectancy_usd": sum(results) / len(results),
            "pnl_sumsq_usd": sum(value * value for value in results),
            "holdout_trades": 8, "holdout_expectancy_usd": 20.0, "out_of_sample": True,
            "profit_factor": 3.0, "annualized_return_pct": 40.0, "max_drawdown_pct": 2.0,
            COST_PROFILES_FIELD: {
                name_: {"number_of_trades": len(results), "expectancy_usd": 60.0 - 20.0 * index,
                        "holdout_trades": 8, "holdout_expectancy_usd": 25.0}
                for index, name_ in enumerate(VENUE_PROFILE_NAMES)
            },
            **metrics,
        },
        trades=[],
    )


def _research_rows(repo, tf="5m"):
    for symbol in ("AAA", "BBB"):  # pooled: 60 trades at +0.5R, 16 holdout trades, all positive
        _row(repo, symbol=symbol, name=f"vwap_reclaim{RESEARCH_NAME_SUFFIX}", tf=tf)


def test_research_rows_reach_no_gate_verdict_or_baseline(tmp_path) -> None:
    settings, db = _db(tmp_path)
    repo, state = BacktestRepository(db), RuntimeStateRepository(db)
    _research_rows(repo)

    assert compute_verdicts(db, settings) == {}
    refresh_verdicts(db, settings, state)
    assert json.loads(state.get(VERDICTS_KEY))["verdicts"] == {}
    # The daily short verdicts (the paper short lane's evidence) do not see them either.
    assert refresh_short_verdicts(db, settings, state) == {}
    assert json.loads(state.get(SHORT_VERDICTS_KEY))["verdicts"] == {}
    assert repo.expectancy_by_strategy() == {}

    gate = make_settings(tmp_path, require_strategy_oos_evidence=True)
    for strategy in ("vwap_reclaim", "vwap_reclaim:short", f"vwap_reclaim{RESEARCH_NAME_SUFFIX}"):
        assert evidence_blocker(gate, state, strategy=strategy, timeframe="5m") == "strategy_lacks_oos_evidence"
    # Their own pattern finds them, and only them.
    _row(repo, symbol="AAA", name="vwap_reclaim", suffix=":walk_forward_oos")
    _row(repo, symbol="AAA", name="mean_reversion:short", tf="1d", suffix=":walk_forward_oos_short")
    assert list(compute_verdicts(db, settings, pattern=RESEARCH_OOS_PATTERN)) == [
        f"vwap_reclaim{RESEARCH_NAME_SUFFIX}:5m"
    ]
    assert list(compute_verdicts(db, settings)) == ["vwap_reclaim:5m"]
    assert list(refresh_short_verdicts(db, settings, state)) == ["mean_reversion:short:1d"]


def test_a_newer_research_row_is_never_a_strategys_backtest_summary(tmp_path) -> None:
    from app.screener.service_backtests import backtest_validation as screener_validation
    from app.signals.backtests import backtest_validation as signal_validation

    settings, db = _db(tmp_path, min_backtest_trades_for_alerts=1, min_backtest_profit_factor=1.0)
    repo = BacktestRepository(db)
    _row(repo, symbol="AAA", name="vwap_reclaim", suffix=":walk_forward_oos", results=[7.0] * 30, age_hours=5)
    _row(repo, symbol="AAA", name=f"vwap_reclaim{RESEARCH_NAME_SUFFIX}")

    for summary in (repo.get_latest_summary("AAA", "vwap_reclaim"),
                    repo.get_latest_summary("AAA", "vwap_reclaim", timeframe="5m")):
        assert summary["strategy_name"] == "vwap_reclaim"
        assert summary["file_path"].endswith(":walk_forward_oos")
        assert summary["metrics"]["expectancy_usd"] == 7.0
    # A mirrored short's own lookup name (app/screener/short_mirror.py) finds nothing.
    assert repo.get_latest_summary("AAA", "vwap_reclaim:short") is None
    assert repo.get_latest_summary("AAA", "vwap_reclaim:short", timeframe="5m") is None
    service = SimpleNamespace(backtests=repo, settings=settings)
    for result in (screener_validation(service, "AAA", "vwap_reclaim", "5m"),
                   signal_validation(service, SimpleNamespace(symbol="AAA", strategy_name="vwap_reclaim"))):
        assert result["summary"]["strategy_name"] == "vwap_reclaim"
    assert screener_validation(service, "AAA", "vwap_reclaim:short", "5m")["summary"] is None


# --------------------------------------------------------------------------- the review


def _review(state) -> dict:
    return review.read_review(state)


def test_the_review_shows_the_short_research_in_its_own_section(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("app.performance.strategy_evidence.utc_now", lambda: MONDAY)
    monkeypatch.setattr("tests.test_intraday_short_research.utc_now", lambda: MONDAY)
    settings, db = _db(tmp_path, **{FLAG: True})
    repo, state = BacktestRepository(db), RuntimeStateRepository(db)
    _research_rows(repo)
    _row(repo, symbol="AAA", name="vwap_reclaim", suffix=":walk_forward_oos", results=[-30.0, 10.0] * 20)

    refresh_verdicts(db, settings, state)
    shown = _review(state)
    assert list(shown["keys"]) == ["vwap_reclaim:5m"]  # the long reading has no short row in it
    section = shown[review.SHORT_RESEARCH_FIELD]
    assert list(section["keys"]) == ["vwap_reclaim:short:5m"]
    entry = section["keys"]["vwap_reclaim:short:5m"]
    assert (entry["n"], entry["r"], entry["exact"], entry["label"]) == (60, 0.5, 1.0, "positive")
    # 60 results of +150 / -50 around +50: sample sd 100.84, standard error 13.02 -> 0.1302R.
    assert entry["se"] == pytest.approx(0.1302, abs=1e-4)
    assert entry["lo"] == pytest.approx(0.5 - 1.96 * 0.1302, abs=1e-3)
    assert entry["hi"] == pytest.approx(0.5 + 1.96 * 0.1302, abs=1e-3)
    assert (entry["symbols"], entry["holdout_n"], entry["holdout_r"]) == (2, 16, 0.2)
    assert (entry["alpaca_r"], entry["stress_r"]) == (0.6, 0.4)
    assert section["days"] == {"vwap_reclaim:short:5m": [["2026-12-14", 0.5, 60]]}
    assert section["day_stats"]["vwap_reclaim:short:5m"]["days"] == 1
    assert "vwap_reclaim:short:5m" not in shown["days"]


def test_the_section_changes_no_verdict_and_is_absent_while_the_flag_is_off(tmp_path) -> None:
    payloads = {}
    for on in (False, True):
        settings, db = _db(tmp_path / str(on), **{FLAG: on})
        repo, state = BacktestRepository(db), RuntimeStateRepository(db)
        _research_rows(repo)
        _row(repo, symbol="AAA", name="vwap_reclaim", suffix=":walk_forward_oos")
        refresh_verdicts(db, settings, state)
        stored = json.loads(state.get(VERDICTS_KEY))
        payloads[on] = (stored["verdicts"], sorted(stored), sorted(stored["passing_since"]))
        shown = json.loads(state.get(review.REVIEW_KEY))
        assert (review.SHORT_RESEARCH_FIELD in shown) is on
        assert list(shown["keys"]) == ["vwap_reclaim:5m"]
    assert payloads[True] == payloads[False]


def test_a_stored_section_is_kept_when_the_flag_goes_off_or_its_query_fails(tmp_path, monkeypatch) -> None:
    settings, db = _db(tmp_path, **{FLAG: True})
    repo, state = BacktestRepository(db), RuntimeStateRepository(db)
    _research_rows(repo)
    _row(repo, symbol="AAA", name="vwap_reclaim", suffix=":walk_forward_oos")
    refresh_verdicts(db, settings, state)
    first = json.loads(state.get(review.REVIEW_KEY))[review.SHORT_RESEARCH_FIELD]

    def boom(*args, **kwargs):
        raise RuntimeError("no database")

    monkeypatch.setattr(review, "short_research_section", boom)
    refresh_verdicts(db, settings, state)
    stored = json.loads(state.get(review.REVIEW_KEY))
    assert stored[review.SHORT_RESEARCH_FIELD] == first and list(stored["keys"]) == ["vwap_reclaim:5m"]
    monkeypatch.undo()

    off = make_settings(tmp_path, **{FLAG: False})
    refresh_verdicts(db, off, state)
    assert json.loads(state.get(review.REVIEW_KEY))[review.SHORT_RESEARCH_FIELD] == first
    # A runtime state without a database handle: the long review alone, as before.
    bare = SimpleNamespace(values={})
    bare.get, bare.set = bare.values.get, bare.values.__setitem__
    assert review.refresh_review([], settings, bare, MONDAY) is True
    assert review.SHORT_RESEARCH_FIELD not in json.loads(bare.values[review.REVIEW_KEY])


def test_the_verdict_refresh_itself_is_not_changed_for_the_research() -> None:
    """The functions the live gate runs stay as they were: the section is read by the review,
    through the runtime state's own database handle."""

    import inspect

    from app.performance import strategy_evidence

    for func in (strategy_evidence.refresh_verdicts, strategy_evidence.compute_verdicts,
                 strategy_evidence.evidence_blocker):
        source = inspect.getsource(func)
        assert "research" not in source.lower() and "short" not in source.lower(), func.__name__
    assert "refresh_review(rows, settings, runtime_state, now)" in inspect.getsource(
        strategy_evidence.refresh_verdicts
    )
