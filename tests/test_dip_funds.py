"""Candidate 8's dip rule filled at the close on six index funds (roadmap stage 3, candidate 9;
app/research/dip_funds.py). Research only: the rule is pinned as written into OPS_LOG on
2026-12-15 before any run, and each fund's figures are candidate 8's code, unchanged."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from app.research import dip_funds, spy_dip
from app.research.spy_dip import SAME_CLOSE, session_table, simulate
from tests.test_spy_dip import _daily, _walk

NOW = datetime(2026, 12, 15, 18, 0, tzinfo=UTC)


def _histories(seed: int = 40) -> dict:
    return {fund: _daily(*_walk("2010-01-01", "2026-12-14", seed=seed + i)) for i, fund in enumerate(dip_funds.FUNDS)}


def test_the_rule_is_the_one_written_down_before_the_run() -> None:
    assert dip_funds.FUNDS == ("QQQ", "IWM", "DIA", "MDY", "EFA", "EEM")
    assert dip_funds.NEEDED == 4 and dip_funds.FILL == SAME_CLOSE == "same_close"


def test_each_fund_is_candidate_eights_close_filled_run() -> None:
    daily = _histories()
    shown = dip_funds.study(daily, now=NOW, include_held_back=True)
    for fund, entry in shown["funds"].items():
        run = simulate(session_table(daily[fund]), NOW, SAME_CLOSE)
        split = max(place for place, end in enumerate(run["ends"]) if (end.year, end.month) < (2023, 12))
        assert entry["test"] == spy_dip._period(run, 0, split)
        assert entry["held_back"] == spy_dip._period(run, split, len(run["ends"]) - 1)
        assert entry["passed"] == (entry["test"]["mark"]["passed"] and entry["held_back"]["mark"]["passed"])
    assert shown["funds_passing"] == sum(entry["passed"] for entry in shown["funds"].values())
    assert shown["passed"] == (shown["funds_passing"] >= 4)


def test_the_held_back_period_is_hidden_until_asked() -> None:
    hidden = dip_funds.study(_histories(seed=50), now=NOW)
    assert "passed" not in hidden and "funds_passing" not in hidden
    for entry in hidden["funds"].values():
        assert entry["held_back"] == {"hidden": True, "from": "2023-12", "to": "2026-11"}
        assert entry["test"]["to"] == "2023-11"


def test_four_of_six_is_the_line(monkeypatch) -> None:
    daily = _histories(seed=60)
    shown = dip_funds.study(daily, now=NOW, include_held_back=True)
    monkeypatch.setattr(dip_funds, "NEEDED", shown["funds_passing"])
    assert dip_funds.study(daily, now=NOW, include_held_back=True)["passed"]
    monkeypatch.setattr(dip_funds, "NEEDED", shown["funds_passing"] + 1)
    assert not dip_funds.study(daily, now=NOW, include_held_back=True)["passed"]


def test_the_runner_holds_each_step_to_once_and_in_order(monkeypatch, tmp_path, capsys) -> None:
    import importlib.util
    import sys
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / "research_dip_funds.py"
    spec = importlib.util.spec_from_file_location("research_dip_funds_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    clock = {"now": NOW}
    monkeypatch.setattr(module, "datetime", type("Clock", (datetime,), {"now": classmethod(lambda cls, tz=None: clock["now"])}))
    log = tmp_path / "OPS_LOG.md"
    log.write_text("nothing\n")
    monkeypatch.setattr(module, "LOG", log)
    monkeypatch.setattr(module, "code_state", lambda: {"commit": "abc", "clean": True})
    monkeypatch.setattr(module, "same_study_code", lambda commit: commit == "abc")
    manifest = {}
    for fund, frame in _histories(seed=70).items():
        frame.to_csv(tmp_path / f"{fund}.csv", index=False)
        manifest[fund] = {"sha256": module._sha(tmp_path / f"{fund}.csv")}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))

    def run(step: str) -> int:
        monkeypatch.setattr(sys, "argv", ["research_dip_funds.py", step, "--dir", str(tmp_path)])
        return module.main()

    assert run("test") == 9
    log.write_text(f"manifest {module._sha(tmp_path / 'manifest.json')}\n")
    assert run("held-back") == 2
    assert run("test") == 0 and run("test") == 4 and run("fetch") == 6
    log.write_text(log.read_text() + f"report {module._sha(tmp_path / 'report_test.json')}\n")
    clock["now"] = NOW.replace(year=2027, month=2)
    assert run("held-back") == 0 and run("held-back") == 7
    shown = json.loads((tmp_path / "report_held_back.json").read_text())
    assert all(entry["held_back"]["to"] == "2026-11" for entry in shown["funds"].values())
    capsys.readouterr()


def test_a_missing_fund_history_is_refused() -> None:
    daily = _histories(seed=80)
    daily.pop("EEM")
    with pytest.raises(KeyError):
        dip_funds.study(daily, now=NOW)
