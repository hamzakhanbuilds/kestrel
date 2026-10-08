# TASK 3 — Execution (OMS), Broker Adapters, Backtester and Strategies

**Recommended model:** Claude Opus 5.5 for Part A (OMS). Switch to Claude Sonnet 5.5 for Parts B, C and D.
**Depends on:** Task 1 (foundation, rule packs, data) and Task 2 (Risk Engine, approval tokens, kill-switch controller).
**Source of truth:** `SPEC.md` §4.1, §4.3, §6, §9, §10, §15. If this file and SPEC.md disagree, SPEC.md wins.

---

## Your role
You are connecting the system to real markets. Customers run this with **real capital by default**, so the OMS must never duplicate, lose, or leave an order unprotected. Before writing any adapter, read that broker's **current** official API docs and record quirks in `docs/brokers/<name>.md` — don't rely on memory for endpoints, limits, or session rules.

Before starting: read `SPEC.md`, `HANDOFF.md`, and the Risk Engine's public API.

This task is large. Plan to run it over several sessions: Part A in one session, then one session per group of adapters, then the backtester and strategies. Update `HANDOFF.md` at the end of each session.

---

## Part A — Execution / OMS (`bot/oms`) — use Opus 5.5

### A.1 Order state machine
`PENDING_RISK → APPROVED → SUBMITTING → ACKNOWLEDGED → PARTIALLY_FILLED → FILLED | CANCELLED | REJECTED | EXPIRED`, plus `UNKNOWN`.
- Every transition is persisted **before** its side effect (use the Task 1 write-ahead helper).
- Illegal transitions raise and alert; they are never silently ignored.

### A.2 Single entry point
- `submit(approved_order)` verifies the Risk Engine approval token via `verify_approval()`. No valid token → reject and alert. There is no other way to send an order to an adapter (enforce with module privacy and a test that scans for direct adapter `place_order` calls outside `bot/oms`).

