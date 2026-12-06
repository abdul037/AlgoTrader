"""A paper-only candidate of the main gate refused only for the tick's spent budget is offered
again at the start of the next tick, through every rule of app/workflow/paper_only.py
(2026-11-30).

A swing scan starts 75 to 105 s into its cadence tick and runs 74 to 121 s, so its auto-propose
pass always ran within ``PROPOSAL_SECONDS`` of the scan stop: on 11-30 both OOS-only candidates
of the day were refused ``paper_only_cadence_budget_spent`` and neither came back, and all 25
proposals since 11-16 were exploration entries (23 of them from the next-tick pass the
exploration lane has had since 11-13). The same pass now takes these candidates too.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import app.workflow.exploration as exploration_module
import app.workflow.paper_only as paper_only_module
from app.performance.strategy_evidence import VERDICTS_KEY
from app.workflow import exploration_deferred as deferred
from app.workflow.operations import auto_propose_candidates
from app.workflow.paper_only import MAX_PER_PASS, PaperOnlyPass
from tests.test_paper_exploration_lane import (
    BYPASSED,
    EXPLORATION_TAGS,
    EXPLORE,
    _lane,
    _lane_workflow,
    _tags,
)
from tests.test_paper_only_pass import (
    BOOK,
    EXECUTED,
    FULL,
    NOW,
    TAGS,
    VERDICTS,
    _auto,
    _blockers,
    _Broker,
    _candidate,
    _Executions,
    _response,
    _row,
    _scan_candidate,
    _workflow,
)

OOS = "momentum_breakout"  # paper-only on the OOS bar alone in VERDICTS
PASSING = "inside_bar_narrow_range_breakout"  # passes both bars: eToro-eligible


@pytest.fixture(autouse=True)
def _clock_and_empty_store(monkeypatch):
    import app.risk.context as risk_context

    monkeypatch.setattr(paper_only_module, "utc_now", lambda: NOW)
    monkeypatch.setattr(risk_context, "utc_now", lambda: NOW)
    monkeypatch.setattr(exploration_module, "utc_now", lambda: NOW)  # 11:00 New York
    monkeypatch.setattr(paper_only_module, "_LOGGED", {})
    deferred._KEPT.clear()
    yield
    deferred._KEPT.clear()


def _spent(monkeypatch, spent: bool) -> None:
    monkeypatch.setattr(paper_only_module, "_budget_spent", lambda: spent)


def _paper_tags(request) -> dict:
    return {k: v for k, v in request.metadata.items() if k.startswith("paper_only")}


def _funnel(workflow) -> dict:
    return [p for e, p in workflow.run_logs.items if e == "auto_propose_funnel"][-1]


def _blocked(workflow) -> list[dict]:
    return [p for e, p in workflow.run_logs.items if e == "auto_proposal_safety_blocked"]


def test_a_late_paper_only_refusal_is_proposed_at_the_next_tick_start(
    tmp_path, monkeypatch
) -> None:
    auto, _ = _auto(tmp_path)
    workflow, proposals = _workflow(tmp_path, auto)
    _spent(monkeypatch, True)  # the swing scan used its whole budget
    response = _response(_scan_candidate("UBER", OOS, 95.0))
    assert auto_propose_candidates(workflow, response, origin="swing_scan", notify=False) == 0
    funnel = _funnel(workflow)
    assert funnel["safety_blocked:paper_only_cadence_budget_spent"] == 1
    assert funnel["paper_only_deferred_kept"] == 1 and deferred.kept_count() == 1
    assert "exploration_deferred_kept" not in funnel
    assert deferred._KEPT[0][2] == deferred.PAPER_ONLY

    _spent(monkeypatch, False)  # the next tick, before maintenance and the scans
    assert deferred.run_deferred_exploration(workflow) == 1
    (request,) = proposals.created
    assert (request.symbol, request.strategy_name) == ("UBER", OOS)
    assert _paper_tags(request) == TAGS  # still tagged: the eToro mirror refuses it
    assert request.metadata["proposal_origin"] == deferred.ORIGIN
    assert deferred.kept_count() == 0 and deferred.run_deferred_exploration(workflow) == 0


def test_the_next_tick_s_pass_keeps_every_paper_only_rule(tmp_path, monkeypatch) -> None:
    """The kept candidate meets rules 2 to 6 again: here the day's headroom is gone by then."""

    executions = _Executions(["X"] * 12)
    auto, _ = _auto(tmp_path, executions=executions)
    workflow, proposals = _workflow(tmp_path, auto)
    _spent(monkeypatch, True)
    response = _response(_scan_candidate("UBER", OOS, 95.0))
    auto_propose_candidates(workflow, response, origin="swing_scan", notify=False)
    assert deferred.kept_count() == 1
    _spent(monkeypatch, False)
    executions.rows.append(_row("X"))  # 13 today: one more would leave eToro only one
    assert deferred.run_deferred_exploration(workflow) == 0
    assert proposals.created == []
    assert _blocked(workflow)[-1] == {
        "origin": deferred.ORIGIN,
        "symbol": "UBER",
        "blockers": ["paper_only_headroom_trades_per_day"],
    }
    assert deferred.kept_count() == 0  # its own refusals are never kept again


