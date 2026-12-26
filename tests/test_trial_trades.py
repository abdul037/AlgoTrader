"""The real-money trial's own trades on past prices: the harness, on made-up prices only."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.models.signal import Signal, SignalAction
from app.research import trial_trades as study
from app.research import wide_universe as wide
from tests.conftest import make_settings


def _bars(seed: int, count: int = 420, start: str = "2010-01-04") -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = 50.0 * np.exp(np.cumsum(rng.normal(0.0004, 0.016, count)))
    open_ = close * (1 + rng.normal(0, 0.006, count))
    high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.006, count)))
    low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.006, count)))
    stamps = pd.bdate_range(start, periods=count, tz="UTC") + pd.Timedelta(hours=14, minutes=30)
    return pd.DataFrame({
        "timestamp": stamps, "open": open_, "high": high, "low": low, "close": close,
        "volume": rng.integers(500_000, 2_000_000, count).astype(float), "date": stamps.date,
    })


def _signal(price: float, stop: float, target: float, **metadata) -> Signal:
    return Signal(
        symbol="AAA", strategy_name="t", action=SignalAction.BUY, rationale="t", confidence=0.6,
        price=price, stop_loss=stop, take_profit=target, metadata=metadata,
    )


@pytest.mark.parametrize("seed", [1, 2, 4])
def test_skipping_impossible_bars_loses_no_signal(tmp_path, seed) -> None:
    data, settings = _bars(seed), make_settings(tmp_path)
    fast = study.signals_for(data, 250, settings, symbol="AAA")
    strategies = {key: wide.strategy_for(key, settings) for key in study.KEYS}
    for strategy in strategies.values():
        strategy._paper_weak_signal_enabled = True
        strategy._paper_weak_signal_min_reward_to_risk = 1.0
    slow, errors = wide.signals_for(data, 250, strategies, symbol="AAA")
    assert not errors and any(slow.values())
    for key in study.KEYS:
        assert fast[key].keys() == slow[key].keys()
        assert all(fast[key][i].stop_loss == slow[key][i].stop_loss for i in slow[key])
    assert any(study.is_weak(s) for key in study.KEYS for s in fast[key].values())


def test_weak_signals_are_left_out_of_candidate_5s_reading(tmp_path) -> None:
    data, settings = _bars(3, 700), make_settings(tmp_path)
    spy = _bars(9, 700).set_index("date")
    out = study.run_stock(data, wide.TEST, symbol="AAA", settings=settings, spy=spy)
    strategies = {key: wide.strategy_for(key, settings) for key in study.KEYS}
    known = wide.run_keys(data, wide.TEST, symbol="AAA", strategies=strategies)["trades"]
    for key in study.KEYS:  # candidate 5 also let a sell signal close a trade; neither key's does here
        assert out["candidate_5"][key][:1] == [row["r"] for row in known[key]][:1]
    assert out["signals"] >= out["kept"] and sum(out["refused"].values()) >= out["signals"] - out["kept"]
    assert len(out["trial"]) <= len(out["without_copy_rules"])


def _flat(rows: list[tuple[float, float, float, float]]) -> pd.DataFrame:
    stamps = pd.bdate_range("2010-01-04", periods=len(rows), tz="UTC") + pd.Timedelta(hours=14, minutes=30)
    frame = pd.DataFrame(rows, columns=["open", "high", "low", "close"])
    return frame.assign(timestamp=stamps, date=stamps.date, volume=1e6)


def test_a_result_is_the_move_over_the_stop_less_the_quoted_costs() -> None:
    # Signal at 100 (stop 95, target 110); bought Tuesday at 100, sold at the target on Friday.
    data = _flat([(100, 100, 100, 100)] * 4 + [(100, 111, 99, 108)] + [(108, 108, 108, 108)] * 2)
    data.loc[4, "high"] = 111.0
    spy = _flat([(200, 200, 200, 200)] * 4 + [(200, 210, 200, 210)] + [(210, 210, 210, 210)] * 2).set_index("date")
    longs = {0: ("momentum_breakout", _signal(100.0, 95.0, 110.0, source="supervised_weak_valid"))}
    (trade,) = study.trades_of(data, 0, longs, symbol="AAA", spy=spy)
    assert trade["reason"] == "take_profit" and trade["weak"] and trade["stop_pct"] == pytest.approx(5.0)
    assert trade["gross_r"] == pytest.approx(2.0)
    assert trade["r"] == pytest.approx(2.0 - 0.0033 / 0.05)
    assert trade["r_2x"] == pytest.approx(2.0 - 0.0033 / 0.05 - 3 * 0.00029 / 0.05)
    assert trade["spy_r"] == pytest.approx(0.05 / 0.05)
    assert trade["excess_r"] < trade["r"]  # the stock itself rose


def test_a_gap_through_the_stop_costs_more_than_one_r() -> None:
    data = _flat([(100, 100, 100, 100)] * 3 + [(80, 82, 79, 81)] + [(81, 81, 81, 81)] * 2)
    longs = {0: ("momentum_breakout", _signal(100.0, 95.0, 110.0))}
    (trade,) = study.trades_of(data, 0, longs, symbol="AAA", spy=data.set_index("date"))
    assert trade["gross_r"] == pytest.approx(-4.0) and trade["sessions"] == 2.0


def test_the_copys_own_rules_refuse(monkeypatch) -> None:
    calm = {"timeframe": "1d", "return_20d_pct": 5.0, "rsi_14": 55.0, "new_high_252_recent": False}
    monkeypatch.setattr(study, "entry_extension", lambda shown, timeframe: calm)
    allowed = {"relative_volume_too_low"}
    assert study.refusals(_signal(100, 95, 110), None, allowed) == []
    assert study.refusals(_signal(100, 91, 110), None, allowed) == ["stop_too_far"]
    weak = {"source": "supervised_weak_valid", "weak_signal_reasons": ["relative_volume_too_low"]}
    assert study.refusals(_signal(100, 95, 110, **weak), None, allowed) == []
    assert study.refusals(_signal(100, 95, 110, **{**weak, "weak_signal_reasons": ["other"]}), None, allowed)
    calm["rsi_14"] = 70.0
    assert study.refusals(_signal(100, 95, 110), None, allowed) == ["etoro_live_extended_rsi"]


def test_one_position_a_stock_and_the_inside_bar_first() -> None:
    first, second = _signal(100, 95, 110), _signal(100, 96, 105)
    longs = study._longs({study.KEYS[0]: {5: first}, study.KEYS[1]: {5: second, 7: second}})
    assert longs == {5: (study.KEYS[0], first), 7: (study.KEYS[1], second)}


def _trade(quarter: int, r: float, excess: float) -> dict:
    return {
        "symbol": "AAA", "key": study.KEYS[0], "weak": False, "quarter": f"{2006 + quarter // 4}Q{quarter % 4 + 1}",
        "sessions": 5, "stop_pct": 4.0, "gross_r": r, "r": r, "r_2x": r, "excess_r": excess, "spy_r": 0.0,
    }


@pytest.mark.parametrize(
    ("r", "excess", "count", "passed"),
    [(0.05, 0.05, 240, True), (0.02, 0.05, 240, False), (0.05, -0.01, 240, False), (0.05, 0.05, 160, False)],
)
def test_the_mark(r, excess, count, passed) -> None:
    trades = [_trade(i % 24, r, excess + (0.01 if i % 2 else -0.01)) for i in range(count)]
    assert study.mark(study.figures(trades), wide.TEST)["passed"] is passed


def test_a_lead_within_the_noise_is_no_pass() -> None:
    trades = [_trade(i % 24, 0.5, 0.05 + (2.0 if i % 24 < 12 else -2.0)) for i in range(240)]
    assert not study.mark(study.figures(trades), wide.TEST)["lead_over_the_stock_clear_of_zero"]
    assert study.mark({"trades": 0}, wide.TEST) == {"passed": False}
    held = study.figures([_trade(i, 0.01, 0.01) for i in range(8)])
    assert study.mark(held, wide.HELD_BACK)["passed"]


def test_nothing_the_bot_runs_imports_it() -> None:
    app = Path(__file__).resolve().parents[1] / "app"
    users = {path.name for path in app.rglob("*.py") if "trial_trades" in path.read_text()}
    assert users <= {"trial_trades.py"}
