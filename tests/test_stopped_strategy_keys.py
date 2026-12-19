"""Operator 2026-12-19, "Stop losing strategies": the keys the stage 2 review of 2026-12-18 read
as clearly losing place no paper entry, in either lane (``paper_stopped_strategy_keys``).

* the production list: the two daily keys, the 24 minute-bar long keys and the two intraday
  short keys of that reading, each one a registered spec can produce; the two shorts leave the
  practice lane's focus;
* the evidence gate refuses a stopped key (``strategy_key_stopped``) whatever its evidence and
  whether or not evidence is required; another timeframe of the same strategy, and the other side
  of the same key, are untouched;
* the exploration lane does not take it (not an evidence refusal), long or short, and the eToro
  copy refuses it;
* the boot snapshot shows the list, so a deploy can be checked.

Paper only: nothing here loosens anything; open positions keep their exits.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import app.workflow.exploration as exploration_module
import app.workflow.paper_only as paper_only_module
from app.automation.policy_snapshot import effective_execution_policy
from app.performance.strategy_evidence import (
    SHORT_VERDICTS_KEY,
    STRATEGY_KEY_STOPPED,
    VERDICTS_KEY,
    evidence_blocker,
    key_stopped,
    stopped_keys,
)
from app.runtime_settings import AppSettings
from app.workflow.paper_only import PaperOnlyPass
from app.workflow.paper_shorts import short_evidence_blocker
from tests.conftest import make_settings
from tests.test_etoro_live_mirror import _Client, _mirror, _PaperLedger, _proposal, _run, _state
from tests.test_etoro_live_sizing import _blocked
from tests.test_paper_exploration_lane import EXPLORE, PASSING, _blockers, _lane
from tests.test_paper_only_pass import NOW, _candidate
from tests.test_paper_shorts_admission import LANE, SHORT_FULL, _short, _short_verdicts, _shorts
from tests.test_workflow_service import FakeState

STOPPED_DAILY = ["overnight_drift:1d", "pullback_trend:1d"]
STOPPED_MINUTE_LONGS = [
    "anchored_vwap_pullback_continuation:5m",
    "anchored_vwap_pullback_continuation:15m",
    "confluence_recovery_breakout:15m",
    "early_breakout_pullback_continuation:15m",
    "ema_trend_stack:5m",
    "ema_trend_stack:10m",
    "ema_trend_stack:15m",
    "failed_breakdown_reversal:15m",
    "inside_bar_narrow_range_breakout:15m",
    "intraday_vwap_trend:15m",
    "liquidity_expansion_continuation:5m",
    "liquidity_expansion_continuation:15m",
    "momentum_breakout:15m",
    "opening_range_breakout_retest:5m",
    "opening_range_breakout_retest:15m",
    "relative_volume_reclaim_continuation:5m",
    "relative_volume_reclaim_continuation:15m",
    "rsi_reversal:5m",
    "rsi_reversal:10m",
    "rsi_reversal:15m",
    "rsi_vwap_ema_confluence:5m",
    "vwap_reclaim:5m",
    "vwap_reclaim:10m",
    "vwap_reclaim:15m",
]
STOPPED_SHORTS = ["vwap_reclaim:short:5m", "vwap_reclaim:short:10m"]
PRODUCTION = [*STOPPED_DAILY, *STOPPED_MINUTE_LONGS, *STOPPED_SHORTS]


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    import app.risk.context as risk_context

    monkeypatch.setattr(paper_only_module, "utc_now", lambda: NOW)
    monkeypatch.setattr(risk_context, "utc_now", lambda: NOW)
    monkeypatch.setattr(exploration_module, "utc_now", lambda: NOW)  # 11:00 New York
    monkeypatch.setattr(paper_only_module, "_LOGGED", {})


def _passing_state(*keys: str) -> FakeState:
    state = FakeState()
    cache = {"computed_at": "2099-01-01T00:00:00+00:00", "verdicts": {}}
    for key in keys:
        cache["verdicts"][key] = {"passed": True, "paper_passed": True, "oos_expectancy_r": 0.5}
    state.set(VERDICTS_KEY, json.dumps(cache))
    return state


# --- the production list ---------------------------------------------------------------------


def test_the_production_list_is_the_12_18_reading() -> None:
    default = AppSettings.model_fields["paper_stopped_strategy_keys"].default_factory()
    assert default == PRODUCTION and len(default) == 28 and len(set(default)) == 28
    assert len(STOPPED_MINUTE_LONGS) == 24
    # Every key is one a registered strategy spec can produce.
    from app.strategies import STRATEGY_SPECS

    specs = {(spec.name, spec.timeframe) for spec in STRATEGY_SPECS}
    assert all((key.split(":")[0], key.split(":")[-1]) in specs for key in default)
    # Unclear keys keep running: none of the 12-18 reading's unclear daily keys is stopped.
    for unclear in ("ema_trend_stack:1d", "trend_following:1d", "momentum_breakout:1d"):
        assert unclear not in default


def test_the_two_stopped_shorts_leave_the_practice_focus() -> None:
    focus = AppSettings.model_fields["paper_exploration_lane_focus"].default_factory()
    assert focus == ["gap_continuation_fade:15m", "vwap_reclaim:short:15m", "intraday_vwap_trend:short:15m"]
    stopped = AppSettings.model_fields["paper_stopped_strategy_keys"].default_factory()
    assert not set(focus) & set(stopped)


def test_a_comma_separated_setting_read_in_lower_case(tmp_path) -> None:
    settings = make_settings(tmp_path, paper_stopped_strategy_keys="Pullback_Trend:1D, x:short:5m ,")
    assert settings.paper_stopped_strategy_keys == ["pullback_trend:1d", "x:short:5m"]
    assert stopped_keys(settings) == frozenset({"pullback_trend:1d", "x:short:5m"})
    assert make_settings(tmp_path, paper_stopped_strategy_keys="").paper_stopped_strategy_keys == []
    assert stopped_keys(SimpleNamespace()) == frozenset()  # absent: none stopped
    assert key_stopped(SimpleNamespace(paper_stopped_strategy_keys=[" A:1D "]), "a:1d")
    assert not key_stopped(SimpleNamespace(), "a:1d")


def test_the_boot_snapshot_shows_the_list(tmp_path) -> None:
    settings = make_settings(tmp_path, paper_stopped_strategy_keys=PRODUCTION)
    assert effective_execution_policy(settings)["paper_stopped_strategies"] == PRODUCTION


# --- the evidence gate -----------------------------------------------------------------------


@pytest.mark.parametrize("required", [True, False])
def test_the_gate_refuses_a_stopped_key_whatever_its_evidence(required) -> None:
    state = _passing_state("pullback_trend:1d", "pullback_trend:5m")
    settings = SimpleNamespace(
        require_strategy_oos_evidence=required,
        paper_oos_bar_enabled=True,
        paper_stopped_strategy_keys=["pullback_trend:1d"],
    )
    for paper in (True, False):
        assert (
            evidence_blocker(settings, state, strategy="pullback_trend", timeframe="1D", paper=paper)
            == STRATEGY_KEY_STOPPED
        )
        # Another timeframe of the same strategy is judged on its evidence, as before.
        assert evidence_blocker(settings, state, strategy="pullback_trend", timeframe="5m", paper=paper) is None
    assert evidence_blocker(settings, None, strategy="pullback_trend", timeframe="1d") == STRATEGY_KEY_STOPPED
    # A short key does not stop the long of the same strategy and timeframe.
    shorts_only = SimpleNamespace(
        require_strategy_oos_evidence=required, paper_stopped_strategy_keys=["pullback_trend:short:1d"]
    )
    assert evidence_blocker(shorts_only, state, strategy="pullback_trend", timeframe="1d") is None


def test_the_short_gate_refuses_a_stopped_short_key_and_only_that() -> None:
    raw = _short_verdicts({"vwap_reclaim:short:5m": SHORT_FULL, "vwap_reclaim:short:15m": SHORT_FULL})[
        SHORT_VERDICTS_KEY
    ]
    settings = SimpleNamespace(paper_oos_bar_enabled=True, paper_stopped_strategy_keys=STOPPED_SHORTS)
    assert short_evidence_blocker(settings, raw, strategy="vwap_reclaim", timeframe="5m") == STRATEGY_KEY_STOPPED
    assert short_evidence_blocker(settings, raw, strategy="vwap_reclaim", timeframe="15m") is None
    # A long key does not stop the short of the same strategy and timeframe.
    longs_only = SimpleNamespace(paper_oos_bar_enabled=True, paper_stopped_strategy_keys=["vwap_reclaim:5m"])
    assert short_evidence_blocker(longs_only, raw, strategy="vwap_reclaim", timeframe="5m") is None


# --- the lanes and the eToro copy ------------------------------------------------------------


def test_the_exploration_lane_does_not_take_a_stopped_key(tmp_path) -> None:
    auto, _ = _lane(tmp_path, paper_stopped_strategy_keys=[f"{EXPLORE}:1d"])
    paper_pass = PaperOnlyPass(auto)
    candidate = _candidate("UBER", EXPLORE)
    assert _blockers(auto, candidate, paper_pass) == [STRATEGY_KEY_STOPPED]
    assert paper_pass.tags(candidate) == {} and paper_pass.risk_pct(candidate) is None
    assert not paper_pass.exploration.likely(candidate)  # not ordered as an exploration candidate
    # Stopping another timeframe leaves it an exploration entry, as before.
    other, _ = _lane(tmp_path / "other", paper_stopped_strategy_keys=[f"{EXPLORE}:5m"])
    assert _blockers(other, candidate, PaperOnlyPass(other)) == []


def test_a_stopped_key_whose_evidence_passes_is_refused_too(tmp_path) -> None:
    auto, _ = _lane(tmp_path, paper_stopped_strategy_keys=[f"{PASSING}:1d"])
    assert _blockers(auto, _candidate("ADP", PASSING), PaperOnlyPass(auto)) == [STRATEGY_KEY_STOPPED]


def test_an_exploration_short_of_a_stopped_short_key_is_refused(tmp_path) -> None:
    stopped, _ = _shorts(
        tmp_path, short_verdicts={}, paper_stopped_strategy_keys=["momentum_breakout:short:1d"], **LANE
    )
    short = _short("TSLA", "momentum_breakout")
    paper_pass = PaperOnlyPass(stopped)
    assert _blockers(stopped, short, paper_pass) == [STRATEGY_KEY_STOPPED]
    assert paper_pass.tags(short) == {}
    # The long key stopped: the short is still an exploration short.
    longs, _ = _shorts(
        tmp_path / "long", short_verdicts={}, paper_stopped_strategy_keys=["momentum_breakout:1d"], **LANE
    )
    assert _blockers(longs, short, PaperOnlyPass(longs)) == []


def test_the_etoro_copy_refuses_a_stopped_key_and_says_why(tmp_path) -> None:
    client = _Client()
    state = _state(passing=("momentum_breakout:1d",))
    service, logs = _mirror(
        tmp_path,
        client=client,
        state=state,
        paper_trades=_PaperLedger(("momentum_breakout",)),
        paper_stopped_strategy_keys=["momentum_breakout:1d"],
    )
    assert _run(service, _proposal("AAPL", strategy="momentum_breakout")) is None and client.orders == []
    assert STRATEGY_KEY_STOPPED in _blocked(logs)
    # Not stopped, the same proposal is copied: the stop is what refused it.
    copied = _Client()
    unstopped, _ = _mirror(
        tmp_path / "copied",
        client=copied,
        state=_state(passing=("momentum_breakout:1d",)),
        paper_trades=_PaperLedger(("momentum_breakout",)),
    )
    assert _run(unstopped, _proposal("AAPL", strategy="momentum_breakout")) is not None
    assert len(copied.orders) == 1