def test_a_spent_budget_in_the_next_tick_s_pass_is_not_kept_again(tmp_path, monkeypatch) -> None:
    auto, _ = _auto(tmp_path)
    workflow, proposals = _workflow(tmp_path, auto)
    _spent(monkeypatch, True)
    response = _response(_scan_candidate("UBER", OOS, 95.0))
    auto_propose_candidates(workflow, response, origin="swing_scan", notify=False)
    assert deferred.run_deferred_exploration(workflow) == 0  # still spent: offered once only
    assert proposals.created == [] and deferred.kept_count() == 0
    assert "paper_only_deferred_kept" not in _funnel(workflow)


@pytest.mark.parametrize("now", [FULL, {"passed": False, "paper_oos_passed": False}])
def test_a_kept_candidate_never_becomes_an_etoro_copyable_entry(tmp_path, monkeypatch, now) -> None:
    """The offering pass takes only what its own verdicts read still makes paper-only: one whose
    verdict passes by then is eToro-eligible and is left to the next scan; one whose evidence
    fails by then is refused as any scan's pass would refuse it (the lane is off here)."""

    auto, state = _auto(tmp_path)
    workflow, proposals = _workflow(tmp_path, auto)
    _spent(monkeypatch, True)
    response = _response(_scan_candidate("UBER", OOS, 95.0))
    auto_propose_candidates(workflow, response, origin="swing_scan", notify=False)
    assert deferred.kept_count() == 1
    _spent(monkeypatch, False)
    state[VERDICTS_KEY] = json.dumps({"verdicts": {**VERDICTS, f"{OOS}:1d": now}})
    assert deferred.run_deferred_exploration(workflow) == 0
    assert proposals.created == [] and deferred.kept_count() == 0


def test_only_the_spent_budget_alone_keeps_a_paper_only_candidate(tmp_path) -> None:
    """Any other refusal (here the pass's own limit) is final, as before."""

    auto, _ = _auto(tmp_path)
    workflow, proposals = _workflow(tmp_path, auto)
    response = _response(
        _scan_candidate("UBER", OOS, 95.0),
        _scan_candidate("V", OOS, 90.0),
        _scan_candidate("ADP", PASSING, 80.0),
    )
    assert auto_propose_candidates(workflow, response, origin="swing_scan", notify=False) == 2
    assert [r.symbol for r in proposals.created] == ["ADP", "UBER"]
    assert _blocked(workflow)[-1]["blockers"] == ["paper_only_pass_limit"]
    assert deferred.kept_count() == 0 and "paper_only_deferred_kept" not in _funnel(workflow)


