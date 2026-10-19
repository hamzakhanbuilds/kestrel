# TASK 9 — Multiple Broker Accounts: Easy Switching and Trading Across Brokers

**Recommended model:** Claude Opus 5.5 for Phases 1–5 (account model, risk, order fan-out, kill switch). Sonnet 5.5 is fine for Phases 6–8 (screens, journal, docs).
**Run after Task 7, and before Task 8.** Task 8 then builds its screens on top of this. If Task 8 is already done, use its components for the screens in Phase 6.
**Before starting:** `SPEC.md` must be in the project folder. Read §1, §3, §4.1, §8, §9, §11 and §16. SPEC.md wins over this file where they disagree.

---

## How to start this task in Claude Code
Paste this:

```
Read TASK_9_MULTI_BROKER.md, HANDOFF.md and SPEC.md, then follow TASK_9 exactly, phase by phase.
Keep MULTI_AUDIT.md, DECISIONS.md and HANDOFF.md updated as you go so work survives /clear.
```

To resume after `/clear`:
```
Continue TASK_9_MULTI_BROKER.md. Read HANDOFF.md, MULTI_AUDIT.md and DECISIONS.md first and resume from the current phase.
```

---

## Your role
You are extending a trading platform that customers run with **real capital** so one customer can connect several broker accounts, switch between them in one tap, and place a trade on one account or several at once.

This is not just a UI feature. Today the Risk Engine, OMS, kill switch and reconciliation were built around adapters. Several accounts at once change what "exposure", "daily loss" and "kill switch" mean. Get the safety model right first, then build the screens.

The honesty rules from earlier tasks still apply: no fake completions, no skipped or weakened tests, fail closed, and report plainly what couldn't be done.

---

