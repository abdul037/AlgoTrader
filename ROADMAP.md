# AlgoTrader — Roadmap & Build Log

**Durable, version-controlled record of what has been built, what is in flight, and
what remains.** This file lives on `main`, so it survives any ephemeral session and
is readable by anyone (the operator, a future Claude session, the review bots).

> Update protocol: whenever a change is merged to `main`, add a line to **Shipped**
> and adjust **In flight** / **Backlog**. Keep entries short; the full detail lives
> in the git commit and its Pull Request.

---

## Non-negotiable constraints (never violate)

These are permanent guardrails, not goals:

- **PAPER ONLY.** `ENABLE_REAL_TRADING` stays `false`; `EXECUTION_MODE` stays `paper`.
- **Never weaken a hard risk gate** without explicit operator sign-off: spread cap,
  reward:risk, valid bracket (stop + target), relative-volume / liquidity floors,
  regular-hours, blacklist, score threshold.
- **Never commit credentials** (Alpaca / OpenAI / Anthropic keys, tokens).
- **Observe-by-default:** consequential new behaviour ships behind a flag that
  defaults OFF in code; the operator opts in via env.

---

## The plan from 2026-12-06

Operator, 2026-12-06: "work on the algobot - give me the roadmap for the plan". This section is
the plan as given to the operator that day. The status sections below it are history (September):
since then the bot runs an eToro real-money mirror beside paper, and the day-by-day record is
`OPS_LOG.md`.

**Where things stood (figures from `/scorecard/data`, 2026-12-06 18:49 UTC):**

- The machinery works: scans, the evidence gate, the paper lanes, the next-tick pass, the eToro
  mirror and its guards. No halt and no restart since the 11-30 deploy.
- No strategy shows a measurable edge after costs. 48 `strategy:timeframe` keys, none passes.
  - 5m, 10m, 15m: 29 keys; every one with 40+ out-of-sample trades is below zero (best
    `vwap_reclaim:15m`, -0.073R over 712 trades).
  - 1d: 19 keys, 13 with 40+ out-of-sample trades, 4 above zero, none at +0.05R (best
    `momentum_breakout`, +0.011R over 205). That is inside the noise: a pooled mean over about
    270 trades has a standard error near 0.06R (an estimate; per-trade deviation of 1R assumed).
    Why the daily verdicts change sides day to day: OPS_LOG 2026-12-03.
- eToro (real money): $9,777.31, of it SPY $5,745, PYPL $1,042 and $2,990 cash. No trade since
  11-18. -2.2% since 10-04 against SPY's -5.4%.
- Pace: the exploration lane closed 4 trades in 14 days; the 30 closed trades the leverage rule
  asks for would take about 15 weeks at that rate.

**So the bottleneck is the strategies, not the plumbing.** The plan is to find one that makes
money in testing, prove it on paper, and only then put real money behind it in the steps the
operator already approved.

| Stage | What | When (estimate) | What ends it |
|---|---|---|---|
| 1. Keep it running right | The market holiday and early-close calendar; the kept-candidate expiry gap of 12-02. | Week of 12-07 | Deployed and checked |
| 2. Strategy review | Every key re-tested with an error range and several fold grids, so one lucky grid cannot decide. Sorted into keep, stop, undecided. | By 12-18 | The operator decides which keys stop placing paper trades |
| 3. New candidates | 3 to 5 better-founded ideas, each against a pass mark fixed before the test and against holding SPY. | Mid-December to end of January | One passes, or none does |
| 4. Paper proof | The passing strategy trades paper until it meets the rule for the next step. | From its first trade | The rule is met |
| 5. Real money, in steps | 1x, then shorts, then leverage; each under the limits below. | See below | The operator's explicit yes at each step |

**Stage 5, the limits already approved:**

1. 1x on eToro: the key passes the evidence gate for 24 hours straight (out-of-sample
   expectancy at least +0.03R) and has 3 profitable closed paper trades. Late January at the
   earliest.
2. Shorts (step 4 of the shorts plan, approved 11-16, not built): the same qualification; at
   most $1,000, 1x, a stop above the entry, a permanent stop after a $200 loss.
3. Leverage (approved 11-10, not built): 30 or more closed exploration trades with the total
   and the mean positive after costs (provisional; confirmed with the operator before going
   live); at most 5x, at most $1,000 of the account, 0.5% risk a trade, a permanent stop after
   a $200 loss. Not before March.

**Checkpoint, end of February 2027:** if no strategy has passed stage 3 by then, the
recommendation to the operator will be to stop the search and keep the account in SPY and cash.

**Not part of this plan and unchanged:** every hard risk gate; the eToro mirror's rules; the
risk per trade (a higher one is not approved).

**Stage 1 (2026-12-06):** built with tests; see OPS_LOG 2026-12-06 for the two changes and
their deploy. One decision left with the operator from it: whether the max-hold exit should
count sessions on the exchange calendar (it would close a hold over a holiday one session
later, on eToro too).