def test_the_next_tick_s_pass_makes_one_paper_only_proposal(tmp_path, monkeypatch) -> None:
    assert MAX_PER_PASS == 1 and deferred.MAX_KEPT_PAPER_ONLY == 3
    auto, _ = _auto(tmp_path)
    workflow, proposals = _workflow(tmp_path, auto)
    _spent(monkeypatch, True)
    ranked = [
        _scan_candidate(s, OOS, score)
        for s, score in (("UBER", 95.0), ("V", 90.0), ("MA", 85.0), ("ADP", 80.0))
    ]
    auto_propose_candidates(workflow, _response(*ranked), origin="swing_scan", notify=False)
    assert _funnel(workflow)["paper_only_deferred_kept"] == 3  # a pass runs best-first: not ADP
    assert [entry[1].symbol for entry in deferred._KEPT] == ["UBER", "V", "MA"]

    _spent(monkeypatch, False)
    assert deferred.run_deferred_exploration(workflow) == 1
    assert [r.symbol for r in proposals.created] == ["UBER"]
    assert [(p["origin"], p["symbol"], p["blockers"]) for p in _blocked(workflow)[-2:]] == [
        (deferred.ORIGIN, "V", ["paper_only_pass_limit"]),
        (deferred.ORIGIN, "MA", ["paper_only_pass_limit"]),
    ]
    assert deferred.kept_count() == 0


def test_a_better_ranked_candidate_paper_holds_leaves_the_proposal_to_the_next(
    tmp_path, monkeypatch
) -> None:
    """They are kept before any symbol rule is read (11-30: one of the day's two was in a symbol
    paper held), so the allowance is more than the pass's one proposal."""

    auto, _ = _auto(tmp_path, broker=_Broker(["UBER"]), **BOOK)
    workflow, proposals = _workflow(tmp_path, auto)
    _spent(monkeypatch, True)
    ranked = [_scan_candidate("UBER", OOS, 95.0), _scan_candidate("ADP", OOS, 90.0)]
    auto_propose_candidates(workflow, _response(*ranked), origin="swing_scan", notify=False)
    assert [entry[1].symbol for entry in deferred._KEPT] == ["UBER", "ADP"]
    _spent(monkeypatch, False)
    assert deferred.run_deferred_exploration(workflow) == 1
    assert [r.symbol for r in proposals.created] == ["ADP"]
    assert _blocked(workflow)[-1]["blockers"] == ["paper_only_paper_symbol_held"]


def test_paper_only_candidates_are_kept_in_an_allowance_of_their_own() -> None:
    """The lane's five places (a focus cluster) are not theirs to take, nor the other way."""

    def c(symbol):
        return SimpleNamespace(symbol=symbol, strategy_name="s", timeframe="1d")

    kept = [deferred.keep(c(s), "swing_scan", deferred.PAPER_ONLY) for s in "ABCD"]
    assert kept == [True, True, True, False]
    assert [deferred.keep(c(s), "intraday_scan") for s in "EFGHIJ"] == [True] * 5 + [False]
    assert deferred.kept_count() == deferred.MAX_KEPT + deferred.MAX_KEPT_PAPER_ONLY == 8
    assert deferred.keep(c("B"), "swing_scan", deferred.PAPER_ONLY)  # a newer copy, in its place
    assert [entry[1].symbol for entry in deferred._KEPT] == list("ABCEFGHI")
    assert not deferred.keep(c("Z"), deferred.ORIGIN, deferred.PAPER_ONLY)  # the offering pass
    assert not deferred.keep(c("Z"), "swing_scan", "something_else")
    assert deferred.kept_count() == 8


def test_a_key_refused_as_the_other_kind_moves_to_that_kind_s_allowance() -> None:
    """Review 2026-11-30: a newer copy replaced the kept one whatever its kind, so a full
    allowance could grow by one."""

    def c(symbol):
        return SimpleNamespace(symbol=symbol, strategy_name="s", timeframe="1d")

    def kinds():
        return [(entry[1].symbol, entry[2]) for entry in deferred._KEPT]

    for symbol in "ABC":
        assert deferred.keep(c(symbol), "swing_scan", deferred.PAPER_ONLY)
    assert deferred.keep(c("D"), "swing_scan")  # an exploration candidate
    assert not deferred.keep(c("D"), "swing_scan", deferred.PAPER_ONLY)  # paper-only is full
    assert kinds() == [(s, deferred.PAPER_ONLY) for s in "ABC"]  # and its lane place is given up
    assert deferred.keep(c("A"), "swing_scan")  # the other way, with room: one place, moved
    assert kinds() == [
        ("B", deferred.PAPER_ONLY),
        ("C", deferred.PAPER_ONLY),
        ("A", deferred.EXPLORATION),
    ]


