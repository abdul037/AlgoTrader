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
  ``fund_trend._period``) against that fund held, in both periods; the candidate passes if
  both funds outside the US (``OUTSIDE_US``) and at least ``US_NEEDED`` of the four US funds
  meet it in both (amended before any run after the review of 12-15: the US funds move with
  SPY, whose result was already seen, so they are not four fresh tests);
* shown with no mark: each fund's daily correlation with SPY, the share of its buys made on a
  day the rule also bought SPY, and its figures with every fill moved against it by
  ``SLIPPAGE_BPS``.

It decides nothing, touches no database and is read by no gate, verdict or trading rule.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pandas as pd

from app.research import fund_trend, spy_dip
from app.research.fund_trend import HELD_BACK_FROM

FUNDS = ("QQQ", "IWM", "DIA", "MDY", "EFA", "EEM")
OUTSIDE_US = ("EFA", "EEM")
US_NEEDED = 2
FILL = spy_dip.SAME_CLOSE
SLIPPAGE_BPS = (5.0, 10.0, 20.0)


def _rename(period: dict[str, Any]) -> dict[str, Any]:
    period["share_of_sessions_held"] = period.pop("share_of_sessions_in_spy")
    return period


def _slipped(table: pd.DataFrame, now: datetime, split: int, last: int, held_back: bool) -> dict[str, Any]:
    out = {}
    for bps in SLIPPAGE_BPS:
        run = spy_dip.simulate(table, now, FILL, slip_bps=bps)
        periods = {"test": (0, split)} | ({"held_back": (split, last)} if held_back else {})
        out[f"{bps:g}bp"] = {
            name: {
                "per_risk": spy_dip._period(run, first, end)["strategy"]["per_risk"],
                "yearly_pct": spy_dip._period(run, first, end)["strategy"]["yearly_pct"],
            }
            for name, (first, end) in periods.items()
        }
    return out


def passes(marks: dict[str, bool]) -> bool:
    """Both funds outside the US and at least ``US_NEEDED`` of the US ones."""

    us = [fund for fund in FUNDS if fund not in OUTSIDE_US]
    return all(marks[fund] for fund in OUTSIDE_US) and sum(marks[fund] for fund in us) >= US_NEEDED


def study(
    daily: dict[str, pd.DataFrame], *, now: datetime, include_held_back: bool = False, spy: pd.DataFrame | None = None
) -> dict[str, Any]:
    """Every fund's figures. The held-back period's are computed either way but returned only
    with ``include_held_back``. ``spy``, SPY's history, adds the shown comparison with SPY."""

    result: dict[str, Any] = {
        "computed_at": now.isoformat(),
        "research_only": True,
        "fill": FILL,
        "outside_us": list(OUTSIDE_US),
        "us_needed": US_NEEDED,
        "rule": {
            "rsi_sessions": spy_dip.RSI_SESSIONS, "rsi_below": spy_dip.RSI_BELOW,
            "trend_sessions": spy_dip.TREND_SESSIONS, "exit_sessions": spy_dip.EXIT_SESSIONS,
            "held_back_from": f"{HELD_BACK_FROM[0]}-{HELD_BACK_FROM[1]:02d}",
        },
        "funds": {},
    }
    spy_table = spy_buys = None
    if spy is not None:
        spy_table = spy_dip.session_table(spy)
        spy_buys = {fill[0] for fill in spy_dip.simulate(spy_table, now, FILL)["trades"] if fill[1] == "buy"}
    marks: dict[str, bool] = {}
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
            "test": _rename(spy_dip._period(run, 0, split)),
        }
        held_back = _rename(spy_dip._period(run, split, last))
        if include_held_back:
            entry["held_back"] = held_back
            entry["passed"] = bool(entry["test"]["mark"]["passed"] and held_back["mark"]["passed"])
            marks[fund] = entry["passed"]
        else:
            entry["held_back"] = {"hidden": True, "from": held_back["from"], "to": held_back["to"]}
        entry["data"]["stale_closes"] = table.attrs["stale_closes"]
        entry["data"]["one_day_jumps_undone"] = table.attrs["one_day_jumps_undone"]
        entry["slippage"] = _slipped(table, now, split, last, include_held_back)
        if spy_table is not None:
            through = run["ends"][-1]
            both = pd.concat([table["close"], spy_table["close"]], axis=1, join="inner").loc[:through].pct_change()
            buys = [fill[0] for fill in run["trades"] if fill[1] == "buy"]
            entry["with_spy"] = {
                "daily_correlation": round(float(both.iloc[:, 0].corr(both.iloc[:, 1])), 3),
                "share_of_buys_on_spy_buy_days": round(sum(day in spy_buys for day in buys) / len(buys), 3) if buys else None,
            }
        result["funds"][fund] = entry
    result["test_marks_met"] = sorted(fund for fund, entry in result["funds"].items() if entry["test"]["mark"]["passed"])
    if include_held_back:
        result["funds_passing"] = sorted(fund for fund, passed in marks.items() if passed)
        result["passed"] = passes(marks)
    return result


__all__ = ["FILL", "FUNDS", "OUTSIDE_US", "SLIPPAGE_BPS", "US_NEEDED", "passes", "study"]
