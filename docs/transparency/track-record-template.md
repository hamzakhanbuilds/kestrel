# Track record page: template

Copy this page for each publication, fill the brackets, attach the files produced by `python -m tools.seller.trackrecord`, and have
your lawyer approve the final wording for each country where you publish it.

---

## [Product name]: results from the seller's own account

> **Past performance does not predict future results.** This page describes trades made in one account owned by [seller / company
> name] between [start date] and [end date]. It is not investment advice or an offer, and no result is promised or implied. Trading
> involves risk, including the loss of all the money traded.

**Who traded:** [seller or company], using [product version(s) and dates], on a [broker name] live account, in [markets].
**Starting balance on [date]:** [amount and currency] (publish this, or publish no percentage figure at all).
**Strategies and settings:** [strategy ids, risk profile, any changes made during the period and their dates].
**Period:** [start] to [end]. This is the whole period from the day the account began trading the product; no days were left out.

### The statement

[Paste `track-record.md`: totals, costs, slippage, by-month table.]

Files for checking: [`trades.csv`](#) (every trade; SHA-256 [digest from the statement]). Journal chain head: [hash].

### What changed during the period

[List every deposit, withdrawal, strategy change, setting change, software update, outage and the date. A reader cannot judge a result
without knowing what produced it.]

### What this does not show

It does not show how another account, size, broker, market or period would have done. Fills in your account will differ. Past
results do not predict future results.

### How we compare live with simulation

[Optional: the seller's comparison of live fills and slippage against the backtest and paper runs for the same period, using
`docs/live-validation.md`. Say plainly where live was worse.]

---

Checklist before publishing

- [ ] Whole history from the first trading day; nothing selected.
- [ ] All costs included; slippage stated.
- [ ] Account is yours; dates and starting balance stated.
- [ ] Every sentence passes `python tools/copy_check.py`.
- [ ] The warning is at the top, in the same type size as the results.
- [ ] A lawyer has approved this page for each country where it is shown.