def test_no_paper_only_entry_of_the_next_tick_s_pass_starts_after_its_deadline(
    tmp_path, monkeypatch
) -> None:
    clock = SimpleNamespace(now=1_000.0)
    monkeypatch.setattr(paper_only_module.time, "monotonic", lambda: clock.now)
    auto, _ = _auto(tmp_path)
    paper_pass = PaperOnlyPass(auto, entry_deadline=1_000.0 + deferred.ENTRY_WINDOW_SECONDS)
    clock.now = 1_059.9
    assert _blockers(auto, _candidate("UBER", OOS), paper_pass) == []
    clock.now = 1_060.0
    assert _blockers(auto, _candidate("UBER", OOS), paper_pass) == ["paper_only_pass_time_spent"]
    assert _blockers(auto, _candidate("ADP", PASSING), paper_pass) == []  # not a paper-only entry
    assert (
        _blockers(auto, _candidate("UBER", OOS), PaperOnlyPass(auto)) == []
    )  # a scan's pass: none


def test_one_next_tick_pass_takes_a_paper_only_and_an_exploration_candidate(
    tmp_path, monkeypatch
) -> None:
    """Both kinds kept in one tick: the pass's own order (OOS-only, then exploration), each
    under its own rules and tag."""

    auto, _ = _lane(tmp_path)
    workflow, proposals = _lane_workflow(tmp_path, auto)
    _spent(monkeypatch, True)
    response = _response(_scan_candidate("V", EXPLORE, 99.0), _scan_candidate("UBER", OOS, 90.0))
    assert auto_propose_candidates(workflow, response, origin="swing_scan", notify=False) == 0
    funnel = _funnel(workflow)
    assert funnel["paper_only_deferred_kept"] == 1 and funnel["exploration_deferred_kept"] == 1
    assert {entry[1].symbol: entry[2] for entry in deferred._KEPT} == {
        "UBER": deferred.PAPER_ONLY,
        "V": deferred.EXPLORATION,
    }

    _spent(monkeypatch, False)
    assert deferred.run_deferred_exploration(workflow) == 2
    assert [(r.symbol, r.strategy_name) for r in proposals.created] == [
        ("UBER", OOS),
        ("V", EXPLORE),
    ]
    assert _paper_tags(proposals.created[0]) == TAGS
    assert _paper_tags(proposals.created[1]) == EXPLORATION_TAGS
    assert deferred.kept_count() == 0


def test_a_kept_focus_candidate_has_the_next_tick_s_pass_to_itself(tmp_path, monkeypatch) -> None:
    """Review 2026-11-30: the pass's order puts a main-gate paper-only entry first, so beside two
    kept focus candidates it took the second one's entry window. With a focus candidate kept,
    the pass is the lane's alone, as before; without one, the paper-only candidate is offered."""

    clock = SimpleNamespace(now=1_000.0)
    monkeypatch.setattr(deferred.time, "monotonic", lambda: clock.now)
    auto, _ = _auto(
        tmp_path,
        paper_exploration_lane_enabled=True,
        paper_exploration_lane_focus=[f"{EXPLORE}:1d"],
    )
    workflow, proposals = _lane_workflow(tmp_path, auto)

    def place(*_a, **_k):  # an entry takes about 40 s from its proposal to its fill
        clock.now += 40.0
        return EXECUTED

    auto.approve_enqueue_execute = place

    def offer(*kept):
        proposals.created.clear()
        for candidate, kind in kept:
            assert deferred.keep(candidate, "swing_scan", kind)
        workflow._tick_started_at = clock.now - 5.0  # 5 s into the tick
        created = deferred.run_deferred_exploration(workflow)
        assert deferred.kept_count() == 0
        return created, [(r.symbol, r.strategy_name) for r in proposals.created]

    oos = (_scan_candidate("UBER", OOS, 99.0), deferred.PAPER_ONLY)
    focus = [(_scan_candidate(s, EXPLORE, 90.0), deferred.EXPLORATION) for s in ("V", "ADP")]
    assert offer(oos, *focus) == (2, [("V", EXPLORE), ("ADP", EXPLORE)])  # both focus entries
    assert offer(oos) == (1, [("UBER", OOS)])  # no focus candidate that tick: it is offered
    assert _paper_tags(proposals.created[0]) == TAGS