## Non-negotiable rules
1. **One order, one account.** Every order targets exactly one account. A "multi-broker trade" is a **basket** of independent orders, each with its own Risk Engine approval, its own approval token (bound to that account's ID), its own client order ID and its own protective stop.
2. **Nothing is implicit.** The UI's "active account" only changes what you're looking at. It is never the default target of an order. Every trade screen shows the target accounts explicitly, and the confirm step lists them by name.
3. **Customer-owned accounts only.** At connect time the customer confirms they own the account (recorded with a timestamp). The platform never pools money, copies trades to other people, or manages accounts for third parties. Enterprise multi-client use is a legal question for the seller and is listed in `SELLING_CHECKLIST.md`. Do not build features that blend different people's funds.
4. **LIVE and PAPER never mix.** An aggregate view, a basket or an allocation group can't contain both. Each account shows its mode in red (LIVE) or blue (PAPER) everywhere.
5. **No automatic failover for entries.** If one broker rejects or fails an entry, the platform does not try the same trade on a different broker. It reports it. Exits and stops only ever act on the account that holds the position.
6. **Risk is checked per account and for the whole portfolio.** Both must pass. Seller ceilings apply to each account and to the combined total.
7. **Protect first.** If a basket fills on some accounts and fails on others, every filled leg gets its stop immediately, and the customer is told plainly what happened before anything else is attempted.
8. **Licensing.** Standard tier = 1 broker account. Pro and Enterprise = multiple. The limit is enforced in code, not just in the UI, and fails closed.
9. **No promised returns, win rates or guarantees** anywhere, including new screens and AI explanations.

---

## Phase 0 — Inventory (no code changes)
1. Read `HANDOFF.md`, `DECISIONS.md` and how adapters, the OMS, the Risk Engine, the kill switch, reconciliation, the journal and the dashboard currently identify "the broker" (single-instance assumptions, global state, module-level singletons, config shape).
2. Write `MULTI_AUDIT.md`: every place that assumes a single account, ranked by safety impact, and the change each needs.
3. Commit `docs: multi-account audit`.

---

## Phase 1 — Account model and registry
1. New `Account` model: `account_id`, `broker` (adapter name), `display_name`, `color`, `mode` (LIVE or PAPER), `base_currency`, `owner_attestation` (who, when), `status` (connected, token expired, needs attention, disabled), `risk_profile` and optional overrides (never above the customer's signed limits or the seller ceilings), `strategy_assignments` with weights, `routing_tags`, `created_at`.
2. An **account registry** that creates one adapter instance per account (so a customer can have two accounts at the same broker), with separate credentials per account in the keychain, separate rate limiters, separate reconnect owners and separate sessions and tokens.
3. Per-account state everywhere: positions, orders, cash and margin, the settled-cash ledger, the stop registry, breaker state, ramp-up counters (a new account gets its own 10-day ramp-up), reconciliation flag, journal rows (add `account_id` to every event, order, fill and trade, with a migration for existing data).
4. Existing single-broker installs migrate to one account with no behavior change. Test the migration.
5. **Canonical instruments:** a broker-independent instrument ID with a per-broker symbol, contract and lot mapping built on the instrument master. The same stock or contract can be traded at several brokers with different symbols, lot sizes, multipliers and sessions. Unavailable on an account → clearly flagged, never guessed. Contract-type differences (for example a CFD versus a future for the same index) are shown, not hidden.
6. License gate: the registry refuses to connect more accounts than the license allows (fail closed), with a clear upgrade message.

Commit `feat(accounts): registry and per-account state`.

---

## Phase 2 — Risk Engine across accounts
1. **Per-account checks:** every existing check from SPEC §8.3 runs against that account's own equity, margin, cash, positions, limits and breakers. An approval token carries `account_id`, and the OMS refuses a token used on a different account (test it).
2. **Portfolio checks (new), run after the per-account checks:**
   - Combined gross and net exposure in base currency across all LIVE accounts, against a portfolio limit (default: the profile's gross limit applied to total equity).
   - Combined exposure per instrument, sector and currency across accounts, so buying the same stock at three brokers can't slip past a per-instrument cap.
   - Correlation check across accounts.
   - Combined daily loss, weekly loss and drawdown halts measured on total equity in base currency. When the portfolio breaker trips, new entries stop on **all** accounts.
3. **Equity and FX:** total equity uses the FX service. Stale FX rates or stale equity snapshots on any account → reject (fail closed).
4. **Seller ceilings** apply per account and to the combined total.
5. **Sizing in a basket:** each account sizes from **its own** equity and profile (SPEC §8.3 check 5, rounded down to that account's lot size). Fixed-quantity and per-account manual quantity are available, but still capped by the Risk Engine. There is no mode that sizes one account from another's balance.
6. **Warnings (not blocks):** opposite positions in the same instrument across two accounts (an accidental hedge that costs fees), and a basket that would put more than a chosen share of total equity into one idea.

Commit `feat(risk): per-account and portfolio checks`.

---

## Phase 3 — Order routing and baskets in the OMS
1. **Basket** = a parent record with child orders, one per target account. Parent states: `ALL_FILLED`, `PARTIAL` (some legs filled, some not), `NONE_FILLED`, `CANCELLED`. Every transition is written before its side effect (write-ahead), as in SPEC §9.
2. **Submission:** legs are sent in parallel by default, with a per-account timeout. An option allows sequential sending in a chosen order. A slow or failed account never delays another account's order or stop.
3. **Failure handling (protect first):**
   - Any leg that fills gets its protective stop right away.
   - A failed leg is reported with the broker's reason in plain words and is **not** rerouted.
   - One optional retry on the **same** account is allowed for transient errors only, after checking order status first (SPEC §9.2). Never a blind resubmit.
   - The customer gets one clear alert: what filled, what didn't, and what the open exposure is now.
4. **Routing rules** (optional, explicit, saved): "Indian stocks → account A", "US stocks → account B", "crypto → account C", by market, asset class or strategy tag. Rules decide where a strategy's signal goes. They never silently change where an existing position lives. A signal with no matching rule goes nowhere and is logged, never to a default account.
5. **Strategy assignment:** each strategy is assigned to one or more accounts with a weight. The learning loop's allocation (Task 4) still only reduces size.
6. **Cost preview (information only):** the trade ticket shows each account's estimated fees from the fee model. It doesn't auto-route to the cheapest.
7. **Reconciliation per account:** a mismatch blocks that account only, and shows on the account's card. The combined view marks the account as "not verified" and excludes it from any combined figure that needs verified data, with a visible note.
8. **Per-account session handling:** token expiry (Indian brokers' daily login), IBKR restart windows and rate limits are all per account. One account being down never blocks the others from exiting positions.

Commit `feat(oms): baskets, routing and per-account failure handling`.

---

## Phase 4 — Kill switch and breakers at three levels
1. **Per account:** Freeze or Flatten one account.
2. **Per broker:** Freeze or Flatten every account at one broker.
3. **Global:** Freeze or Flatten everything. This is the always-visible button, reachable from every screen and from Telegram.
4. Each runs accounts **in parallel**, so one slow broker doesn't delay the rest. Results show per account (done, partial, failed, with reasons). The target is the same as SPEC §8.4: all accounts within 5 seconds in tests with simulated latency.
5. Breaker state is per account **and** portfolio-wide, and survives restarts. Re-arming still needs dashboard login with two-factor.

Commit `feat(risk): account, broker and global kill switch`.

---

## Phase 5 — Strategies, journal, audit and compliance
1. Every journal event, order, fill, trade, AI verdict and risk decision records `account_id` and `basket_id`. Per-account and combined performance reports, with measured costs and slippage separated by broker (feeding the learning loop's cost model).
2. Audit export (SPEC §11) includes the account on every row. Tax-lot export is per account.
3. **India:** each Indian account keeps its own Algo-ID tagging, static-IP check, order-rate counter and audit retention. The order-rate limit is tracked **per account and per broker** and never summed across brokers in a way that hides a breach.
4. **Compliance note in docs:** `docs/multi-account.md` and `SELLING_CHECKLIST.md` state plainly that the platform is for a customer's own accounts, and that managing other people's accounts needs the seller's own legal review in each jurisdiction.

Commit `feat(journal): account-aware audit and reports`.

---

## Phase 6 — Screens: switching and trading across brokers
Use Task 8's design system if it exists. If not, use the current dashboard components and keep names generic so Task 8 can restyle them.

### 6.1 Account switcher (always in the top bar)
- Shows the active account as a colored chip: broker logo or initial, display name, the LIVE or PAPER color, and a status dot (connected, needs attention, expired).
- One tap opens a sheet listing every account with equity in base currency (behind the privacy mask), today's change, and its status, plus **All accounts** at the top.
- Keyboard shortcut and swipe-friendly on mobile. Search appears once there are more than five accounts.
- "Add account" opens the broker-connect flow. In Easy Mode this is the guided flow from Task 8.
- Switching changes only the view. A small banner on trade screens always shows which accounts an order will go to.

### 6.2 All accounts view
- Combined equity and today's change in base currency, with a per-account breakdown bar.
- Combined exposure by instrument, with an expandable "where is it held" row for each, and the opposite-position warning.
- Combined risk meters (portfolio daily loss, gross exposure) next to each account's own.
- Excludes PAPER accounts by default, and shows a separate PAPER view. They are never added into the LIVE total.
- A stale or unverified account is shown greyed with the reason, and never silently dropped.

### 6.3 Trade ticket (multi-account)
- Fields: instrument (search by the canonical ID, showing each account's symbol), side, order type, stop (required), optional target.
- **Send to:** a checklist of eligible accounts. Ineligible ones are greyed with a plain reason ("this broker doesn't list this instrument", "market closed here", "token expired", "paused by breaker").
- **Per-account preview before confirming:** size, risk at the stop in that account's currency, margin used, estimated fees, and any rejection reason the Risk Engine would give. The preview runs the real checks in dry-run mode, never a separate approximation.
- **Confirm sheet** lists every target account by name and mode, and the total risk across all of them. LIVE needs a deliberate confirm. A mixed LIVE and PAPER selection is blocked.
- **After sending:** a basket result card, one row per account (filled, partly filled, rejected, failed) with plain-language reasons and a "What happened?" link into the Activity feed. Partial results use the protect-first wording from Phase 3.

### 6.4 Positions and activity
- Positions list with an account column and filter, a "same instrument, several accounts" grouped row, and Close on one account or Close on all.
- The Activity feed and the Gate view show the account on every event.

### 6.5 Account detail
- Status, token expiry countdown, last reconciliation, limits used, assigned strategies and routing rules, and Pause, Freeze, Flatten and Disconnect for that account.
- Disconnecting an account with open positions requires a clear warning and keeps its stops alive where the broker holds them.

### 6.6 Easy Mode behavior
- Easy Mode shows the switcher and the trade ticket in simple form: "Where should this go?" with account cards the user taps, a one-line preview each, and a plain explanation when an account can't take the order. The AI guide can explain any rejection or difference between accounts, but can't choose accounts or send anything.

### 6.7 Telegram and CLI
- `/accounts`, `/use <account>` (view only), `/positions [account]`, `/freeze [account|all]`, `/kill [account|all]`. Trade commands name their target accounts explicitly and need the confirm tap.

Commit after each screen.

---

## Phase 7 — Tests (release blockers)
- **Isolation:** an approval token for account A is refused on account B. A basket leg's failure never changes another account's order, stop or state.
- **Portfolio risk:** the same instrument bought across three accounts is stopped when the combined cap is reached even though each account is within its own cap. Combined daily-loss breaker halts all accounts. Stale FX or a stale equity snapshot rejects.
- **Sizing:** each account sizes from its own equity, rounded down, and never borrows from another account. Property tests with random equities, FX rates and lot sizes (100,000 cases) show realized risk never exceeds the effective limit on any account or on the total.
- **Partial baskets:** inject a failure, timeout or rejection on each leg in turn. Filled legs always get stops, failed legs are never rerouted, and no duplicate orders occur after a timeout with a retry.
- **Crash recovery:** crash at every basket state transition and restart. Zero duplicates, every filled leg protected, basket state correct.
- **Kill switch:** account, broker and global levels, parallel execution within the time budget under simulated slow brokers, partial failure reported per account.
- **Mode mixing:** LIVE and PAPER can't be combined in a basket or aggregate.
- **License:** a Standard license can't connect a second account, in the UI or by calling the API directly.
- **India:** per-account Algo-ID and order-rate counters, one account over its limit doesn't hide behind another's headroom.
- **Migration:** a single-broker install upgrades with no behavior change.
- **UI:** Playwright flows for switching, the All accounts view, a multi-account ticket with one ineligible account, a partial-fill result, and the kill switch at all three levels, at 390 and 1440 px, with keyboard only. Copy check on every new string.

---

## Phase 8 — Report and stop
1. Update `docs/risk.md`, `docs/multi-account.md` and `docs/bug-matrix.md` (add rows for the new failure types: cross-account token misuse, partial baskets, mixed-mode aggregation, stale per-account data).
2. Write `MULTI_REPORT.md`: what was built, test results, what's blocked (for example, real broker accounts needed for live checks), remaining risks.
3. Update `HANDOFF.md`, commit `chore: task 9 complete`.
4. **Stop.** Tell the user what's done in a few lines and name anything that needs their decision (legal review for any multi-client use, default portfolio limits).

---

## Done when
- [ ] Several accounts, including two at the same broker, can be connected, each with its own credentials, state and mode
- [ ] Every order is tied to one account, and tokens can't cross accounts
- [ ] Per-account and portfolio risk checks both run, and combined limits stop over-concentration across brokers
- [ ] Baskets protect filled legs first, never reroute failed legs, and survive crashes with no duplicates
- [ ] Kill switch works per account, per broker and globally, within the time budget
- [ ] The account switcher, All accounts view and multi-account trade ticket work on phone and desktop, and in Easy Mode
- [ ] LIVE and PAPER can't be mixed; licensing limits are enforced in code
- [ ] Audit, reports and India compliance are account-aware
- [ ] `MULTI_REPORT.md` and `HANDOFF.md` are written, including what still needs a human