**Stage 2 (2026-12-07 to 12-09):** the review instrument is live (`GET /scorecard/review`).
Reading of 12-09: no key positive, 30 clearly losing (25 of the minute-bar long keys and five
daily keys), 10 unclear, 8 with too few trades (OPS_LOG 2026-12-09). The decision on the five
daily losing keys goes to the operator with the 12-18 reading.

**Stage 3, first item (2026-12-10):** a test for what the practice lane already trades without
one, its four intraday short keys. Research and display only, behind
`backtest_intraday_short_research_enabled`; results in the review's `short_research` section
(OPS_LOG 2026-12-10). Readings fill in a symbol a pass; none conclusive on 12-11; the 12-12
reading is under "Stage 3 after four items" below.

**Stage 3, candidate 2 (2026-12-11): failed.** Trend-following across ten funds on the
published 10-month rule, with its test and pass mark written down before any price was seen
(OPS_LOG 2026-12-11). Test period 2006-12 to 2023-11: passed (4.54% a year against SPY's 9.28%,
worst fall -11.15% against -50.78%, return per unit of risk 0.1918 against 0.1854). The 36
months held back, 2023-12 to 2026-11: return per unit of risk 0.3642 against SPY's 0.4341, so
the mark, which needed both periods, is not met. Steadier than SPY and about half the return;
no evidence it is better.

**Stage 3, candidate 3 (2026-12-12): failed.** The drift after an earnings surprise, as an
event study on the bot's 22 stocks with Yahoo's report history (rules and mark fixed 12-11
before any figure; OPS_LOG 2026-12-12). Test period, entries 2002-04 to 2023-11: 960 events;
bought at the first close after a surprise of +5% or more and held 15 sessions they made
+0.91% against SPY's +0.43%, but -0.32% against the same stock's own average 15 sessions
(range -1.18% to +0.55%), so the mark's "whole range above zero" is not met. Held back, 126
events: +0.38% excess, range -1.44% to +2.21%. `app/strategies/pead.py` stays inert.

**Stage 3, candidate 4 (2026-12-12): failed.** The turn of the month on SPY (last session of
a month and the first three of the next; OPS_LOG 2026-12-12). Test period 1993-02 to 2023-11:
+2.18% a year against SPY's 9.88%, return per unit of risk 0.0944 against 0.2044. Held back
2023-12 to 2026-11: 1.71% a year against 18.53%, 0.0796 against 0.4341, and a larger worst
fall than SPY's. Failed in both periods.

**Stage 3 after four items (2026-12-12):** nothing has passed. The intraday short research now
covers 19 to 24 symbols a key: one key clearly losing, three unclear, none above zero with its
range. Each further idea is read on much the same years, so a pass from here is discounted.
The end-of-February checkpoint stands.

**Stage 3, candidate 5 (2026-12-14): failed.** The bot's 17 daily keys, unchanged, with the
bot's own engine and costs, on 176 outside large US stocks (rules fixed 12-12 and amended
twice after reviews, all before any run; OPS_LOG 2026-12-12 and 2026-12-14). Test period
2006 to 2023-11, 174 stocks: 8 keys made +0.03R or more a trade, but every key's trades did
worse than holding the same stock for the same days (16 of 17 by more than 3.0 standard
errors), so the gains were the stocks' rise, not timing. Held back, 2023-12 on: the same.
`overnight_drift` is clearly losing on these stocks in both periods (-0.061R, -0.046R a
trade), as on the bot's own paper record; it goes to the operator with the 12-18 decision.

**Stage 3, candidate 6 (2026-12-15): failed.** SPY held at 15% a year of volatility over its
last 21 sessions, set each month-end; A capped at 1x, B at 2x with the borrowed part paying
the overnight fee (OPS_LOG 2026-12-15). Test period 1993-04 to 2023-11: both met the mark (A
8.71% a year against SPY's 9.84%, per unit of risk 0.2244 against 0.2031, worst fall -38.4%
against -50.8%; B 9.81%, 0.2080, -40.3%). Held back 2023-12 to 2026-11: neither beat SPY's
return per unit of risk (A 0.4039, B 0.3771, SPY 0.4341). Leverage in calm months did not
pay its financing on the recent years.

**Stage 3, candidate 7 (2026-12-15): failed.** Each month the three of the nine sector funds
with the best past 12 months (OPS_LOG 2026-12-15). Test period 2000-01 to 2023-11: met the
mark by a hair (per unit of risk 0.1465 against SPY's 0.1460, worst fall -40.9% against
-50.8%) and did worse than the nine funds held in equal parts (0.1605). Held back 2023-12 to
2026-11: 18.81% a year against SPY's 18.53%, but per unit of risk 0.4283 against 0.4341 and
a larger worst fall.