def test_the_next_tick_s_pass_refuses_a_paper_only_entry_at_its_window(
    tmp_path, monkeypatch
) -> None:
    clock = SimpleNamespace(now=1_000.0)
    monkeypatch.setattr(deferred.time, "monotonic", lambda: clock.now)
    auto, _ = _auto(tmp_path)
    workflow, proposals = _workflow(tmp_path, auto)

    def offer(elapsed):
        assert deferred.keep(_scan_candidate("UBER", OOS, 95.0), "swing_scan", deferred.PAPER_ONLY)
        workflow._tick_started_at = clock.now - elapsed
        return deferred.run_deferred_exploration(workflow)

    assert offer(deferred.ENTRY_WINDOW_SECONDS) == 0 and proposals.created == []
    assert _blocked(workflow)[-1] == {
        "origin": deferred.ORIGIN,
        "symbol": "UBER",
        "blockers": ["paper_only_pass_time_spent"],
    }
    assert offer(deferred.ENTRY_WINDOW_SECONDS - 0.1) == 1
    assert [r.symbol for r in proposals.created] == ["UBER"]


def test_a_kept_candidate_whose_evidence_fails_by_then_meets_the_lane_s_rules(
    tmp_path, monkeypatch
) -> None:
    """Kept as paper-only, an exploration candidate by the next tick's verdicts read: it is the
    lane's to admit or refuse, and tagged as the lane tags."""

    auto, state = _lane(tmp_path)
    workflow, proposals = _lane_workflow(tmp_path, auto)
    _spent(monkeypatch, True)
    response = _response(_scan_candidate("UBER", OOS, 95.0))
    auto_propose_candidates(workflow, response, origin="swing_scan", notify=False)
    assert deferred._KEPT[0][2] == deferred.PAPER_ONLY
    _spent(monkeypatch, False)
    failing = {"passed": False, "paper_oos_passed": False}
    state[VERDICTS_KEY] = json.dumps({"verdicts": {**VERDICTS, f"{OOS}:1d": failing}})
    assert deferred.run_deferred_exploration(workflow) == 1
    (request,) = proposals.created
    assert _tags(request) == {**EXPLORATION_TAGS, BYPASSED: ["strategy_lacks_oos_evidence"]}


# --- a daily key is kept longer, with a fresh price read (2026-12-06) -------------------------


def _drift_reads(auto, drift):
    """Give the pass's coordinator a drift read: a number, None, an exception or a
    ``{symbol: bps}`` map (a symbol it does not name has not moved)."""

    from tests.test_workflow_service import FakeLogs

    seen: list[str] = []

    def read(candidate):
        seen.append(candidate.symbol)
        value = drift.get(candidate.symbol, 0.0) if isinstance(drift, dict) else drift
        if isinstance(value, Exception):
            raise value
        return value

    auto.execution.planned_entry_drift_bps = read
    auto.logs = FakeLogs()
    return seen


def _clock(monkeypatch, start=1_000.0):
    clock = SimpleNamespace(now=start)
    monkeypatch.setattr(deferred.time, "monotonic", lambda: clock.now)
    return clock


