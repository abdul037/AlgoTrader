# Cutting the bot's running costs (written 2026-12-27, operator: "start the cost cutting plan now, not Sunday")

**ON HOLD until Fri 2027-02-26 (operator, 12-27: "Wait until February").** The move saves about $66 to $96 a year only if the bot keeps running; if it is
switched off on 02-26 the move would have saved about $10. A strategy passes by then: the bot stays on and the database moves. None passes:
switch the bot off (about $150 a year), nothing to move. The yes given earlier the same evening ("Move the database") no longer stands.
Nothing was moved, created or closed. Sami's review was stopped before it finished: the plan below has NOT been approved for safety.

## What the bot costs now

| Bill | A month | How it is known |
|---|---|---|
| Supabase (the database) | about $10 | price list: each extra project on a paid plan is $10; the bill itself has not been seen |
| Railway (the bot) | about $5.60 | measured: 0.37 GB of memory at $10 a GB, 0.08 of a processor at $20 |
| OpenAI | $0 | its key is refused (401) on every call, last on 12-27; the calls stop at nothing |
| Alpaca, eToro price data | $0 | free feeds |
| **Together** | **about $15.60, $187 a year** | SPY's normal year on the operator's money is about $109 |

Not visible from here and not counted: the operator's Claude plan and any Vercel plan.

## Measured facts that decide where the database can go

- It sends the bot about 4.2 GB a day (129 GB a month), weekends too: 1.5 to 6.5 MB every minute.
- Size, read 12-27: **3.61 GB** (backtests 1,580 MB, alert_history 680, scan_decisions 553, run_logs 331, portfolio_snapshots 291).
- It grows by about 0.6 GB a month (estimate). **Railway's plan allows 5 GB a disk: copied whole, it would be full in about two months.**
- The largest reads are the newest 2,000 backtest results, asked for about 490 times a day; the answers take little processor time.
- No files are kept in the Supabase bucket; no triggers or policies; Postgres 17.6.
- The database is in Sydney, the bot in San Francisco: every question crosses the Pacific.

## The choices

| Choice | New cost a month | Saves a year | Verdict |
|---|---|---|---|
| Supabase's free plan | $0 | $120 | **Out:** 500 MB and about 5 GB of reading a month; the bot uses several GB and 129 GB |
| A plain file on Railway's disk (SQLite) | about $0.50 | about $114 | Not now: the scorecard needs Postgres, many parts write at once, and a disk means no overlap at restarts |
| **Postgres on Railway, next to the bot** | **$2 to $4.50** (disk 2 to 4 GB at $0.15, memory 0.1 to 0.3 GB, a little processor) | **$66 to $96** | **Recommended:** same database type, no code change needed to run |
| Switch the bot off | $0 | about $150 | Decision for later: after PayPal is sold, or on Fri 02-26 if no strategy has passed. SPY stays at eToro without it |

## The move (on hold; needs a weekend with the US market shut, a new yes and a finished safety review)

1. Done 12-27: size and largest tables read.
2. Sami's review of this plan. No yes, no move.
3. Build and test: the copy (small tables whole; from the big history tables the last 60 days, and for backtests also the 25 newest rows of
   each symbol + strategy, with and without timeframe), the daily clean-up that keeps it so, and a warning at 70% of the disk.
4. Create Postgres 17 in the bot's Railway project, same region, 5 GB, its log kept to 256 MB.
5. Rehearse: copy once while the bot runs, compare the counts of every table, read the bot's own decisions from both.
6. On the day: stop the bot, copy, compare counts and the real-money keys, point the bot at the new database by reference (no password is
   read or shown), start it.
7. Check: health, guard every minute, stops, PayPal and SPY cards, scorecard, a day of bills.
8. Keep the old database untouched for 14 days as the way back, then make one compressed file of all of it.
9. **YES (still to be asked)** Only then close the old one. The saving starts here.

While the bot is stopped its backup stop does not run; eToro's own stop on PayPal stays, and the market is shut.

## Way back

Before new trades: point the bot at the old database. After new trades: the real-money keys written since the move must be copied back first.
