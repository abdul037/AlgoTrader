# Cutting the bot's running costs (written 2026-12-27, operator: "start the cost cutting plan now, not Sunday")

Nothing here has been changed yet. Every step marked **YES** waits for the operator.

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
- Rows: backtests 1,556,668; run_logs 571,087; scan_decisions 310,781; reconciliation_runs 76,118; the rest small. Size not
  read (needs the operator's yes); 2 to 4 GB expected.
- Likely the largest read: `BacktestRepository.get_latest_summary` fetches 25 rows with every past trade (`trades_json`) and uses one.
- The database is in Sydney, the bot in San Francisco: every question crosses the Pacific.

## The choices

| Choice | New cost a month | Saves a year | Verdict |
|---|---|---|---|
| Supabase's free plan | $0 | $120 | **Out:** 500 MB and about 5 GB of reading a month; the bot uses several GB and 129 GB |
| A plain file on Railway's disk (SQLite) | about $0.50 | about $114 | Not now: the scorecard needs Postgres, many parts write at once, and a disk means no overlap at restarts |
| **Postgres on Railway, next to the bot** | **$2 to $4.50** (disk 2 to 4 GB at $0.15, memory 0.1 to 0.3 GB, a little processor) | **$66 to $96** | **Recommended:** same database type, no code change needed to run |
| Switch the bot off | $0 | about $150 | Decision for later: after PayPal is sold, or on Fri 02-26 if no strategy has passed. SPY stays at eToro without it |

## The move (US market shut Fri 01-01 to Mon 01-04, 14:30 UTC)

1. **YES** Read the database's size and largest tables (read only).
2. Before the day: make the 25-row read fetch one row's trades only; test; deploy outside the US session.
3. **YES** Create Postgres 17 in the bot's Railway project, same region, disk limit 5 GB.
4. Rehearse: copy once while the bot runs, compare row counts for every table, start a second copy of the bot's tests against it.
5. On the day: stop the bot, copy everything, compare counts and the real-money keys, point the bot at the new database by reference
   (no password is read or shown), start it.
6. Check: health, guard every minute, stops, PayPal and SPY cards, scorecard, a day of bills.
7. Keep the old database untouched for 14 days as the way back.
8. **YES** Only then close the old one. The saving starts here.

While the bot is stopped its backup stop does not run; eToro's own stop on PayPal stays, and the market is shut.

## Way back

Before new trades: point the bot at the old database. After new trades: the real-money keys written since the move must be copied back first.