### A.3 Idempotency and retries (bug class #2)
- `client_order_id` generated and persisted before submission, namespaced by mode.
- On timeout or disconnect after submit: call `adapter.order_status(client_order_id)` **before** any retry. Never resubmit blindly.
- Exponential backoff with jitter; per-adapter circuit breaker; single reconnect owner per adapter (bug class #14).

### A.4 Smart order handling
- Auto-slicing above freeze quantity or a % of ADV; parent/child tracking; parent state derived from children (bug class #8).
- Limit-first execution with configurable chase; market orders only for exits and the kill switch, with venue protections where available.
- Bracket/OCO emulation where the broker lacks it.
- Per-instrument lock so two strategies can't race on the same instrument (bug class #24).

### A.5 Protective stops
- Native stops when the broker supports them; otherwise synthetic stops run by an OMS stop-manager with a heartbeat.
- Stop quantity always equals filled quantity, updated on every partial fill (bug class #9).
- Watchdog: if the stop-manager misses heartbeats, flatten affected positions.
- Gap-through-stop → exit per the Risk Engine policy.

### A.6 Reconciliation and crash recovery (bug classes #10, #11)
- Every 30–60 s: internal positions and open orders vs broker. Mismatch → set the adapter's mismatch flag (Risk Engine blocks it), alert, record details for a resolution screen (UI in Task 4).
- On startup: load state → pull broker state → reconcile → adopt or cancel orphan orders per config → rebuild synthetic stops for every open position → only then accept new signals.
- On reconnect: recover fills from the broker's execution history.

### A.7 Kill switch wiring
Implement the OMS/adapter methods the Task 2 kill-switch controller expects; measure Freeze and Flatten against paper/sandbox adapters (< 5 s target).

### A.8 Session-specific behavior
- India MIS: close intraday positions before the broker's auto square-off time (configurable, default 10 minutes earlier) (bug class #17).
- Derivatives expiry: close or roll N days before expiry per config; handle India stock F&O physical settlement (bug class #21).
- Token/session expiry: track expiry, alert early, block new orders, keep broker-native stops alive (bug class #15).

### A.9 OMS tests
- Crash injected at every state transition → restart → zero duplicate orders, every open position protected.
- Timeout after submit where the broker did receive the order → no duplicate.
- Fragmented partial fills → stop quantity always matches.
- Reconciliation mismatch → adapter blocked.
- Race between two strategies on one instrument → serialized correctly.

---

## Part B — Broker adapters (`bot/brokers`) — Sonnet 5.5

### B.1 Interface and contract tests
- Implement the `BrokerAdapter` protocol exactly as SPEC §4.1 (including `order_status`, `health`, `instrument_master`).
- Build `tests/contract/`: connect; read account; read positions; place, modify and cancel a limit order far from market; get a fill on a marketable paper order; forced disconnect and reconnect; order-status lookup by client_order_id; rate-limit handling. Every adapter must pass it against its paper/sandbox environment. Skip cleanly (not fail) when credentials are absent.
- Token-bucket rate limiters per adapter per endpoint, values from the broker's docs (bug class #13).

### B.2 Build order
1. **Zerodha Kite Connect** (India) — Algo-ID/strategy-ID field on every order, static-IP note, daily token flow where the **customer** logs in (no stored broker passwords, no login automation the broker's terms prohibit), instrument file download.
2. **Interactive Brokers** (`ib_async`, TWS / IB Gateway) — localhost-only socket, daily restart window handling, historical-data pacing queue (bug class #16).
3. **Alpaca** — US equities, options, crypto; paper account.
4. Remaining **Indian brokers**: Upstox, Angel One SmartAPI, Fyers, Dhan, ICICI Breeze, Kotak Neo — same compliance hooks as Kite.
5. **CCXT** (crypto; withdrawals-disabled key check where the exchange exposes permissions).
6. **MetaTrader 5**, **cTrader Open API**, **OANDA v20**, **Saxo OpenAPI**.
7. **Charles Schwab** (`schwab-py`), **Tradier**, **Tradovate**.
8. **TradingView** webhook receiver: HMAC-signed, timestamped, replay-protected; alerts become `Signal`s that still go through the Risk Engine.

### B.3 Adapter SDK
Template package, contract-test harness, and `docs/adapter-sdk.md` so a new regional broker can be added in about a day.

If you run out of session budget, finish adapters in the order above and list the rest in `HANDOFF.md`.

---

## Part C — Backtester (`bot/backtest`) — Sonnet 5.5
- Event-driven; reuses the **same** strategy, Risk Engine and rule-pack code as live (no separate "backtest version").
- Fill models: spread, volume-based slippage, partial fills, limit-order queue approximation, gap-through-stop fills, full per-market cost models including Indian taxes and charges.
- No look-ahead: bar-close signals execute no earlier than the next bar/tick. Include a deliberately leaky test strategy that must be caught (bug class #3).
- Survivorship-bias warnings when point-in-time universes aren't available (bug class #4).
- Walk-forward runner, Monte Carlo trade reshuffle and bootstrap drawdown distributions, parameter-sensitivity heatmaps.
- Report in HTML and PDF: equity curve, drawdown, monthly returns, trade list, metrics (expectancy, win rate, payoff, profit factor, Sharpe, Sortino, MAR, max drawdown, cost drag), **in-sample vs out-of-sample clearly separated**, cost breakdown.
- Paper simulator: the same fill models power PAPER mode for brokers without a sandbox.

---

## Part D — Strategy library (`bot/strategies`) — Sonnet 5.5
Plugin interface from SPEC §6 (`on_bar`, `on_quote`, `on_fill`, `on_session_open/close`, `parameters()`, `requirements()`). Strategies emit `Signal`s with stop and target — never orders or sizes.

Build, document and backtest (walk-forward):
1. Trend following (multi-timeframe MA + ATR trailing stop) — futures, FX, crypto, index ETFs
2. Mean reversion (RSI-2 / Bollinger on liquid large caps) — US, India cash, EU
3. Opening-range breakout with volume filter — India index futures, US equities
4. Cross-sectional momentum rotation (weekly) — ETF and large-cap universes
5. Volatility-targeted index core — any market, low turnover
6. Pairs / statistical arbitrage (cointegration) — same-sector equities
7. Defined-risk options spreads — US and India index options; **off by default**, needs profile permission and opt-in
8. AI-assisted swing — rule-based candidates with a hook for Claude review (the AI itself is Task 4)

The objective for tuning is SPEC §2: maximize out-of-sample MAR/Calmar subject to the profile's drawdown limit, minimum trade count and positive after-cost expectancy. Report win rate but never optimize for it alone. Each strategy gets `docs/strategies/<name>.md` with logic, markets, parameters, and its walk-forward report.

---

## Done when
- [ ] OMS tests (A.9) pass; crash-recovery test passes at every transition.
- [ ] Kite, IBKR and Alpaca pass the contract suite on paper/sandbox; other adapters done or listed in `HANDOFF.md`.
- [ ] Kill switch measured < 5 s across connected paper adapters.
- [ ] Backtester leaky-strategy test catches look-ahead; reports generate.
- [ ] 8 strategies implemented with docs and walk-forward reports.
- [ ] Bug-matrix rows #2, #3, #4, #8, #9, #10, #11, #13, #14, #15, #16, #17, #21, #24 updated with covering tests.
- [ ] `HANDOFF.md` updated for Task 4: OMS API, adapter registry, strategy registry, backtest runner API, journal fields populated, what's left.

**Next task:** `TASK_4_AI_LEARNING_INTERFACES.md`.