@pytest.mark.parametrize(
    "timeframe, seconds",
    [
        ("5m", deferred.MAX_AGE_SECONDS),
        ("15m", deferred.MAX_AGE_SECONDS),
        ("1h", deferred.MAX_AGE_SECONDS),
        ("", deferred.MAX_AGE_SECONDS),  # unnamed: the shorter bound
        ("1d", deferred.MAX_AGE_SECONDS_DAILY),
        ("1D", deferred.MAX_AGE_SECONDS_DAILY),
        ("1w", deferred.MAX_AGE_SECONDS_DAILY),
    ],
)
def test_a_daily_key_is_kept_ten_minutes_an_intraday_one_five(timeframe, seconds) -> None:
    assert (deferred.MAX_AGE_SECONDS, deferred.MAX_AGE_SECONDS_DAILY) == (300.0, 600.0)
    candidate = SimpleNamespace(symbol="AAA", strategy_name="s", timeframe=timeframe)
    assert deferred.max_age(candidate) == seconds


def test_the_path_of_12_02_now_reaches_its_pass(tmp_path, monkeypatch) -> None:
    """Kept at 19:35:05; the tick of 19:35:53 has the ledger cycle due and stands aside; no
    cadence tick until 19:42:24. At 19:42:27 the candidate is 442 s old: it was dropped unseen."""

    clock = _clock(monkeypatch)
    auto, _ = _auto(tmp_path)
    workflow, proposals = _workflow(tmp_path, auto)
    _spent(monkeypatch, True)
    response = _response(_scan_candidate("UBER", OOS, 95.0))
    assert auto_propose_candidates(workflow, response, origin="swing_scan", notify=False) == 0
    assert deferred.kept_count() == 1

    _spent(monkeypatch, False)
    clock.now += 48
    monkeypatch.setattr(workflow, "_ledger_cycle_due", lambda: True, raising=False)
    assert deferred.run_deferred_exploration(workflow) == 0 and deferred.kept_count() == 1

    clock.now += 394  # 442 s after it was kept
    monkeypatch.setattr(workflow, "_ledger_cycle_due", lambda: False, raising=False)
    assert deferred.run_deferred_exploration(workflow) == 1
    (request,) = proposals.created
    assert (request.symbol, request.strategy_name) == ("UBER", OOS)
    assert _paper_tags(request) == TAGS and request.metadata["proposal_origin"] == deferred.ORIGIN
    assert [e for e, _ in workflow.run_logs.items if e == "exploration_deferred_aged_out"] == []


def test_a_candidate_dropped_for_its_age_is_logged(tmp_path, monkeypatch) -> None:
    clock = _clock(monkeypatch)
    auto, _ = _auto(tmp_path)
    workflow, proposals = _workflow(tmp_path, auto)
    _spent(monkeypatch, True)
    response = _response(_scan_candidate("UBER", OOS, 95.0))
    auto_propose_candidates(workflow, response, origin="swing_scan", notify=False)
    _spent(monkeypatch, False)
    clock.now += deferred.MAX_AGE_SECONDS_DAILY + 1
    assert deferred.run_deferred_exploration(workflow) == 0
    assert proposals.created == [] and deferred.kept_count() == 0
    assert [p for e, p in workflow.run_logs.items if e == "exploration_deferred_aged_out"] == [
        {
            "symbol": "UBER",
            "strategy": OOS,
            "timeframe": "1d",
            "kind": deferred.PAPER_ONLY,
            "age_seconds": 601.0,
            "max_age_seconds": 600.0,
        }
    ]


def test_an_intraday_key_still_ages_out_after_five_minutes(monkeypatch) -> None:
    clock = _clock(monkeypatch)
    offered = []
    monkeypatch.setattr(
        "app.workflow.operations.auto_propose_candidates",
        lambda service, response, **kw: offered.append([c.symbol for c in response.candidates])
        or 0,
    )
    monkeypatch.setattr(exploration_module.ExplorationLane, "likely", lambda self, c: True)
    logs = []
    service = SimpleNamespace(
        run_logs=SimpleNamespace(log=lambda e, p: logs.append((e, p["symbol"]))), auto_trading=None
    )
    deferred.keep(SimpleNamespace(symbol="FAST", strategy_name="s", timeframe="5m"), "intraday_scan")
    deferred.keep(SimpleNamespace(symbol="SLOW", strategy_name="s", timeframe="1d"), "swing_scan")
    clock.now += deferred.MAX_AGE_SECONDS + 1
    deferred.run_deferred_exploration(service)
    assert offered == [["SLOW"]]
    assert logs == [("exploration_deferred_aged_out", "FAST")]