**Stage 3, candidate 8 (2026-12-15): failed.** Buying SPY after a two-day RSI(2) dip in an
uptrend and selling on the bounce, filled at the next open (OPS_LOG 2026-12-15): return per
unit of risk 0.2025 against SPY's 0.2027 (1993-12 to 2023-11) and 0.3671 against 0.4341 (held
back). The same rule filled at the dip day's close, shown with no mark, beat SPY's return per
unit of risk in both periods (0.2379, 0.6075) with about a third of its return: the bounce
comes mostly overnight. Both periods are seen, so it is only a hypothesis.

**Stage 3, candidate 9 (2026-12-15): failed.** Candidate 8's rule filled at the dip day's
close, on QQQ, IWM, DIA, MDY, EFA and EEM, with a pass line amended before the run (both
funds outside the US and two of the four US funds, in both periods). Only QQQ met the mark in
both periods (its 81% fall in 2000-2002 flatters any rule that is mostly out); 10 basis
points of slippage a fill takes most of what the dips give. The SPY lead does not carry.

**Stage 3 after nine items (2026-12-15):** nothing has passed; the operator chose to keep
searching to the end of February.

**Stage 3, candidates 10 and 11 (2026-12-26): failed.** What to hold in place of SPY alone, against
the old mark and a fourth part (return above short Treasuries per unit of risk). 10, the permanent
portfolio (a quarter each in SPY, TLT, GLD and SHY): met all four parts in 2004-12 to 2023-11
(6.63% a year against SPY's 9.39%, worst fall -17.5% against -50.8%), missed one held back (worst
fall -8.31% against -7.58%). 11, USMV held: met them in 2011-11 to 2023-11, failed held back
(0.3621 per unit of risk against 0.4341). Both returned less than SPY in both periods
(OPS_LOG 2026-12-26).

**After eleven candidates (2026-12-26): none passed.** The recommendation was to stop and keep
AlgoBot in SPY and cash. **The operator, 2026-12-26: "Keep searching".** The search goes on to the
checkpoint they chose on 12-15, the end of February (Fri 2027-02-26).

**How it goes on, and why it changes.** Eleven reads of much the same index-fund years leave a pass
there worth little. From here an idea is taken up only if:

1. it can gain about 1% a trade over the market before costs. (Until 12-26 this asked for 4 or 5
   trades a week; the team dropped it, because it favours short holds, where costs win.);
2. its usual gain a trade can be several times its cost on eToro ($1 plus about 5 basis points each
   way): that leaves out most trades held for minutes in index funds;
3. it uses something not looked at yet, and is written down with its mark before any price is read.

The past-price test decides what gets practice money. (Corrected 12-26: this said the practice
trades decide the rest. Thirty trades cannot prove an edge of the size to be expected; that takes
hundreds. They show whether fills and costs are as assumed and whether something is clearly wrong,
so the past-price test carries the proof.) The rules for real money, shorts and leverage are unchanged. News mood is not
taken up: over 3,248 past trades it did not separate good trades from bad (OPS_LOG, news research).

**Whose money (operator, 12-26):** AlgoBot's $10,000 on eToro is a virtual balance. The operator's
real money is a $1,000 copy that follows it at about a tenth. Dollar limits below are AlgoBot's: divide
by ten for the operator's money ($1,000 is about $100, -$200 is about -$20).

**The goal, as put to the operator on 12-26:** find one strategy that makes money after costs and
does better than holding SPY, prove it on practice money, then use it with real money in small
steps, leverage last.

#### The plan from 2026-12-26 (the whole team's answer to "what's the next plan?")

