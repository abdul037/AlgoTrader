# Team meetings

The operator asked for a standing meeting of the whole team, with names (2026-12-26). The members are
AI reviewers, not people. Newest meeting first. Dollar figures are the operator's own copy (about a
tenth of AlgoBot) unless marked. Decisions that need the operator are never taken here.

| Name | Role | Looks after |
|---|---|---|
| Noor | Product | what the operator gets, by when, and what to stop |
| Omar | Trading | which ideas can beat eToro's costs |
| Lina | Finance | what the money does meanwhile, limits, what is realistic |
| Ravi | Numbers | fair tests and honest marks |
| Sami | Safety | what can go wrong in the bot before and during real trading |
| Claude | Chair | runs the work, keeps these notes |

When: Sundays 10:00 Dubai (06:00 UTC), with the weekly summary written from 09:41 so it is ready
before; and on the day a test result lands. The members cannot join a call: they answer in the chat.
(Noor voted for Fridays; Sunday was kept because the week is complete and the summary is already due.)

Every meeting shows three lines first (Noor): the operator's real dollars against SPY; ideas tested,
passed and running; the next date and any decision needed.

## 2026-12-26 (Sat), first meeting

- **Real money:** the copy is worth about $979 of the $1,000 put in. SPY fell 3.8% from its 10-02
  close to 12-24; AlgoBot is down 1.3% since 10-04.
- **Ideas:** 12 tested, none passed. The two trial strategies failed too. Next: insider buying
  (dropped the same night, see the end).
- **Next date:** Mon 01-04, the count of events for the next idea (no results looked at).

| Question | Noor | Omar | Lina | Ravi | Sami | Outcome |
|---|---|---|---|---|---|---|
| First idea: insider buying | - | yes, 15% | - | yes, 8% | - | Agreed |
| Its rule | - | 2 insiders within 2 days, hold 21 sessions | - | 2 within 30 days, hold 40 | - | Open: one version is written down after the count, before any result. Under 200 events with 2 days: Ravi's 30 |
| Second idea | activist stakes | activist stakes | - | activist stakes, if the count allows a fair test | - | Activist stakes |
| Real money at 1x if an idea passes | 01-29, once practice orders fill as assumed | after practice trades close | after practice trades close | 01-29 | after practice trades close | The approved rule stands: 3 closed practice trades, up in total. Mid-February to mid-March |
| Selling SPY at a loss to pay for a copy | - | - | never: skip the copy and say so | - | the operator decides | Operator, the same night: "yes, skip the trade, never sell SPY at a loss"; "leave SPY as it is and sell for profit only" |

- **What it could earn (Lina checked):** two trades of about $100 at a time, held a month, are about 24
  a year: $8 to $24 a year at +0.33% to +1% each; $4 to $12 with two-month holds. Noor: "it would be
  proof, not income."
- **Warnings:** Omar and Ravi: ordinary moves can reach the -$20 stop even with a real edge (Ravi's
  guess: one time in three on the first two trades). Lina: nothing protects the SPY holding in a fall.
- **Sami's finding:** the bot read eToro's order status codes wrongly (2, accepted, as "rejected").
  Confirmed in eToro's reference and corrected the same evening. No case is known on the account.
- **Before any real money (Sami's order):** 1. the codes corrected and every order confirmed with
  eToro afterwards; 2. a rejected sale is a failed sale; 3. alerts reach the operator (Railway holds no
  Telegram variable: none does today); 4. the SPY question (answered); 5. one small real trade, bought and sold,
  with the operator's yes.
- **Needed from the operator:** Telegram switched on in Railway.
- **After the meeting:** the operator chose to skip giving the SEC a contact address, so insider buying
  and activist stakes are both off (each needs its filings). Do not ask for it again.

**For the meeting of 12-27:** Omar and Ravi each name one next idea that uses only data we already hold
or can read freely without giving an address, with its chance of passing; Noor, Lina and Sami vote. If
none is worth a test, say so plainly.
