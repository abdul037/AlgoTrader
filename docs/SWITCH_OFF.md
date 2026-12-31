# Switching the bot off, if the operator chooses it on Fri 26 February 2027

Draft of 2026-12-30: Noor wrote it, Sami checked it against the live code (`0734024`), the chair corrected it. **Preparing is not deciding:** nothing is
switched off, and the database stays where it is until then. Final check by Fri 29 January.

| Step | Who | What | How we see it worked | Undo |
|---|---|---|---|---|
| 1. Before | Claude | No order waiting at eToro or in the bot's own list; no more code pushes | both lists empty | yes |
| 2. PayPal, if still held | Operator decides | Settled by Thu 25 Feb, so its money can reach SPY on Friday. Below about $57.78 a sale is a loss and needs the operator's yes. If it stays: eToro's own stop at $51.86 and target at $61.82 go on without the bot (read from eToro on 12-30); the sale at $58.00 ends | position gone, or stop and target read again | a sale: no |
| 3. Stop the bot, Sat 27 Feb, market shut | Operator, in Railway | Disconnect the branch, remove the deployment. **The SPY reserve setting stays on:** turned off, the bot sells each SPY lot once it is in profit. Then delete AlgoBot's eToro keys, so that no second bot can trade | no deployment runs, the guard's minute mark stands still | new deployment and new keys |
| 4. SPY | nobody | Stays at eToro. Dividends and spare cash are no longer invested | the same units at eToro | - |
| 5. Practice positions | Operator, in Alpaca | After step 3: cancel the open orders, close all, look again on Monday | zero positions | no, practice money |
| 6. Records | Claude, with a yes to database access; operator | After step 3: one file of the whole database, plus tables of the real trades, practice trades and daily values; statements from eToro and Alpaca. Two private places, not the repository | a test restore with the same counts | yes |
| 7. Scheduled checks | Claude | Hourly, daily, Sunday and the monthly bot checks end. One look a month at eToro for dividends and splits, if wanted | none listed | yes |
| 8. eToro | Operator | Keep the copy and the AlgoBot account open; no trades by hand in AlgoBot; **never "sell all"**, which sells SPY at any price | copy still listed | a stopped copy: no |
| 9. Database, from Sat 13 March, on a separate yes | Operator | Close it in Supabase once the file is proven; remove the other secrets in Railway | gone, smaller bill | only from the file |

**Never start the bot again with an empty database** (next section). The scorecard page goes dark with the bot.

**Saves:** Supabase about $120 a year and the bot's part of Railway: about $150 a year in all, as in COST_PLAN.md.

**Found by the check:** with the mirror on, an empty database and a failed symbol lookup, SPY is not recognised and could be closed at a loss
(`app/broker/etoro_live_mirror.py`, reconcile). Not possible today: the database holds SPY's id (3000). To be fixed in the code with the next deploy.

**Not known yet:** the real bills and their dates; whether eToro lets the copy run on with AlgoBot idle and its keys deleted,
and fees for an idle account; whether practice stops at Alpaca ever expire.

**Known since 12-31:** the copy's own stop closes it only if its value falls to about $150 (15% left, by eToro's definition).