| When | Step | Goes on only if |
|---|---|---|
| Done 12-26 | Candidate 12, and the trades of the small real-money trial: both **failed** on past prices | - |
| Until 02-26 | The operator's $1,000 copy stays as it is: about $580 SPY, $100 PYPL, $300 cash ("Leave the cash", operator 12-27) | - |
| Skipped 12-26 | Ideas 13 (insider buying) and 14 (activist stakes): both need the filings on the SEC's site, which refuses automated readers without a contact address, and the operator chose to skip that ("Can we skip this"). Not to be raised again unless they do | - |
| Sun 12-27, team meeting | Omar and Ravi: no idea is worth a test on data we hold or can read freely (the stock list leaves out failed companies; the nearest idea gets 3%). Vote: no test unless new free data with failed companies turns up; one look for it each week, reported at the Sunday meeting | such data turns up |
| **From Sun 12-27, the main aim (operator)** | **Leverage, both directions, profits taken.** Candidate 14, the S&P 500 and Nasdaq-100 within the day, **is tested and closed: no version passed the held-back years** (best: Nasdaq at 1x, +3.3% a year after costs; about 2x made +2.6% with twice the worst fall). Asked for one other idea each, Omar has none and Ravi's (month-end rebalancing, about 10%) would need 2.5 years of practice trades, so it is not tested. **Goal date kept by the operator: $1,300 by 2027-12-27.** **The $298 is decided (operator, 12-27): about $180 into SPY, about $120 kept** | an idea passes its past-price test: then practice money with leverage, and after 30 closed practice trades that are up after costs, a proposal for real money: at most 5x, about $100 of the operator's own, a stop for good at about -$20 |
| Sun 12-27, "Accept steadier" (operator; behind candidate 14 since the money may be needed within 3 years) | A second aim beside beating SPY: at least 75% of SPY's yearly return with at most half its worst fall. Nothing tested so far meets it. Candidate 13, the four-part mix on 1975 to 1992, **is closed without a test**: no usable free gold prices (OPS_LOG, 12-27) | nothing is running for this aim |
| Within a week of new stock data | ONE version of it written down and its events counted, WITHOUT looking at any result | enough events for a fair test, and at most 10% without prices (companies since delisted) |
| The week after | Rule and mark written down, reviewed, then the test. Mark: at least +0.33% a trade over the average eligible stock after costs, 3 errors above zero (Ravi 12-27: at least 16 ideas tried, not 12), and above zero in the held-back years | it passes both |
| From a pass | Practice money: shows fills, costs and faults, not an edge | orders fill at the prices the test assumed, and the approved rule of 2026-11-01: 3 closed practice trades, up in total |
| Mid-February at the earliest with holds of a month, mid-March with two (corrected the same evening: this said 01-29, which would set that rule aside) | Real money at 1x: about $100 of the operator's money a trade, two at a time, about $5 lost at a stop, permanent stop at about -$20 | the items below, and the operator's yes |
| Fri 02-26 | Checkpoint: one proven strategy, or a plain "none" and a decision on the idle cash | the operator decides |
| After a pass on past prices (added by the operator 12-29) and 30 closed practice trades, so after 02-26 with holds of a month | Leverage: at most 5x, $1,000 (AlgoBot's units), permanent stop after -$200 | up overall, and the operator's yes |

**The rule for real-money leverage and real-money shorts, since 2026-12-29 (operator: "Add the test").** All of it, for one strategy, unchanged throughout:
  1. a pass on past prices: ahead after eToro's costs by at least two standard errors, in the test years and again in the held-back years, with
     the rule and the mark written down before any price is read;
  2. at least 30 closed practice trades, ahead in total and on average after costs;
  3. the operator's yes before the first real trade.
  Limits as before: at most 5x, about $100 of the operator's money, a stop for good at about -$20, 0.5% risk a trade. Trades without leverage keep their own rule.

Before any real money: real closes are checked against eToro's positions, and alerts are seen to
reach the operator. Done and live since 12-26: a sale that eToro rejects counts as failed, and SPY is
sold for a profit only (operator: a copy that would need SPY sold at a loss is skipped). A future strategy goes the ordinary
copy path at 1x; the separate trial is retired.

Candidate 16 (crypto trend by channel breakouts, both directions; operator: "Test crypto") failed on 12-29: +34% a year on the position after costs, but only 1.44
standard errors where 2 are needed, and a worst fall of 57%. Not proven; closed, held-back years unread. Fourteen ideas tested, none passed.

Stopped: both breakout strategies for real money, new price patterns, timing of index funds, paid data.

Candidate 12 (large US stocks that fell sharply against the others over a week, bought for a week)
failed on 12-26: it beat the average stock by 0.26 points a week before costs and by 0.06 after them,
and $10,000 ended at $4,459 against $51,102 in SPY (OPS_LOG). Twelve ideas tested, none passed. The
next one must gain several times its cost a trade, which a weekly trade of this kind did not.

### Where things stand, 2026-12-19 (figures from `/scorecard/data`, 06:20 UTC)

- eToro AlgoBot (real money): $9,733.11, of it SPY about $5,740 (7.89 units), PYPL about
  $1,003 and $2,990 cash. -2.7% since 10-04 ($10,000) against SPY's -5.5% (10-02 close to the
  12-18 close); the lead is mostly the cash. No eToro trade since 11-18.
