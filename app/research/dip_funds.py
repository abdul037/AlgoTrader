"""Candidate 8's dip rule filled at the dip day's close, on six other index funds (roadmap
stage 3, candidate 9) -- RESEARCH ONLY.

Fixed in OPS_LOG on 2026-12-15 before any run, and implemented exactly:

* funds: ``FUNDS``, each from its first bar, each with its own ``START_VALUE`` account;
* rule: ``spy_dip``'s, unchanged, filled at the signal's own close (``spy_dip.SAME_CLOSE``),
  through ``spy_dip.simulate``; data checks, costs and periods as candidate 8's
  (``spy_dip.session_table``, ``spy_dip.check_session_dates`` inside ``simulate``,
  ``fund_trend.check_current``);
* beside each fund's rule, the same fund bought at the rule's first fill and held;
* pass mark per fund, candidate 2's three parts (``spy_dip._period``, which is
  ``fund_trend._period``) against that fund held, in both periods; the candidate passes if at
  least ``NEEDED`` of the six funds meet it in both.

It decides nothing, touches no database and is read by no gate, verdict or trading rule.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pandas as pd

from app.research import fund_trend, spy_dip
from app.research.fund_trend import HELD_BACK_FROM

FUNDS = ("QQQ", "IWM", "DIA", "MDY", "EFA", "EEM")
NEEDED = 4
FILL = spy_dip.SAME_CLOSE


def study(daily: dict[str, pd.DataFrame], *, now: datetime, include_held_back: bool = False) -> dict[str, Any]:
    """Every fund's figures. The held-back period's are computed either way but returned only
    with ``include_held_back``."""

    result: dict[str, Any] = {
        "computed_at": now.isoformat(),
        "research_only": True,
        "fill": FILL,
        "needed": NEEDED,
        "rule": {
            "rsi_sessions": spy_dip.RSI_SESSIONS, "rsi_below": spy_dip.RSI_BELOW,
            "trend_sessions": spy_dip.TREND_SESSIONS, "exit_sessions": spy_dip.EXIT_SESSIONS,
            "held_back_from": f"{HELD_BACK_FROM[0]}-{HELD_BACK_FROM[1]:02d}",
        },
        "funds": {},
    }
    passing = 0
    for fund in FUNDS:
        table = spy_dip.session_table(daily[fund])
        fund_trend.check_current({fund: daily[fund]}, table, now, (fund,))
        run = spy_dip.simulate(table, now, FILL)
        last = len(run["ends"]) - 1
        before = [place for place, end in enumerate(run["ends"]) if (end.year, end.month) < HELD_BACK_FROM]
        split = before[-1] if before else 0
        if split < 36 or last <= split:
            raise ValueError(f"{fund}: history too short for a test period and a held-back one")
        entry: dict[str, Any] = {
            "data": {
                "first": str(table.index[0].date()), "last": str(table.index[-1].date()), "sessions": len(table),
                "stale_opens": len(table.attrs["stale_opens"]),
            },
            "first_month_end": run["ends"][0].strftime("%Y-%m-%d"),
            "test": spy_dip._period(run, 0, split),
        }
        held_back = spy_dip._period(run, split, last)
        if include_held_back:
            entry["held_back"] = held_back
            entry["passed"] = bool(entry["test"]["mark"]["passed"] and held_back["mark"]["passed"])
            passing += entry["passed"]
        else:
            entry["held_back"] = {"hidden": True, "from": held_back["from"], "to": held_back["to"]}
        result["funds"][fund] = entry
    result["test_marks_met"] = sum(entry["test"]["mark"]["passed"] for entry in result["funds"].values())
    if include_held_back:
        result["funds_passing"] = passing
        result["passed"] = passing >= NEEDED
    return result


__all__ = ["FILL", "FUNDS", "NEEDED", "study"]
