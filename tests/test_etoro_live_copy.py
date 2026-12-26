"""Real-money messages state the operator's own share, never AlgoBot's virtual dollars."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.broker.etoro_live_copy import about, entry_line, result_line, yours

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("algobot", "text"),
    [(980.0, "about $97"), (-49.3, "about -$4.90"), (0, "about $0.00"), (None, "not known"),
     ("x", "not known"), (float("nan"), "not known")],
)
def test_the_operators_share(algobot, text) -> None:
    assert about(algobot) == text


def test_a_gain_carries_its_sign_and_a_close_its_result() -> None:
    assert about(100.0, sign=True) == "about +$9.94"
    assert result_line({"pnl_usd": -49.3}) == " Your share: about -$4.90, before fees."
    assert result_line({"pnl_usd": None}) == "" == result_line(None)
    assert yours(1_000) == pytest.approx(99.4)


def test_an_entry_states_the_size_the_loss_and_the_gain() -> None:
    text = entry_line(980.0, 100.0, 95.0, 109.0)
    assert text == "Your share: about $97 of stock; about -$4.87 at its stop, about +$8.77 at its target."
    assert entry_line(980.0, None, 95.0, 109.0) == "Your share: about $97 of stock."


def test_no_real_money_message_quotes_algobots_dollars() -> None:
    # The operator took AlgoBot's figures for their own twice (2026-11-01 and 2026-12-26).
    for path in (ROOT / "app" / "broker").glob("etoro_live_*.py"):
        if path.name in {"etoro_live_test_order.py", "etoro_live_overnight_alert.py"}:
            continue  # the test order is retired; the alert quotes prices
        for call in re.findall(r"_notify\((.*?)\n\s*\)\n", path.read_text(), flags=re.S):
            assert "$" not in call, (path.name, call[:120])
