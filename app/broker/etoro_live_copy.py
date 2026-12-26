"""The operator's own real money in the eToro copy (operator correction, 2026-12-26).

AlgoBot's $10,000 on eToro is a virtual balance. The real money is the operator's $1,000 copy, which
eToro sizes at about a tenth of every AlgoBot trade. Every message about real money states the
operator's share, and AlgoBot's figures are named as virtual. Wording only; nothing trades on it.
"""

from __future__ import annotations

import math
from typing import Any

# Put in: $1,000 since 2026-11-04 ($500 before).
COPY_INVESTED_USD = 1_000.0
# The copy's value over AlgoBot's, both read from eToro on 2026-12-26. It moves only when money is
# added or taken out, so an amount from it is "about".
COPY_SHARE = 0.0994
REAL_MONEY = "REAL MONEY (eToro):"


def yours(algobot_usd: Any) -> float | None:
    """The operator's share of an AlgoBot amount."""

    try:
        amount = float(algobot_usd)
    except (TypeError, ValueError):
        return None
    return amount * COPY_SHARE if math.isfinite(amount) else None


def about(algobot_usd: Any, *, sign: bool = False) -> str:
    """"about $98", "about -$4.90"; "not known" without a figure."""

    share = yours(algobot_usd)
    if share is None:
        return "not known"
    digits = 0 if abs(share) >= 20 else 2
    mark = "-" if share < 0 else "+" if sign else ""
    return f"about {mark}${abs(share):,.{digits}f}"


def result_line(card: Any) -> str:
    """" Your share: about -$4.90." for a closed trade's card, else ""."""

    pnl = card.get("pnl_usd") if isinstance(card, dict) else None
    return "" if yours(pnl) is None else f" Your share: {about(pnl, sign=True)}, before fees."


def entry_line(notional_usd: Any, entry: Any, stop: Any, target: Any) -> str:
    """The operator's size, and what they lose at the stop and gain at the target."""

    text = f"Your share: {about(notional_usd)} of stock"
    try:
        size, price = float(notional_usd), float(entry)
        loss, gain = size * (float(stop) / price - 1.0), size * (float(target) / price - 1.0)
    except (TypeError, ValueError, ZeroDivisionError):
        return text + "."
    return text + f"; {about(loss, sign=True)} at its stop, {about(gain, sign=True)} at its target."