- Paper (practice): $98,311.51. Exploration lane: 25 closed trades at 1x, -$2,619 in total
  over 17 keys. The leverage proof rule asks for 30 closed trades of ONE key with the total and
  the mean positive; no key has more than 3 (corrected 12-26: this line had set the lane's
  total of 25 against the rule's 30).
- Evidence gate: no daily key passes. Nearest out-of-sample: `atr_donchian_trend_breakout`
  +0.034R (211 trades), `relative_strength_momentum` +0.024R (289), `momentum_breakout`
  +0.023R (202).
- Stage 2: the 12-18 reading went to the operator (OPS_LOG 2026-12-18); answered 12-19 (below).
- Leverage: the 12-16 comparison (OPS_LOG 2026-12-16) recommends a 2x index fund (SSO)
  bought at 1x over eToro CFD leverage; the proposal ($1,000 of AlgoBot's cash, a permanent
  stop at -$200) is not covered by the 11-10 leverage approval, so it waits for the
  operator's yes. Nothing built.

### The plan from 2026-12-19

| When | What | Needs |
|---|---|---|
| Done 12-19 | Stopped paper entries for the 28 clearly losing keys of the 12-18 reading (operator: "Stop losing strategies"; deployed 06:47 UTC, OPS_LOG 2026-12-19) | — |
| Closed 12-26 | The SSO holding ($1,000 at 1x, permanent stop at -$200): the operator said "Skip SSO". Not built, nothing bought; not to be asked again unless the operator raises it | — |
| 12-26 to 12-28 | Stage 3, the last two candidates (10, the permanent portfolio; 11, low-volatility stocks), brought forward at the operator's wish ("can we do any earlier?"); both results before Monday's open. The forward paper test of the dip rule is dropped as a help to the decision: it trades 8 to 11 times a year, so it would take three to four years to reach 30 trades | Nothing |
| When both results are in (was Fri 2027-02-26) | Checkpoint. Nothing passed: recommend stopping the search and keeping AlgoBot in SPY and cash. Something passed: stage 4 | The operator's decision |
| From a pass | Stage 4 paper proof, then stage 5 in steps (1x, shorts, leverage) under the limits above | The operator's yes at each step |

Smaller items, not scheduled: count sector-cap refusals as safety blocks in the scan funnel;
retry Alpaca connection timeouts; the max-hold exchange-calendar decision; `DATABASE_URL` on
the transaction pooler (operator only).

---

## Current status (as of 2026-09-13)

- **Three sessions lost to a persisted kill switch (Thu 2026-09-10 13:06 → Sun 09-13).**
  A pre-market duplicate flatten of the unprotected GOOGL share was rejected by Alpaca
  (shares already held by the first flatten), reconciliation recorded it as
  `missing_bracket_protection`, the circuit breaker tripped, and the kill switch sat in
  `runtime_state` with nothing to clear it: Thu/Fri 0 proposals, 0 trades. The boot-time
  funnel preflight shipped that morning exposed the blocker in `run_logs`. Fixed in
  `2efc6de`: a position with a live reducing order is "closing in flight" (no re-flatten,
  no issue); a qty-held rejection is deferred, not a breaker; and a **paper-only
  self-healing loop** re-probes reconciliation every 10 min while the breaker is tripped
  and resumes once clean (max 3/day, never over an operator pause / manual kill switch /
  `KILL_SWITCH_ENABLED` / account mismatch / real trading). Lesson recorded: any safety
  state that persists across deploys needs an owner that clears it, or the unattended
  bot dies silently. Details: `OPS_LOG.md` 2026-09-13.
- **🎉 FIRST AUTONOMOUS PAPER TRADE (2026-09-08 17:00:50 UTC).** GOOGL buy 1 @ $338.75,
  `opening_range_breakout_retest`, Alpaca paper bracket (stop $333.24 / target $349.39),
  reconciliation clean. The unattended pipeline is end-to-end proven: scan → near-miss /
  weak-valid promotion → auto-approval → execution queue → broker bracket → fill →
  reconciliation. Stage 1 (live track record) has begun. Also surfaced: the $500
  per-trade cap blocks any stock over $500/share (AMD attempt failed
  `one_share_exceeds_max_trade_amount`) — operator decision pending. Ledger: `OPS_LOG.md`.
- **Same day, two more funnel fixes (2026-09-08 pm).** (1) Per-trade sizing raised to
  $1,000 (default + cap) so >$500/share names can trade as one share. (2) The internal
  P&L ledger now mirrors real Alpaca-paper fills (`app/paper/broker_ledger.py`), so
  equity curve / EOD digest / scorecard see broker-backed trades; verified with GOOGL.
  (3) `ALLOWED_INSTRUMENTS` aligned to the 25-name universe — it had silently rejected
  17 of 19 promoted candidates at the proposal step. Expect materially more paper
  trades from Wed 2026-09-09.
- **Aggressive paper plan APPROVED (2026-09-08 19:25 UTC) and the measurement tool
  fixed.** Operator approved: 1% equity risk per trade with risk-based sizing (was a
  flat $1,000 that risked ~$5), $12,500 per-position cap, 8 open positions, 15
  trades/day, $3,000 daily / $8,000 weekly loss stops, cooldown after 4 consecutive
  losses, drawdown governor on (halves size past 5%). Hard gates unchanged. Same
  session, P0 found and fixed: the walk-forward backtester had recorded **zero trades
  in 1.2M runs** because each fold evaluated ~10 bars with no indicator warm-up — no
  strategy ever had a measured expectancy. Folds now carry train-bar warm-up
  (`trade_window_start`). Target: ranked per-strategy expectancy for the 25-name
  universe within 48h, then concentrate on the top 3–4 and add 5m/15m timeframes.
  Real-money readiness gate (60 days, 100 trades, Sharpe ≥ 1.5, drawdown ≤ 8%,
  positive expectancy) stays the bar for any live decision.
- **Review-team bots wired on (2026-09-07).** The QA/Strategy/Trader/PM review workflow
  had been silently skipping for weeks due to a chain of three issues, all now fixed:
  (1) no open PR (the workflow only triggers on `pull_request`) — opened PR #31;
  (2) the repo secret was named `CLAUDE_CODE_AUTH_TOKEN` but the workflow referenced
  `CLAUDE_CODE_OAUTH_TOKEN` — pointed the workflow at the real name; (3) the token value
  had an embedded line break (110 chars on 2 lines) so the Authorization header was
  rejected — operator re-pasted it as a single line. Advisory only; never blocks a merge.

- **OUTAGE + RECOVERY (Sat 2026-09-05 20:42 → Mon 2026-09-07 ~16:50 UTC).** The bot went
  silent for ~2 days and missed Monday's open. Post-mortem:
  1. **DB pool wedge (root cause).** A Supabase session-pooler (port 5432) connectivity
     blip Sat ~20:00 left all 5 SQLAlchemy connections stuck checked-out (no statement
     timeout, no TCP keepalives → they hung forever). The pool exhausted and every
     scheduler job failed on `QueuePool limit of size 3 overflow 2 reached`. The
     self-heal watchdog couldn't help — it restarts the worker thread, not the
     process-level pool. **Fixed (commit `f6d0d08`):** `connect_args` add a server-side
     `statement_timeout` (30s, env `db_statement_timeout_seconds`) + TCP keepalives, so a
     stuck connection always errors out and returns to the pool. Verified healthy in
     prod (0 QueuePool errors after recovery).
  2. **Railway did not auto-restart (made the outage 2 days instead of minutes).** The
     hardened deploy ran healthy 10:06–10:44, then took a Railway SIGTERM (graceful
     container reclaim) with no replacement. The service had **no restart policy** (so it
     defaulted to `ON_FAILURE`, which ignores a clean exit) and **no healthcheck**.
     **Fixed via the Railway connector:** restart policy → `ALWAYS` (max 10 retries) +
     `/health/ready` healthcheck (300s). This is Railway config, not code — recorded here
     because it lives only in this ledger.
- **Bot RECOVERED and healthy (2026-09-07 16:50 UTC).** Redeploy of the hardened image
  booted clean; 0 scheduler errors, events flowing, paper-safe (`enable_real_trading:
  false`, `execution_mode: paper`), near-miss auto-exec on. **0 trades today** — the bot
  was down for the whole morning session; watching for the first trade into the afternoon.
- **EOD Mon 2026-09-07: 0 autonomous trades.** Infra was healthy 16:50–19:38 UTC; 60
  promotion attempts, all stopped at hard gates. Dominant blockers were `quote_too_old`
  (64) and `spread_too_wide` (67) — both artifacts of the single-venue IEX feed (stale
  last-quote timestamps and IEX-only spreads), not of the strategies. Investigated and
  rejected "re-fetch the quote before the promotion check": the quote is already fetched
  immediately before `_market_data_status` (`service_scan.py`), so a re-fetch returns the
  same stale IEX quote. Applied instead: `MARKET_UNIVERSE_SYMBOLS` trimmed to 25
  IEX-liquid mega-caps (Railway var) so the scan spends its budget where IEX quotes are
  fresh and tight. Structural fix remains an operator decision: paid SIP/NBBO feed.
- **SECOND SILENT STOP (Mon 19:38 → Tue 2026-09-08 12:51 UTC).** Setting the universe
  variable triggered a Railway redeploy that SIGTERM'd the running container and never
  started a replacement (the replacement deploy never appeared in the deployment list;
  `environment-status` showed the service with no deployment). The `ALWAYS` restart
  policy did not help — it restarts a crashed container, not a deploy that never came
  up. Market had closed 22 min later so no session was lost, but this is the same
  failure shape as the 2-day outage. Recovered with a manual `redeploy` at 12:51 UTC
  before Tuesday's open. Rule from now on: after ANY Railway variable change or push,
  verify a new deployment reaches SUCCESS and `run_logs` resumes — never assume.
- **CORRECTION (2026-09-08): Mon 2026-09-07 was Labor Day — the market was closed.**
  All 72 promotion attempts that day carried `quote_too_old`, and recorded spreads
  were a single frozen Friday quote (AAPL 1023.6 bps, identical for 20 hours). The
  Monday "blocker" analysis above (quote_too_old / spread_too_wide as IEX artifacts)
  is therefore void for that day: nothing could have traded. The fixed system has
  not yet run through an open market; Tue 2026-09-08 13:30 UTC is the first real
  test. No gates were changed. Also found: the effective auto-exec score floor in
  the active exploration profile is `PAPER_EXPLORATION_AUTO_EXECUTION_MIN_SCORE=0.15`
  (typo, effectively open), so `AUTO_EXECUTION_MIN_SCORE` is not the binding gate.
  Action ledger from now on: `OPS_LOG.md`.
- **Ops dashboard published (2026-09-07):** a private Claude artifact "AlgoTrader Ops"
  (blockers chart, shipped ledger, what's next, bots table, where work is recorded).
  Snapshot, not live; regenerate on request.
- **Operator follow-up still open:** point `DATABASE_URL` at the Supabase **transaction
  pooler (port 6543)** (same string, `:5432`→`:6543`). The statement-timeout fix stops the
  pool from wedging; 6543 removes the failure class entirely. Needs the DB password
  (redacted from the agent), so operator-only.

## Current status (as of 2026-09-05)

- **The bot is HEALTHY and running the fixed code.** As of 2026-09-05 10:25 UTC the
  fixed build (`b4f5fdd`) deployed and booted clean on a cleared Supabase pool:
  DB connected, scheduler running 4 jobs, no `ECHECKOUTTIMEOUT`, no 240s scan kills.
  Paper account, IEX feed, widened US universe.
- **Two P0s were found and fixed this session** (both had blocked ALL autonomous trades):
  1. **Scan-timeout:** `workflow_cadence` exceeded its 240s wall-clock cap and was
     killed every cycle, so no scan ever completed. Fixed (#27) by enforcing the batch
     deadline *inside* the per-symbol strategy-spec loop + Railway
     `SCREENER_BATCH_DEADLINE_SECONDS=120`.
  2. **DB pool exhaustion:** the Supabase pooler (session mode, port 5432) ran out of
     connections (`ECHECKOUTTIMEOUT`) — scans stalled and, worse, new deploys couldn't
     even boot, so the fix couldn't ship. Fixed by bounding the SQLAlchemy pool (#28) +
     retrying the first connection at startup (#29), and cleared by an operator Supabase
     restart on 2026-09-05.
- **Third 240s timeout found & fixed (2026-09-05 ~12:15 UTC).** The 10:57 scan-health
  check-in surfaced a *different* job hitting the 240s cap: `backtest_gate_refresh`
  walk-forward-backtests the full 200-symbol universe every 6h with no time bound, so
  it was killed every run and only ever covered the leading symbols. Fixed on the branch
  (commit `8d1b4e5`): the runner now stops cleanly at a soft `deadline_seconds` (180s,
  under the hard cap) and a persisted cursor rotates the start offset so successive runs
  sweep the whole universe. Not a Monday blocker (unattended paper exploration bypasses
  the weak-backtest watchlist downgrade), but it stops the recurring timeout, frees
  ~240s of worker time per cycle, and lets the quality gate finally populate.
- **Config verified live + near-miss auto-exec ENABLED (2026-09-05 ~12:50 UTC).** The
  new `execution_policy_effective` startup log (queryable from run_logs) revealed the
  deployed policy auto-executed **strict-valid only** — near-miss candidates (the bulk
  of exploration output) were proposed but held for human approval, so the first
  autonomous trade might never have fired. With operator sign-off, set
  `PAPER_UNATTENDED_NEAR_MISS_AUTO_EXEC_ENABLED=true` (confirmed `true` in the policy
  log after redeploy). Paper-only intact; every HARD gate still enforced. Open flag:
  `paper_exploration_auto_execution_min_score=0.15` deployed vs code default `60.0` —
  likely a typo; with near-miss auto-exec on it effectively disables the score floor
  for near-miss candidates (pending operator confirmation of intent).
- **Backtest deadline fix, round 2 — the real bug.** The first deadline fix only checked
  the budget at the *top of the symbol loop*, but a single symbol's full 20-strategy
  walk-forward exceeds even the 240s hard cap, so the job was still hard-killed
  mid-symbol — and because a hard kill never returns, the rotation cursor never advanced:
  the bot was stuck re-killing the same slow symbol every cycle (observed 12:59 UTC).
  Fixed by also checking the deadline *inside* the strategy-spec loop, so it bails
  mid-symbol, returns cleanly, and the cursor advances. NOT Monday-blocking (exploration
  candidates don't require backtest validation). Known limitation: one symbol still eats
  the whole ~180s budget (≈1 symbol/run), so the gate populates slowly — the real
  throughput fix (scope to active strategies / traded universe) is a careful post-Monday
  change.
- **Still UNVERIFIED — the first autonomous paper trade.** Infra is healthy but no trade
  has fired yet (weekend; market closed). The **Monday 2026-09-07 13:40 UTC** watch is
  the real test: does a promoted candidate execute, or does the (now-populating) funnel
  reveal a remaining gap?
- **Operator follow-ups (optional, durable):** switch `DATABASE_URL` to the Supabase
  **transaction pooler (port 6543)** so the pool can't re-exhaust; add
  `CLAUDE_CODE_OAUTH_TOKEN` as a **repository** secret to switch on the review bots.
- Honest framing: there is no "instant profit". Profit comes from a *validated edge
  measured over time*. Current phase: **confirm the first trade fires Monday → then let
  real funnel/P&L data drive which gate/strategy changes are worth making.**

---

## Shipped (merged to `main`)

Newest first. `PR #n` links the full write-up; the commit is the permanent record.

| PR | Change | Why it matters |
|----|--------|----------------|
| #29 | Retry the first DB connection at startup | Deploys survive a transiently exhausted pool instead of hard-crashing on boot |
| #28 | Bound the Postgres connection pool | Old+new deploy instances fit a small Supabase limit — unblocks deploys |
| #27 | Enforce scan wall-clock deadline **inside the strategy-spec loop** | The P0 that stopped all trading: scan no longer overruns its 240s job cap and gets killed |
| #26 | `ROADMAP.md` — durable build log & plan | The record survives ephemeral sessions |
| #25 | Auto-propose funnel **tile** on `/dashboard` | Watch the pipeline live in a browser; `Executed` turns green on the first trade |
| #24 | Funnel **rollup** in `GET /automation/reliability` (`scan_funnel`) | Day-level pipeline state in one API call |
| #23 | Per-scan auto-propose **funnel log** (`auto_propose_funnel`) | One row per scan showing where each candidate exits the pipeline |
| #22 | Enable unattended **near-miss auto-execution** (paper only, opt-in flag) | Root-cause fix for zero autonomous trades: promoted near-miss candidates can now auto-execute; every hard gate still enforced |
| #21 | Measured-slippage calibration **core** for the cost model | Pure function to turn realized IEX fills into a robust slippage estimate (wiring deferred until fills exist — see #59 in Backlog) |
| #20 | Per-strategy scorecard in the daily digest | EOD visibility into which strategies are working |
| #19 | Auto-demote losing strategies from live selection (safe flag) | Close-the-loop: stop selecting strategies with ≤0 live expectancy |

Everything before #19 (worker hardening, risk engine, backtest gate, strategy library,
Stage 1–3 measurement, dashboard, regime router, etc.) is in the git history and the
`docs/` runbooks.

---

## In flight / awaiting data

- **First autonomous paper trade** — watched at each US open (13:30 UTC). The funnel
  (#23–#25) pinpoints where any promoted candidate stalls: proposal creation, the
  auto-execution worker, or a hard gate. *Nothing to build until this fires or the
  funnel shows a concrete gap.*

---

## Backlog (prioritized)

**Gated on live fills — do NOT build until the bot is trading:**
- **#59 — feed measured IEX slippage into the backtest cost model.** Core built (PR #21);
  wiring deferred until there are real fills to measure. Keeps backtests honest (IEX
  fills ≠ true NBBO).
- **#58 — auto-concentrate: bias sizing/selection toward proven winners.** Needs live
  per-strategy P&L to know who the winners are.

**The likely first real lever — needs operator sign-off (it's a hard gate):**
- **`spread_too_wide` on the IEX feed.** A single-venue spread reads far wider than the
  true consolidated NBBO, so this gate probably rejects tradeable setups on bad data,
  not bad prices. Tomorrow's funnel will quantify the cost. Loosening / NBBO-correcting
  it could unlock significant volume — **but it is a hard risk gate; do not touch
  without explicit approval.**

**Ongoing (the actual path to profit — iterative, not one-shot):**
- Tighten entry timing, regime-router on/off calls, and backtest-gate honesty as
  live-vs-backtest decay data accumulates. Loop: *watch → find what blocks or loses →
  fix → repeat.*

**Hygiene / infra (safe, data-independent, low urgency):**
- Split the `app/storage/repositories.py` god-file (~2.9k lines).
- Clear the ~134 advisory ruff findings + `black` sweep, then flip CI lint to a hard gate.
- CI test env is missing `alembic` / `pyarrow`, so `test_schema_drift` and the parquet
  cache tests are skipped/red locally — pin them into the CI image.

---

## How every change is recorded (four durable layers)

1. **Git history on `main`** — every change is a descriptive commit pushed to GitHub.
   This is the permanent source of truth (survives session/container resets).
2. **Pull Requests** — each PR carries the what/why/safety write-up plus its CI and
   4-bot review-team logs.
3. **This `ROADMAP.md`** — the human-readable ledger + plan, version-controlled here.
4. **Runtime `run_logs`** (in the database) — the bot records its own operational
   history as it runs (e.g. the `auto_propose_funnel` event), readable via
   `/automation/reliability` and the `/dashboard`.
