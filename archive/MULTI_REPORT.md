# MULTI_REPORT: several broker accounts (Task 9, version 1.1.0rc1)

## What was built
* **Account model and registry** (`bot/accounts`): one record per account (broker, name, colour, LIVE or PAPER, owner confirmation with who and when,
  status, strategy assignments with shares, routing rules). It is saved in the journal, checks the licence **before** anything is stored
  and refuses when the licence can't be read. An existing single-broker install becomes one account with no change in behaviour.
* **Safety model** (`bot/risk`, `bot/oms`):
  * an approval is signed for one account (`account_id`), and the OMS refuses it anywhere else;
  * sizing, the fat-finger check, exposure and correlation limits use the order's **own account**, and with several accounts run again over
    the whole portfolio;
  * each account has its own daily, weekly and drawdown stops beside the portfolio's; order-rate windows, the duplicate guard and the live
    ramp-up are per account (a newly connected account starts its own);
  * `RiskEngine.preview()` runs the real checks and records nothing.
* **Baskets** (`bot/oms/baskets.py`): one independent order per account, each with its own approval, size, stop and result; written ahead of
  sending; refused legs reported and never moved; filled legs checked for their stop; a restart never sends or repeats a leg.
* **Kill switch at three levels**: account, broker, everything. Accounts run in parallel inside their own time limit; the result has one row
  per account; re-arming needs the authenticator code; holds survive a restart.
* **Journal and compliance**: `account_id` and `basket_id` on events, orders and trades (migration 0006; old events keep none by design, DECISIONS 109);
  the audit and tax-lot exports have an account column; India's Algo-ID and order-rate limit are per account; per-account performance
  with measured costs and slippage.
* **Screens**: the account switcher in the top bar (Alt+A, search above five accounts), the All accounts view (combined verified total,
  share bar, limits in use, holdings across accounts, opposite-position warning), account detail (status, limits, strategies, routing, freeze,
  re-arm, flatten, disconnect), the multi-account trade ticket (explicit accounts, real preview per account, confirm sheet, basket result),
  the account on every Activity and Gate entry, and an Account column and filter on positions. Connecting a real-money account records that it is yours.
* **Other surfaces**: Telegram `/accounts`, `/use`, `/positions [account]`, `/freeze` and `/kill [account|broker:name|all]`; CLI `--account`
  and `--broker`; routing of strategy signals to assigned accounts.
* **Docs**: `docs/multi-account.md`, `docs/risk.md` §5a, `MULTI_AUDIT.md`, bug-matrix rows 31-34, `SELLING_CHECKLIST.md`, DECISIONS 105-110.

## Test results (this version)
* Full suite from a clean folder: **3,008 passed, 60 skipped (need real broker credentials), 0 failed** (14 minutes).
* ruff clean; mypy clean on `bot` (276 files).
* Multi-account sizing property test, **100,000 random cases**: no account and no total ever exceeds its risk limit.
* Basket crash test at every step: no duplicate orders and every filled leg protected. Kill switch with 8 accounts at 0.4 s latency finishes inside 5 s.
* Real-browser tests at 390 and 1440 px, light and dark, with axe-core: zero violations on the switcher, All accounts, detail and ticket.
  A two-account ticket with one ineligible account was driven end to end. Screenshots are in `docs/ui-audit/screens/`.

## Blocked or not done
* **Nothing was tested with real broker accounts.** Everything ran on the paper simulator and the test brokers.
* The page can't show when a broker login expires (the brokers don't report it). It says so.
* A new account is recorded at once but brought online after the bot restarts (the page says so).
* Which instruments each broker lists comes from the loaded instrument master, with a stricter fallback when it has no tokens; a real check needs real broker data.
* Translations of the new account screens (Arabic, Hindi) are not done; they are English only, like the rest of Standard and Pro.
* Fees in the ticket preview are not estimated (shown as not available); the sizing, the loss at the stop and the order value are the real figures.

## Needs your decision
1. **Legal review before any use for other people's accounts** (advisers, family offices, copy trading). The software is for a customer's own accounts.
2. **Default portfolio limits** for several accounts: today they are the profile's own limits applied to total equity.
3. **Licence tiers**: several accounts at the same broker need the multi-account (Enterprise) licence, as before; confirm this is what you want to sell.
4. Real-account validation before selling this to anyone (see `docs/live-validation.md`).
