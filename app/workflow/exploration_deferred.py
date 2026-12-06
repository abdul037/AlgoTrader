"""Paper exploration entries a scan found too late in its cadence tick (2026-11-13).

The exploration lane stands aside within ``PROPOSAL_SECONDS`` of the tick's scan stop
(``exploration_lane_cadence_budget_spent``), so its reads and one proposal never push the tick
past the scheduler's cap. A scan that uses its whole budget therefore leaves the lane no time at
all: by 16:53 UTC on 11-13, 4 of the 5 refused candidates were refused that way, and the lane's
three proposals since 11-11 all came from short scans.

Such a candidate is kept here (in memory, this process only) and offered again at the start of
the next cadence tick, after the pause check and before maintenance and the scans spend that
tick's budget, through the normal auto-propose loop with every gate in it: the safety check, the
lane's rules (its entries a pass, its open and daily caps, the 15:30 New York cut-off, the eToro
symbol check), the unattended checks and the execution checks all run again on that pass's own
reads. Paper only, as the lane is; no cap, gate or bypass changes. A candidate older than
``MAX_AGE_SECONDS`` is dropped (the cadence job runs every 60 s); at most ``MAX_KEPT`` are kept,
the first ones a pass refused (a pass runs best-first; a newer copy of a kept key replaces it in
place); and a pass of this origin never keeps anything, so nothing is offered twice.

Review 2026-11-13: the offering pass takes only candidates its own verdicts read still makes
exploration candidates (``ExplorationLane.likely``), and the auto-propose loop then reads those
same verdicts, so a kept candidate can only become a tagged paper-only exploration entry, never
an eToro-copyable one, even if a verdict changed meanwhile. A tick whose ledger cycle is due
(maintenance's long ungated step) leaves them for the next tick, within ``MAX_AGE_SECONDS``.

Focus (operator 2026-11-22). The lane's focus signals come in clusters (5 symbols in one scan on
11-17 and on 11-20), and that week every one of them was refused for the spent budget first, so
this pass placed all the focus entries there were: 3 of 18 signals. The lane now makes up to 2
entries a pass (``paper_exploration_lane_max_per_pass``) and ``MAX_KEPT`` is 5 (was 3), so a
cluster is kept whole; before 15:30 New York the lane refuses a key outside its focus ahead of
its budget rule, so only focus candidates are kept then. An entry takes about 40 s from its
proposal to its fill (measured 36 to 41 s, 11-19 and 11-20), and this pass runs ahead of
reconciliation and the scans with no scan stop of its own, so it gets one:
no exploration entry of the pass starts later than ``ENTRY_WINDOW_SECONDS`` into the tick
(``pass_time_spent``), which bounds the pass at about 100 s; a second entry then leaves the
intraday scan (93 s of pre-work and useful scan before the scan stop) to the next tick.

Review 2026-11-22: the ledger cycle (every 15 minutes, 100 to 130 s with reconciliation, not
budgeted) could fall due while a pass of that length ran, and maintenance then ran it in the same
tick, up to about 230 s of the 240 s cap. So no entry starts within ``ENTRY_SECONDS`` of the
ledger cycle falling due: a pass that close to it leaves the candidates for the next tick (as a
tick with the cycle due always did), and the cycle's due time caps the pass's entry deadline.

Paper-only entries of the main gate (2026-11-30). The pass's other paper-only entries (an
OOS-only one, a short its own verdict admits; app/workflow/paper_only.py rule 2) stand aside
for the same spent budget (``paper_only_cadence_budget_spent``) and had no second chance: a
swing scan starts 75 to 105 s into its tick and runs 74 to 121 s, so every one of its
candidates met that refusal (2 of 2 on 11-30, one in a symbol paper did not hold; all 25
proposals since 11-16 were exploration entries, 23 of them from this pass). Such a candidate is
now kept too, in an allowance of its own (``MAX_KEPT_PAPER_ONLY``; the lane's ``MAX_KEPT`` is
untouched, so a focus cluster is still kept whole), and offered by the same pass on the same
terms: the pass takes it only while its own verdicts read still makes it paper-only
(``PaperOnlyPass.is_paper_only``; one whose verdict passes by then is eToro-eligible and is
left to the next scan), every rule of paper_only.py applies again (one paper-only proposal a
pass, the eToro account's symbols, paper's day and book, automatic only, the tag), and it
starts no later than the pass's entry deadline (``paper_only_pass_time_spent``).

Review 2026-11-30: the pass's order puts a main-gate paper-only entry ahead of the lane's, so
beside two kept focus candidates it would take the entry window of the second (and has no
entry-drift read of its own: one the market has left costs about 33 s before its refusal). So
a pass with a kept focus candidate (a focus is set and one of the lane's kept candidates is in
it) takes the lane's candidates alone, exactly as before this change; the paper-only ones of
that tick are dropped and wait for a scan to find them again. Not changed, and stated: a
paper-only entry this pass does place counts, like one a scan's own pass places, toward its
correlation group's daily entries (paper_only.py rule 4), so a focus signal in that group later
that day is refused ``exploration_lane_headroom_correlation_bucket``. That is option B's rule
as the operator set it (10-22), live again now that these entries can be placed.

A daily key is kept longer (2026-12-06). On 12-02 a kept ``ema_trend_stack`` 1d candidate (PYPL,
19:35:05 UTC) was never offered: the next tick had the ledger cycle due and stood aside (186 s),
no cadence tick ran for the 205 s after it (the scheduler runs one job at a time and the
30-minute gate refresh was due), and by 19:42:27 the candidate was 442 s old and dropped without
a log row. ``MAX_AGE_SECONDS`` is the lane's bound for its 5 to 15 minute keys, where a signal
is one bar; a daily-or-longer key's bar is the session, so it is kept ``MAX_AGE_SECONDS_DAILY``
(600 s: that path with a margin). Its price is still judged where every entry's is: the
execution check refuses an entry a fresh quote has left by more than
``execution_max_entry_drift_bps``, and this pass now reads that quote first for its main-gate
candidates too (``PaperOnlyPass(kept=True)``: ``paper_only_entry_drifted``, the lane's rule 7),
so one the market has left costs a quote read, not an entry window. A candidate dropped for its
age is now logged (``exploration_deferred_aged_out``: a log line always, and a run log when the
offering pass drops it). No cap, gate or bypass changes. Stated: a daily candidate between 300
and 600 s old now still holds its place in its allowance when a scan keeps new ones before a
pass has run (a tick that stood aside), so that scan's fourth paper-only candidate is not kept.
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import suppress
from types import SimpleNamespace
from typing import Any

logger = logging.getLogger(__name__)

MAX_AGE_SECONDS = 300.0  # an intraday key: its signal is one 5 to 15 minute bar
# A daily-or-longer key (2026-12-06): a tick that stands aside for the ledger cycle (about
# 250 s with the scan before it) and a gate refresh after it (about 205 s) are 442 s on 12-02.
MAX_AGE_SECONDS_DAILY = 600.0
MAX_KEPT = 5  # 3 until 2026-11-22: a focus cluster is 5 symbols in one scan
# The main gate's paper-only candidates (2026-11-30): the pass proposes one (``MAX_PER_PASS``);
# the others are there if a better-ranked one meets a room rule by then (they are kept before
# any symbol rule is read: on 11-30 one of the day's two was in a symbol paper held).
MAX_KEPT_PAPER_ONLY = 3
ENTRY_WINDOW_SECONDS = 60.0  # into the tick; no entry of this pass starts later
ENTRY_SECONDS = 45.0  # one entry, proposal to fill (36 to 41 s measured), with a margin
ORIGIN = "exploration_deferred"
EXPLORATION, PAPER_ONLY = "exploration", "paper_only"  # what a kept candidate was refused as
_ALLOWANCE = {EXPLORATION: MAX_KEPT, PAPER_ONLY: MAX_KEPT_PAPER_ONLY}

_LOCK = threading.Lock()
# (time.monotonic() when kept, candidate, kind), oldest first
_KEPT: list[tuple[float, Any, str]] = []


def _key(candidate: Any) -> tuple[str, str, str]:
    return (
        str(getattr(candidate, "symbol", "") or "").upper(),
        str(getattr(candidate, "strategy_name", "") or ""),
        str(getattr(candidate, "timeframe", "") or "").lower(),
    )


def max_age(candidate: Any) -> float:
    """How long ``candidate`` is kept: ``MAX_AGE_SECONDS``, or ``MAX_AGE_SECONDS_DAILY`` for a
    daily-or-longer timeframe. An unnamed timeframe gets the shorter bound."""

    from app.automation.intraday_exit import INTRADAY_TIMEFRAMES

    timeframe = _key(candidate)[2]
    if not timeframe or timeframe in INTRADAY_TIMEFRAMES:
        return MAX_AGE_SECONDS
    return MAX_AGE_SECONDS_DAILY


def _split_by_age(entries: list[tuple[float, Any, str]], now: float) -> tuple[list, list]:
    """(still fresh, aged out), each in its kept order."""

    fresh = [entry for entry in entries if now - entry[0] <= max_age(entry[1])]
    aged = [entry for entry in entries if now - entry[0] > max_age(entry[1])]
    return fresh, aged


def _aged_out(entries: list[tuple[float, Any, str]], now: float, service: Any = None) -> None:
    """Say which kept candidates were dropped for their age, never offered (2026-12-06: the one
    of 12-02 left no trace). A log line and, with a service, one run log each; never raises, and
    a failed run-log write ends the run logs (a database outage costs one timeout, not one a
    candidate)."""

    run_logs = getattr(service, "run_logs", None)
    for kept_at, candidate, kind in entries:
        symbol, strategy, timeframe = _key(candidate)
        payload = {
            "symbol": symbol,
            "strategy": strategy,
            "timeframe": timeframe,
            "kind": kind,
            "age_seconds": round(now - kept_at, 1),
            "max_age_seconds": max_age(candidate),
        }
        logger.info("exploration_deferred_aged_out %s", payload)
        if run_logs is None:
            continue
        try:
            run_logs.log("exploration_deferred_aged_out", payload)
        except Exception:  # noqa: BLE001 - a log row never breaks the tick
            run_logs = None


def keep(candidate: Any, origin: str, kind: str = EXPLORATION) -> bool:
    """Keep a candidate refused only for the tick's spent budget (whether it was): by the lane
    (``EXPLORATION``) or as another paper-only entry (``PAPER_ONLY``), each in its allowance."""

    if origin == ORIGIN or kind not in _ALLOWANCE:
        return False
    key, now = _key(candidate), time.monotonic()
    with _LOCK:
        _KEPT[:], aged = _split_by_age(_KEPT, now)
        _aged_out(aged, now)
        for index, entry in enumerate(_KEPT):
            if _key(entry[1]) == key and entry[2] == kind:
                _KEPT[index] = (now, candidate, kind)  # the newer scan's copy, in its place
                return True
        # Refused as the other kind now: it gives its place up and takes one of this kind's.
        _KEPT[:] = [entry for entry in _KEPT if _key(entry[1]) != key]
        if sum(1 for entry in _KEPT if entry[2] == kind) >= _ALLOWANCE[kind]:
            return False  # the pass's better-ranked candidates came first
        _KEPT.append((now, candidate, kind))
        return True


def kept_count() -> int:
    with _LOCK:
        return len(_KEPT)


def run_deferred_exploration(service: Any) -> int:
    """Offer the kept candidates to one auto-propose pass at the start of a tick (the proposals
    it created); never raises."""

    ledger_in = _ledger_due_in(service) if kept_count() else None
    if not kept_count() or (ledger_in is not None and ledger_in <= ENTRY_SECONDS):
        return 0  # the ledger cycle is due or nearly: they stay kept for the next tick
    with _LOCK:
        kept, _KEPT[:] = list(_KEPT), []
    now = time.monotonic()
    try:
        from app.workflow.operations import auto_propose_candidates
        from app.workflow.paper_only import PaperOnlyPass

        still, aged = _split_by_age(kept, now)
        _aged_out(aged, now, service)
        fresh = [entry[1] for entry in still]
        if not fresh:
            return 0
        started = getattr(service, "_tick_started_at", None)  # None outside a scheduled tick
        deadlines = [] if started is None else [float(started) + ENTRY_WINDOW_SECONDS]
        if ledger_in is not None:  # an entry started later would still run when the cycle is due
            deadlines.append(now + ledger_in - ENTRY_SECONDS)
        deadline = min(deadlines) if deadlines else None
        paper_only = PaperOnlyPass(
            getattr(service, "auto_trading", None), entry_deadline=deadline, kept=True
        )
        # By the pass's own verdicts read, whatever it was kept as: still an exploration
        # candidate, or still paper-only at the main gate. Never one that passes by now.
        lane = [candidate for candidate in fresh if paper_only.exploration.likely(candidate)]
        if not _focus_among(paper_only, lane):  # else the focus has the pass to itself (review)
            mine = {id(candidate) for candidate in lane}
            lane = [c for c in fresh if id(c) in mine or paper_only.is_paper_only(c)]
        fresh = lane
        if not fresh:
            return 0
        response = SimpleNamespace(candidates=fresh)
        return auto_propose_candidates(
            service, response, origin=ORIGIN, notify=True, paper_only=paper_only
        )
    except Exception as exc:  # noqa: BLE001 - a deferred entry never breaks the tick
        with suppress(Exception):
            service.run_logs.log("exploration_deferred_failed", {"error": str(exc)[:300]})
        return 0


def _focus_among(paper_only: Any, lane: list[Any]) -> bool:
    """Whether the lane has a focus and one of ``lane`` (its kept candidates) is a focus key."""

    from app.workflow.exploration import lane_focus

    exploration = paper_only.exploration
    return bool(lane) and bool(lane_focus(exploration.settings)) and any(
        exploration.focused(candidate) for candidate in lane
    )


def _ledger_due_in(service: Any) -> float | None:
    """Seconds until the tick's ledger cycle is due (<= 0: due now); None when it never runs or
    cannot be told (then they are offered now, as before)."""

    due = getattr(service, "_ledger_cycle_due", None)
    try:
        if callable(due) and due():
            return 0.0
        from app.workflow.schedule import ledger_cycle_due_in

        return ledger_cycle_due_in(service)
    except Exception:  # noqa: BLE001 - unknown: offer them now, as before
        return None
