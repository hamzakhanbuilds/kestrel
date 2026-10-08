# TASK 2 — The Risk Engine (dedicated task)

**Recommended model:** Claude Opus 5.5 for the whole task. This is where a bug costs customers real money.
**Depends on:** Task 1 (core models, `Money`, `RulePack`, `InstrumentMaster`, `FXService`, journal, config).
**Source of truth:** `SPEC.md` §2, §8 (all of it), §1.2, and bug classes in §15. If this file and SPEC.md disagree, SPEC.md wins.

---

## Your role
You are building the most important component of a commercial trading system that customers run with **real capital by default**. The Risk Engine is the single gate every order must pass. It is deterministic, fails closed, and cannot be changed by the AI, the learning loop, or a strategy. Take your time; prefer simple, auditable code over clever code.

Before starting: read `SPEC.md` §8, `HANDOFF.md`, and skim the Task 1 code you depend on.

---

## Non-negotiable design rules
1. **Deterministic only.** No LLM calls, no network calls other than reading already-cached state, no randomness.
2. **Fail closed.** Any exception, missing field, `None`, NaN, stale quote, stale FX rate, unknown instrument, or unknown state → **reject** with a reason and emit an alert. There is no code path that approves by default.
3. **Single chokepoint.** The Risk Engine returns an `ApprovedOrder` containing an **approval token** (HMAC over order fields + nonce + expiry, key held in the OS keychain). The OMS (Task 3) will refuse any order without a valid, unexpired, unused token. Build the token issuer and a `verify_approval()` function here so Task 3 only has to call it.
4. **Signed limits.** Limits live in `risk_limits.yaml`. A signer (HMAC with keychain-held key) writes `risk_limits.yaml.sig`. At load: verify signature, validate schema, verify every value is within seller ceilings. Any failure → the engine refuses to approve anything.
5. **Seller ceilings.** Absolute maximums come from the license (Task 5 builds licensing; here, define the `SellerCeilings` model and load it from a signed file or an injected object). Effective limit = `min(customer limit, seller ceiling)`, always.
6. **No write access for AI/learning.** The engine exposes read-only views to other modules. Enforce with module boundaries and a test that imports the learning and AI packages and proves they cannot reach the signer key or write the limits file.
7. **Everything logged.** Each decision writes to the journal: inputs snapshot, each check's result, the rule that rejected (if any), final decision, sizing math.

---

## Scope

### 2.1 Limits schema and risk profiles
Implement `RiskLimits` (pydantic) and three built-in profiles, exactly as SPEC §8.2:

| Setting | Conservative | Balanced (default) | Aggressive |
|---|---|---|---|
| Risk per trade (% equity at stop) | 0.25% | 0.5% | 1.0% |
| Max daily loss → halt new entries | 1% | 2% | 3% |
| Max weekly loss → halt until next week | 2.5% | 4% | 6% |
| Max drawdown from peak → full stop, manual re-arm | 8% | 12% | 20% |
| Max gross exposure (× equity) | 1.0× | 1.5× | 2.5× |
| Max leverage (margin products) | 2× | 3× | 5× |
| Max open positions | 8 | 12 | 20 |
| Max per instrument (% equity notional) | 10% | 15% | 25% |
| Max per sector / correlated cluster | 25% | 35% | 50% |
| Options strategies | off | spreads only | spreads only |

Plus configurable: fat-finger thresholds, order-rate caps (per second, per minute, and jurisdiction OPS limit), duplicate window, stop-distance sanity bounds (min ticks, max N×ATR), margin safety factor (default 80%), event blackout windows, consecutive-loss count, volatility-breaker percentile, session no-trade windows (first/last N minutes), instrument whitelist/blacklist, minimum average daily volume, currency exposure caps.

**Live ramp-up (SPEC §1.2):** a multiplier of 0.5 on risk-per-trade for the first 10 live trading days and for 10 days after any strategy version change. Default on; turning it off requires an acknowledgment recorded in the journal.

### 2.2 Position sizing
- Default fixed-fractional: `qty = (equity_base × risk%) ÷ (|entry − stop| × multiplier × fx_to_base)`.
- Round **down** to lot size and to exchange quantity rules. If the result is 0 → reject ("position too small for risk budget"). Never round risk up.
- Optional volatility targeting, and optional fractional Kelly capped at 0.25× Kelly — both still bounded by risk-per-trade.
- Apply ramp-up multiplier, volatility-breaker multiplier, and allocator weight (from Task 4 later; accept it as an input, default 1.0) — multipliers can only **reduce** size, never increase it above the profile's risk-per-trade. Enforce with an assertion and a property test.
- Equity used for sizing = current equity including unrealized P&L, in base currency, from the latest reconciled snapshot. If the snapshot is older than a threshold → reject.

