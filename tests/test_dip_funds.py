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
    assert dip_funds.OUTSIDE_US == ("EFA", "EEM") and dip_funds.US_NEEDED == 2
    assert dip_funds.FILL == SAME_CLOSE == "same_close" and dip_funds.SLIPPAGE_BPS == (5.0, 10.0, 20.0)


def test_the_pass_line_needs_both_funds_outside_the_us_and_two_us_funds() -> None:
    every = dict.fromkeys(dip_funds.FUNDS, True)
    assert dip_funds.passes(every)
    assert not dip_funds.passes(every | {"EEM": False})  # five of six, but not both outside the US
    assert dip_funds.passes(every | {"QQQ": False, "IWM": False})  # four: both outside, two US
    assert not dip_funds.passes(every | {"QQQ": False, "IWM": False, "DIA": False})


def test_each_fund_is_candidate_eights_close_filled_run() -> None:
    daily = _histories()
    shown = dip_funds.study(daily, now=NOW, include_held_back=True)
    for fund, entry in shown["funds"].items():
        run = simulate(session_table(daily[fund]), NOW, SAME_CLOSE)
        split = max(place for place, end in enumerate(run["ends"]) if (end.year, end.month) < (2023, 12))
        for name, (first, last) in {"test": (0, split), "held_back": (split, len(run["ends"]) - 1)}.items():
            expected = spy_dip._period(run, first, last)
            expected["share_of_sessions_held"] = expected.pop("share_of_sessions_in_spy")
            assert entry[name] == expected
        assert entry["passed"] == (entry["test"]["mark"]["passed"] and entry["held_back"]["mark"]["passed"])
        slipped = simulate(session_table(daily[fund]), NOW, SAME_CLOSE, slip_bps=10.0)
        assert entry["slippage"]["10bp"]["test"]["per_risk"] == spy_dip._period(slipped, 0, split)["strategy"]["per_risk"]
    marks = {fund: entry["passed"] for fund, entry in shown["funds"].items()}
    assert shown["funds_passing"] == sorted(fund for fund, passed in marks.items() if passed)
    assert shown["passed"] == dip_funds.passes(marks)


def test_the_comparison_with_spy_is_shown() -> None:
    daily = _histories(seed=90)
    spy = daily["QQQ"]  # a fund compared with itself: correlation 1, every buy on a "SPY" buy day
    shown = dip_funds.study(daily, now=NOW, spy=spy)
    assert shown["funds"]["QQQ"]["with_spy"] == {"daily_correlation": 1.0, "share_of_buys_on_spy_buy_days": 1.0}
    assert abs(shown["funds"]["EEM"]["with_spy"]["daily_correlation"]) < 0.2


def test_the_held_back_period_is_hidden_until_asked() -> None:
    hidden = dip_funds.study(_histories(seed=50), now=NOW)
    assert "passed" not in hidden and "funds_passing" not in hidden
    for entry in hidden["funds"].values():
        assert entry["held_back"] == {"hidden": True, "from": "2023-12", "to": "2026-11"}
        assert entry["test"]["to"] == "2023-11"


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
    histories = _histories(seed=70) | {"SPY": _daily(*_walk("2010-01-01", "2026-12-14", seed=99))}
    for fund, frame in histories.items():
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
    assert all("with_spy" in entry for entry in shown["funds"].values())
    capsys.readouterr()


def test_a_missing_fund_history_is_refused() -> None:
    daily = _histories(seed=80)
    daily.pop("EEM")
    with pytest.raises(KeyError):
        dip_funds.study(daily, now=NOW)