def test_a_kept_entry_the_market_has_left_is_refused_before_its_checks(
    tmp_path, monkeypatch
) -> None:
    auto, _ = _auto(tmp_path)
    seen = _drift_reads(auto, {"UBER": 150.0})
    checks: list[str] = []
    auto.candidate_blockers = lambda candidate: checks.append(candidate.symbol) or []
    workflow, proposals = _workflow(tmp_path, auto)
    _spent(monkeypatch, True)
    response = _response(_scan_candidate("UBER", OOS, 95.0), _scan_candidate("V", OOS, 90.0))
    assert auto_propose_candidates(workflow, response, origin="swing_scan", notify=False) == 0
    assert deferred.kept_count() == 2 and seen == []  # a scan's own pass reads no quote here

    _spent(monkeypatch, False)
    checks.clear()
    assert deferred.run_deferred_exploration(workflow) == 1
    (request,) = proposals.created
    assert request.symbol == "V" and seen == ["UBER", "V"]
    assert checks == ["V"]  # nothing was spent on the drifted one
    assert _funnel(workflow)["safety_blocked:paper_only_entry_drifted"] == 1
    assert auto.logs.items == [
        (
            "paper_only_entry_drifted",
            {
                "symbol": "UBER",
                "strategy": OOS,
                "timeframe": "1d",
                "drift_bps": 150.0,
                "limit_bps": 35.0,
            },
        )
    ]
    assert deferred.kept_count() == 0  # a drifted candidate is not kept for another tick


@pytest.mark.parametrize("drift", [0.0, 35.0, None, RuntimeError("quote read failed"), "n/a"])
def test_a_kept_entry_within_the_limit_or_unreadable_goes_on_as_before(
    tmp_path, monkeypatch, drift
) -> None:
    auto, _ = _auto(tmp_path)
    seen = _drift_reads(auto, drift)
    workflow, proposals = _workflow(tmp_path, auto)
    _spent(monkeypatch, True)
    response = _response(_scan_candidate("UBER", OOS, 95.0))
    auto_propose_candidates(workflow, response, origin="swing_scan", notify=False)
    _spent(monkeypatch, False)
    assert deferred.run_deferred_exploration(workflow) == 1  # the execution check still decides
    assert [r.symbol for r in proposals.created] == ["UBER"] and seen == ["UBER"]
    assert auto.logs.items == []


def test_only_the_next_tick_pass_reads_a_quote_and_at_most_three(tmp_path) -> None:
    auto, _ = _auto(tmp_path)
    seen = _drift_reads(auto, 150.0)
    candidate = _candidate("UBER", OOS)
    assert _blockers(auto, candidate, PaperOnlyPass(auto)) == [] and seen == []
    kept = PaperOnlyPass(auto, kept=True)
    drifted = ["paper_only_entry_drifted"]
    for symbol in ("UBER", "V", "MA"):
        assert _blockers(auto, _candidate(symbol, OOS), kept) == drifted
    assert seen == ["UBER", "V", "MA"] and kept.drift_reads == paper_only_module.MAX_DRIFT_READS
    # A fourth is left to the execution check, which judges every proposal on its own quote.
    assert _blockers(auto, _candidate("ADBE", OOS), kept) == [] and len(seen) == 3


def test_a_failed_log_write_for_an_aged_out_candidate_is_tried_once(monkeypatch) -> None:
    clock = _clock(monkeypatch)
    writes = []

    def log(event, payload):
        writes.append(payload["symbol"])
        raise RuntimeError("database unavailable")

    for symbol in ("AAA", "BBB", "CCC"):
        deferred.keep(SimpleNamespace(symbol=symbol, strategy_name="s", timeframe="5m"), "swing")
    clock.now += deferred.MAX_AGE_SECONDS + 1
    service = SimpleNamespace(run_logs=SimpleNamespace(log=log), auto_trading=None)
    assert deferred.run_deferred_exploration(service) == 0
    assert writes == ["AAA"] and deferred.kept_count() == 0