### 2.3 Pre-trade checks (every order, in this order; first failure rejects)
1. Mode and kill-switch state allow trading; account not halted by a breaker
2. Instrument known, whitelisted, not blacklisted, tradeable now (session open, not in no-trade window, not halted, not circuit-locked), data fresh
3. Market rules pass (`RulePack.validate`): tick, lot, price band, freeze qty (slicing is the OMS's job, but the parent must be valid), order type supported, short-sale permitted (India: no overnight cash shorts)
4. Signal has a stop; stop is on the correct side of entry; distance ≥ min ticks and ≤ N×ATR
5. Sizing per 2.2
6. Post-trade exposure within limits: per instrument, per sector/cluster, per currency, gross, net, open-position count, leverage
7. Margin: required margin (broker estimate if the adapter provides one, else rule-pack estimate) ≤ available margin × safety factor
8. Cash/settlement: settlement-aware cash ledger (T+1 unsettled funds) — no buying with cash that isn't available (bug class #18)
9. Fat-finger: limit price within X% of last/mid; notional ≤ Y% equity; qty ≤ Z% of ADV
10. Order rate: token bucket per second and per minute, plus the jurisdiction OPS cap
11. Duplicate guard: same instrument + side + qty + strategy within N seconds → reject
12. Event blackout for the instrument's market
13. Correlation: rolling correlation of the new position with the book must not push any correlated cluster over its cap
14. Options (if applicable): only defined-risk spreads, only if the profile allows and the strategy is opted in; max loss of the spread is the risk amount

**Exits are treated differently:** orders that only reduce or close existing positions skip entry-only checks (sizing, exposure growth, event blackout, correlation, duplicate on same exit) but still pass market-rule, fat-finger, and rate checks. The kill switch's flatten orders pass only market-rule validation. Test that an exit can never increase exposure.

### 2.4 In-trade risk (continuous monitor)
- Protective stop registry: every open position must have a stop covering its full filled quantity (bug class #9). The monitor raises a critical alert and triggers flatten for any unprotected position older than a grace period.
- Provide the policy and interface for synthetic stops (the OMS in Task 3 executes them): trailing and time stops, gap-through-stop → exit at market (or limit-with-offset for illiquid instruments).
- Margin monitor: warning level → block new entries; critical level → emit "reduce" actions ordered by largest risk first.

### 2.5 Circuit breakers (portfolio / account)
Measured on equity including unrealized P&L, in base currency:
- Daily loss → halt new entries until next session
- Weekly loss → halt until next week
- Max drawdown from equity high-water mark → full stop; manual re-arm requires dashboard login + 2FA (build the re-arm API; Task 4 builds the UI)
- Consecutive losses in a strategy → pause that strategy for the day
- Volatility breaker → halve new position sizes when volatility exceeds a percentile threshold
- Breaker state persists across restarts (a restart must not reset a halt).

### 2.6 System-level guards
- Heartbeat registry for data feeds, broker connections, OMS and the Risk Engine itself. Missing heartbeat → block new orders; prolonged outage → alert; configurable auto-flatten.
- Clock-drift guard (uses Task 1 helper).
- Reconciliation-mismatch flag per adapter (set by the OMS in Task 3) → block orders on that adapter.

### 2.7 Kill switch
- Two actions: **Freeze** (cancel all open orders, block new orders) and **Flatten** (Freeze + close all positions at market, respecting market rules and slicing).
- Build the controller and its state machine here, calling abstract OMS/adapter interfaces (mocked in tests; real ones arrive in Task 3). Entry points for dashboard, CLI, Telegram and a local hotkey get wired in Task 4.
- Idempotent: triggering twice is safe. State persists across restarts. Re-arm requires 2FA (API here, UI in Task 4).
- Target: complete across all adapters in < 5 seconds (measured in Task 3 with real adapters; here test with mocks under simulated latency).

### 2.8 Risk reporting API
Read-only functions for the dashboard: current limit utilization per limit, breaker states, ramp-up status, last N decisions with reasons, per-strategy risk budget use.

### 2.9 Documentation
- `docs/risk.md`: every check, every limit, why the defaults are what they are, how customers change them within ceilings, what happens on each breaker.
- Update `docs/bug-matrix.md` rows #9, #18, #19, #23, #24 (policy side), #29 (AI outputs validated here).

---

## Tests required (release blockers)
- **Property tests (≥ 100,000 cases):** for random equity, entry, stop, lot size, multiplier, FX rate and multipliers, the realized risk at stop never exceeds the effective limit and quantity is never rounded up.
- **Adversarial suite — 100% must be rejected:** oversize order; wrong tick; outside band; missing stop; stop on wrong side; zero stop distance; stale quote; stale FX; duplicate; runaway loop (1,000 orders/second); zero price; negative price where not allowed (and accepted only where the instrument supports it — bug class #23); NaN/None/Infinity in any numeric field; currency mismatch; halted instrument; circuit-locked instrument; after-hours order; order exceeding exposure/leverage/position count; buying with unsettled cash; overnight cash short in India; options when profile says off; limits file tampered; signature missing; limit above seller ceiling; expired or reused approval token.
- **Chaos tests:** exception thrown inside any check; journal write failure; keychain unavailable; limits file corrupted mid-run; clock jump; heartbeat loss → always fail closed, never approve.
- **Breaker tests:** each breaker trips at the right threshold using equity with unrealized P&L; halts survive restart; re-arm requires 2FA.
- **Isolation test:** AI and learning packages cannot write limits or read the signing key.
- **Exit tests:** an exit can never increase exposure; kill-switch flatten bypasses entry checks but not market rules.
- **Determinism test:** the same inputs always produce the same decision.
- Coverage for `bot/risk` ≥ 95% lines and branches.

---

## Done when
- [ ] All tests above pass in CI.
- [ ] `verify_approval()` and the approval token format are documented for Task 3.
- [ ] Kill switch controller works against mock OMS/adapters within the 5 s budget.
- [ ] `docs/risk.md` written; bug-matrix rows updated.
- [ ] `HANDOFF.md` updated for Task 3 with: Risk Engine public API (`evaluate(signal, context) -> Decision`), approval-token verification, `ProtectiveStopRegistry` interface, breaker state API, kill-switch controller interface and the OMS/adapter methods it expects, how to run the risk test suites.

**Next task:** `TASK_3_EXECUTION_BROKERS_BACKTEST.md` (Opus 5.5 for the OMS part, then Sonnet 5.5).
