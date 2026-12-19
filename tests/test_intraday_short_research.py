"""Intraday short research (roadmap stage 3, 2026-12-10; research and display only).

Covers ``app/backtesting/intraday_short_research.py`` and its hook in the minute-bar pass: with
the flag off the pass is what it was; with it on every long row, run log and the summary are
still the same and one relabelled short row is added per researched key; no evidence gate,
verdict, decay baseline or backtest lookup can read such a row; and the strategy review shows
them in a section of their own.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.backtesting import batch as batch_module
from app.backtesting.batch import BatchBacktestService
from app.backtesting.cost_model import CostModel, with_etoro_trade_fees
from app.backtesting.engine import BacktestEngine, EngineConfig
from app.backtesting.intraday_short_research import (
    RESEARCH_NAME_SUFFIX,
    RESEARCH_OOS_PATTERN,
    RESEARCH_OOS_SUFFIX,
    RESEARCH_TIMEFRAMES,
    lane_key,
    research_strategies,
)
from app.backtesting.metrics import bars_per_year_for
from app.backtesting.strategy_selection import strategy_kwargs_for, strategy_specs_for
from app.backtesting.venue_costs import COST_PROFILES_FIELD, VENUE_PROFILE_NAMES, venue_cost_models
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
from app.strategies import get_strategy
from app.strategies.vwap_reclaim import VWAPReclaimStrategy
from app.utils.time import utc_now
from tests.conftest import make_settings
from tests.test_backtest_long_parity import (
    SYMBOL,
    _Bars,
    _daily_frame,
    _intraday_frame,
    _Logs,
    _Rows,
)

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


def test_the_switch_and_the_lanes_four_short_keys(tmp_path) -> None:
    # On in code (like the daily short research), off in the test defaults and for a settings
    # object that does not have the switch at all.
    assert AppSettings.model_fields[FLAG].default is True
    off, on = make_settings(tmp_path), make_settings(tmp_path, **{FLAG: True})
    assert getattr(off, FLAG) is False
    for timeframe in ("5m", "10m", "15m", "1h", "1d"):
        assert research_strategies(off, timeframe) == frozenset()
        assert research_strategies(SimpleNamespace(), timeframe) == frozenset()
    assert research_strategies(on, "5m") == {"vwap_reclaim"}
    assert research_strategies(on, "10m") == {"vwap_reclaim"}
    assert research_strategies(on, "15M") == RESEARCHED_15M
    assert research_strategies(on, "1h") == research_strategies(on, "1d") == frozenset()
    # Exactly the short keys of the practice lane's default focus and the two the operator stopped
    # on 2026-12-19 (still researched, so a recovery shows), in the lane's own names.
    focus = AppSettings.model_fields["paper_exploration_lane_focus"].default_factory()
    stopped = AppSettings.model_fields["paper_stopped_strategy_keys"].default_factory()
    keys = {f"{name}:short:{tf}" for name, tfs in RESEARCH_TIMEFRAMES.items() for tf in tfs}
    assert keys == {key for key in [*focus, *stopped] if ":short:" in key}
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


def test_each_short_row_is_the_row_an_independently_built_short_run_gives(tmp_path, runs) -> None:
    """Priced and filled like the long mirror: a config written out here (the $10,000 account,
    the risk setting, eToro's fees, the bar-late fill, the session flatten, both cost profiles)
    and a fresh strategy that replays nothing must give the same row to the last digit."""

    _, _, rows_on, _ = runs["on"]
    settings = make_settings(tmp_path)
    assert settings.intraday_flatten_minutes_before_close > 0  # the live flatten is on
    assert settings.walk_forward_intraday_entry_delay_bars == 1
    config = EngineConfig(
        initial_cash=10_000.0,
        risk_per_trade_pct=float(settings.max_risk_per_trade_pct),
        bars_per_year=bars_per_year_for("15m"),
        flatten_at_session_end=True,
        min_stop_session_atr_multiple=float(settings.min_stop_session_atr_multiple),
        entry_delay_bars=1,
        short_entries=True,
        cost_model=with_etoro_trade_fees(CostModel(), crypto=False),
    )
    profiles = {name: replace(config, cost_model=model) for name, model in venue_cost_models().items()}
    specs = {spec.name: spec for spec in strategy_specs_for(settings, timeframe="15m")}
    for row in _research(rows_on):
        name = row["strategy_name"].removesuffix(RESEARCH_NAME_SUFFIX)
        own = _Rows()
        service = BatchBacktestService(
            settings=settings, market_data_engine=None, backtest_repository=own, run_log_repository=_Logs()
        )
        service._run_strategy(
            engine=BacktestEngine(config=config),
            symbol=SYMBOL,
            strategy=get_strategy(name, **strategy_kwargs_for(settings, specs[name])),
            history=_intraday_frame(5),
            timeframe="15m",
            provider=None,
            walk_forward=True,
            cost_profiles=profiles,
        )
        (independent,) = own.rows
        assert json.dumps(independent["metrics"]) == json.dumps(row["metrics"]), name
        assert json.dumps(independent["trades"]) == json.dumps(row["trades"]), name
        # And it is priced: each trade paid eToro's $1 a side.
        assert row["trades"] and all(trade["commission_usd"] >= 2.0 for trade in row["trades"])


class _Clock:
    """The pass's clock: a long unit takes 10 s and a short research unit 4 s."""

    def __init__(self, monkeypatch):
        self.now = 0.0
        original = BatchBacktestService._run_strategy

        def timed(service, **kwargs):
            result = original(service, **kwargs)
            if str(kwargs.get("row_name") or "").endswith(RESEARCH_NAME_SUFFIX):
                self.now += 4.0
            elif kwargs.get("persist", True):
                self.now += 10.0
            return result

        monkeypatch.setattr(BatchBacktestService, "_run_strategy", timed)
        monkeypatch.setattr(batch_module, "time", SimpleNamespace(monotonic=lambda: self.now))


def _deadline_run(tmp_path, monkeypatch, *, on: bool, deadline: float):
    with monkeypatch.context() as patch:
        _Clock(patch)
        return _run(tmp_path, on=on, deadline_seconds=deadline)


def test_a_unit_due_after_the_deadline_is_skipped_and_the_pass_ends_as_without_it(tmp_path, monkeypatch) -> None:
    """Deadline 10 s: the first long unit ends on it, so its short unit must not start."""

    _, summary_off, rows_off, _ = _deadline_run(tmp_path, monkeypatch, on=False, deadline=10.0)
    _, summary_on, rows_on, events = _deadline_run(tmp_path, monkeypatch, on=True, deadline=10.0)
    assert len(rows_off) == 1 and rows_off[0]["strategy_name"] in RESEARCHED_15M
    assert [_persisted(row) for row in rows_on] == [_persisted(row) for row in rows_off]
    assert summary_on.model_dump(exclude={"generated_at"}) == summary_off.model_dump(exclude={"generated_at"})
    assert (summary_on.stopped_mid_symbol, summary_on.resume_unit) == (True, 1)
    (run_log,) = [payload for event, payload in events if event == "batch_backtest_run"]
    assert run_log["intraday_short_research"] == {"units": 0, "failed": 0, "skipped_deadline": 1, "seconds": 0.0}


def test_under_a_deadline_a_pass_writes_an_identical_prefix_of_the_long_rows(tmp_path, monkeypatch) -> None:
    """The cost, stated: the research's seconds come out of the pass's deadline, so a pass can
    reach fewer long units. Deadline 12 s: without it two long units start (0 s, 10 s); with it
    the first unit's short run ends at 14 s and the second long unit waits for the next pass."""

    _, summary_off, rows_off, _ = _deadline_run(tmp_path, monkeypatch, on=False, deadline=12.0)
    _, summary_on, rows_on, events = _deadline_run(tmp_path, monkeypatch, on=True, deadline=12.0)
    long_on = [row for row in rows_on if row not in _research(rows_on)]
    assert (len(rows_off), len(long_on), len(_research(rows_on))) == (2, 1, 1)
    assert [_persisted(row) for row in long_on] == [_persisted(row) for row in rows_off[:1]]
    assert (summary_off.resume_unit, summary_on.resume_unit) == (2, 1)  # the cursor resumes there
    (run_log,) = [payload for event, payload in events if event == "batch_backtest_run"]
    tally = run_log["intraday_short_research"]
    assert (tally["units"], tally["skipped_deadline"], tally["seconds"]) == (1, 0, 4.0)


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


def test_daily_hourly_in_sample_and_crypto_runs_never_research(tmp_path) -> None:
    settings = make_settings(tmp_path, **{FLAG: True})
    rows, logs = _Rows(), _Logs()

    def service(frame):
        return BatchBacktestService(
            settings=settings, market_data_engine=_Bars(frame, 5), backtest_repository=rows, run_log_repository=logs
        )

    minute = service(_intraday_frame(5))
    minute.run(symbols=[SYMBOL], timeframes=["15m"], strategy_names=STRATEGIES, walk_forward=False)
    minute.run(symbols=[SYMBOL], timeframes=["1h"], strategy_names=STRATEGIES)
    minute.run(symbols=["BTCUSD"], timeframes=["15m"], strategy_names=STRATEGIES)  # no equity cost profiles
    service(_daily_frame(7)).run(symbols=[SYMBOL], timeframes=["1d"], strategy_names=["trend_following", "vwap_reclaim"])
    assert len(rows.rows) >= 4 and not _research(rows.rows)
    runs = [payload for event, payload in logs.events if event == "batch_backtest_run"]
    assert len(runs) == 4 and not [payload for payload in runs if "intraday_short_research" in payload]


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
    assert (entry["alpaca_n"], entry["stress_n"]) == (60, 60)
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


def test_the_sections_query_runs_at_most_every_two_hours(tmp_path, monkeypatch) -> None:
    settings, db = _db(tmp_path, **{FLAG: True})
    repo, state = BacktestRepository(db), RuntimeStateRepository(db)
    _research_rows(repo)
    calls = []
    original = review.short_research_section

    def counted(*args, **kwargs):
        calls.append(args[3])
        return original(*args, **kwargs)

    monkeypatch.setattr(review, "short_research_section", counted)
    start = utc_now()
    minutes = (0, 30, 60, 90, 119, 120, 150, 240)
    for minute in minutes:
        assert review.refresh_review([], settings, state, start + timedelta(minutes=minute)) is True
        stored = json.loads(state.get(review.REVIEW_KEY))
        assert list(stored[review.SHORT_RESEARCH_FIELD]["keys"]) == ["vwap_reclaim:short:5m"]
    assert calls == [start + timedelta(minutes=minute) for minute in (0, 120, 240)]
    assert review.SHORT_RESEARCH_REFRESH_MINUTES == 120
    # A stamp it cannot read, or one from the future, is refreshed rather than trusted.
    for stamp in ("not a time", (start + timedelta(days=2)).isoformat(), None):
        stored = json.loads(state.get(review.REVIEW_KEY))
        stored[review.SHORT_RESEARCH_FIELD]["computed_at"] = stamp
        state.set(review.REVIEW_KEY, json.dumps(stored))
        before = len(calls)
        review.refresh_review([], settings, state, start + timedelta(minutes=241))
        assert len(calls) == before + 1
