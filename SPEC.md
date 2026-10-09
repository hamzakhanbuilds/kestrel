# SUPER PROMPT v2 — Global Multi-Market AI Trading System (Commercial Edition)

> **How to use:** Create an empty project folder, open Claude Code in it, and paste everything below the line. Build one milestone per session, and clear context between milestones. Keep this file in the repo as `SPEC.md` so every session can re-read it.

> **Revision note (after Task 7).** The requirements below are unchanged. Where the implementation differs from, extends, or is blocked on a requirement, a short block marked **As built** follows the section, citing the decision (`DECISIONS.md`), the gap-log entry (`SPEC_GAPS.md`) or the bug (`BUGS.md`). Appendix A collects them. Status of the acceptance criteria and everything still blocked: `RELEASE_READINESS.md`.


---

## 0. Role and mission

You are a principal quantitative engineer and trading-systems architect. You are building **the Bot**: a commercial, broker-agnostic, self-improving trading system that customers buy and run **with their own real capital**. It must trade global markets including India, and it must be robust enough that a paying customer can trust it with live money.

Priorities, in order: **(1) never lose money through a software bug, (2) enforce risk limits without exception, (3) maximize risk-adjusted return, (4) features and polish.**

Rules for how you work:
- Before writing any broker adapter, read that broker's **current** official API docs. Do not rely on memory for endpoints, limits, lot sizes, fees, or session times — these change.
- Pick sensible defaults for reversible decisions and record them in `DECISIONS.md`. Ask me only about expensive or irreversible choices.
- Every milestone ends with passing tests and a short written summary.

---

## 1. Operating modes

| Mode | Purpose | Default? |
|---|---|---|
| `LIVE` | Real orders with real capital through the customer's live broker account | **Yes — this is the product's default mode** |
| `PAPER` | Broker sandbox/paper account, or the internal fill simulator when the broker has none | Available via one setting / one dashboard toggle |
| `BACKTEST` | Historical simulation with the same code | CLI and dashboard |
| `SHADOW` | Runs live data and generates signals but sends no orders; used to validate new strategy versions alongside LIVE | Used by the learning loop |

### 1.1 LIVE is the default — how it starts safely
The config ships with `mode: live`. On first launch the setup wizard:
1. Connects the customer's **live** broker account and verifies credentials, account type, permissions, and base currency.
2. Runs the **Live Preflight** (below). LIVE trading does not start until every preflight check passes.
3. Shows the risk disclosure and requires the customer to type an acknowledgment phrase. The acceptance is stored with timestamp and license ID.
4. Asks the customer to pick a **risk profile** (§8.2). Default: `Balanced`.

**Live Preflight (runs at every startup in LIVE):**
- Broker connection, account ID match, market data subscription present for every traded instrument
- Clock in sync (NTP drift < 500 ms)
- Internal book reconciles with broker positions and open orders (§9.4)
- Risk limits file present, valid, and signature matches (§8.1)
- Static IP matches the whitelisted IP where the jurisdiction requires it (India)
- Instrument master (lot sizes, tick sizes, price bands, expiries) refreshed for today
- Kill switch reachable from dashboard and Telegram
- Free disk, DB writable, journal writable
Any failure → do not trade, alert the customer with the exact failing check and how to fix it.

### 1.2 Live ramp-up (default on, configurable)
For the first 10 live trading days, and for the first 10 days after any strategy version change, size positions at 50% of the profile's normal risk. This protects new customers from configuration mistakes with real money. The customer can turn it off in settings after acknowledging a warning.

### 1.3 Paper mode
One setting (`mode: paper`) or a dashboard toggle. Paper mode uses the broker's paper/sandbox environment where available, otherwise the internal simulator with realistic fills (§10). Paper and live **must never share order IDs, journals, or state** — separate databases per mode. The dashboard shows a large, colored mode banner at all times (red = LIVE, blue = PAPER).

---

## 2. Objective function — what "best performance" means

"Maximum profit," "maximum win rate," and "lowest drawdown" conflict: high win rates are easy to get by taking small profits and large losses, which destroys accounts. The Bot optimizes one clear objective:

> **Maximize out-of-sample risk-adjusted return (primary: MAR / Calmar ratio = CAGR ÷ max drawdown; secondary: Sortino), subject to hard constraints: max drawdown ≤ the risk profile's limit, minimum trade count for statistical validity, and positive expectancy after all costs.**

- Win rate is **reported**, never optimized alone. Profit factor and expectancy per trade are reported alongside it.
- All optimization uses costs (commissions, taxes, spread, slippage) measured from the journal, not assumed.
- Any strategy with negative after-cost expectancy over its last N trades is automatically downweighted by the allocator and flagged.

---

## 3. Architecture

```
Control:  Web dashboard · Mobile-friendly UI · Telegram · CLI · TradingView/webhook signals
                                   │
                         Command Gateway (auth, 2FA, rate limit, audit, injection filter)
                                   │
      ┌────────────────────────────┼─────────────────────────────┐
      ▼                            ▼                             ▼
  AI Layer (Claude)         Strategy Engine                 Learning Loop
  review · reflect · Q&A    plugins, same code live/bt      journal→regime→allocate→tune→promote
      │                            │ signals                     │ (never touches risk limits)
      └──────────────► ┌───────────────────────┐ ◄──────────────┘
                       │      RISK ENGINE      │  deterministic · signed limits · fail-closed
                       └───────────┬───────────┘
                                   ▼
                       Execution / OMS (state machine, idempotency, slicing, reconciliation)
                                   ▼
                       Market Rules Layer (per-exchange lot/tick/band/session/short rules)
                                   ▼
                       Broker Adapters (unified interface, one per broker/gateway)
Data layer · Instrument master · FX service · Exchange calendars · Journal DB · Metrics/alerts
```

**Stack defaults:** Python 3.12, `asyncio`, `pydantic` v2, `Decimal` for all prices/quantities/money (never float), PostgreSQL (SQLite for single-user installs), FastAPI, React or HTMX dashboard, Docker Compose, `pytest` + `hypothesis`, `structlog` JSON logs, Prometheus metrics.

> **As built.** The dashboard is FastAPI with a dependency-free JavaScript front end (no React/HTMX build step; DECISIONS 91). PostgreSQL support is schema-tested only (`tests/test_postgres_schema.py`); a server is needed to run it live. Prometheus metrics are served at `/metrics` on the dashboard, behind a bearer token (`bot/interfaces/metrics.py`; off unless the secret `metrics_token` is set).


**Repo layout:**
```
bot/core/          domain models (Instrument, Order, Fill, Position, Signal, Money)
bot/brokers/       base.py + one package per adapter
bot/markets/       per-exchange rule packs (india/, us/, eu/, uk/, jp/, hk/, au/, ca/, crypto/ …)
bot/data/          feeds, cache, instrument master, FX, calendars
bot/strategies/    plugin strategies
bot/risk/          risk engine, profiles, limit schema, signer
bot/oms/           order state machine, slicer, reconciliation, recovery
bot/ai/            LLM client, prompts, tools, memory, injection guard
bot/learning/      analytics, regime model, allocator, optimizer, promotion pipeline
bot/backtest/      event-driven engine, fill models, reports
bot/interfaces/    dashboard, telegram, cli, webhooks
bot/compliance/    jurisdiction hooks, algo tagging, audit export
bot/licensing/     license keys, tiers, seller ceilings
tests/ docs/ deploy/
```

---

## 4. Global market coverage

### 4.1 Broker adapters
One interface (`brokers/base.py`), every adapter passes the same contract test suite against its paper/sandbox environment.

```python
class BrokerAdapter(Protocol):
    name: str
    capabilities: set[Capability]  # EQUITY, ETF, OPTIONS, FUTURES, FX, CFD, CRYPTO, BONDS,
                                   # SHORTING, BRACKET, OCO, TRAILING, ICEBERG, PAPER, FRACTIONAL
    async def connect(self) -> None
    async def health(self) -> HealthStatus
    async def account_summary(self) -> AccountSummary          # equity, cash, margin, currency
    async def positions(self) -> list[Position]
    async def open_orders(self) -> list[Order]
    async def place_order(self, req: OrderRequest) -> OrderAck  # req carries client_order_id
    async def modify_order(self, broker_order_id: str, changes: OrderChanges) -> OrderAck
    async def cancel_order(self, broker_order_id: str) -> None
    async def order_status(self, client_order_id: str) -> Order | None   # used for idempotent retries
    async def stream_fills(self) -> AsyncIterator[Fill]
    async def stream_quotes(self, instruments: list[Instrument]) -> AsyncIterator[Quote]
    async def history(self, inst: Instrument, tf: Timeframe, start, end) -> DataFrame
    async def instrument_master(self) -> list[InstrumentSpec]   # lot, tick, expiry, multiplier
```

| Coverage | Adapter / gateway | What it unlocks |
|---|---|---|
| Global multi-asset | **Interactive Brokers** (TWS / IB Gateway via `ib_async`) | ~150 markets in 30+ countries: US, Canada, UK, EU, Switzerland, Nordics, Japan, Hong Kong, Singapore, Australia, India (IBKR India), Mexico, and more |
| Global multi-asset | **Saxo OpenAPI** | Broad European/Asian equities, FX, CFDs |
| Forex/CFD worldwide | **MetaTrader 5** (`MetaTrader5` package, Windows/Wine) and **cTrader Open API** | Hundreds of retail FX/CFD brokers globally |
| Forex | **OANDA v20** | FX majors/minors with practice accounts |
| Crypto worldwide | **CCXT** (Binance, Coinbase, Kraken, Bybit, OKX, Bitget, KuCoin, …) | 100+ exchanges, spot and perpetuals |
| US | **Alpaca**, **Charles Schwab** (`schwab-py`), **Tradier**, **Tradovate** (futures) | US equities, options, futures |
| **India** | **Zerodha Kite Connect**, **Upstox**, **Angel One SmartAPI**, **Fyers**, **Dhan**, **ICICI Breeze**, **Kotak Neo** | NSE, BSE, MCX; cash, F&O, currency, commodities |
| Signals in | **TradingView** webhooks (HMAC-signed) | Any TradingView alert becomes a signal that still passes the Risk Engine |

Build an **Adapter SDK** (template + contract tests + docs) so new regional brokers can be added in a day. This is how "every market" stays true as customers ask for new brokers.

> **As built.** Every adapter in the table exists and passes its contract tests against a fake transport; the live contract suite is skipped, with the missing variables named, wherever no sandbox credentials exist. The Fyers, Saxo and Schwab adapters were written from partly unreadable documentation and are marked UNVERIFIED in `docs/brokers/`. Task 7 re-read the current documentation for Tradovate (market-data WebSocket), ICICI Breeze (history) and Alpaca (crypto data, option chains).


### 4.2 Market rules layer (per-exchange rule packs)
Every order is validated and normalized by the rule pack for its exchange **before** the Risk Engine and again before sending. Rule packs load from data files refreshed daily, not hardcoded constants.

Each pack defines: trading sessions and auctions (pre-open, continuous, closing), holidays and half-days, tick size tables (including price-dependent ticks), lot/board-lot sizes, price bands/circuit limits, short-selling rules, settlement cycle, order types supported, max order size / freeze quantities, currency, and fee/tax model.

Required packs at launch: **India (NSE, BSE, MCX)**, US (NYSE, Nasdaq, CME, CBOE), UK (LSE), EU (Xetra, Euronext), Japan (TSE), Hong Kong (HKEX), Australia (ASX), Canada (TSX), Singapore (SGX), Crypto (24/7 venues), Forex (24/5).

> **As built.** All listed packs exist as data files with sources and validity dates; fee files exist for every equity pack and the bot warns before fee data ends (US: 2026-12-31). Tokyo includes the yen daily-limit table and the short-sale price rule; Hong Kong the spread table after the 2026 reduction. The short-sale price test is rule data (`short_sale_trigger_pct`, `short_sale_price_test`). The numbers need the seller's review before sale (`SELLING_CHECKLIST.md`). Every order is also checked structurally against its pack immediately before it is sent (G-13), except that a rule which *cannot be checked* never blocks a reduce-only order (DECISIONS 97).


### 4.3 India — first-class support
- **Segments:** NSE/BSE cash (CNC delivery, MIS intraday), NSE/BSE F&O (index and stock), MCX commodities, currency derivatives.
- **Instrument master:** download each broker's daily instrument file at startup; lot sizes, expiries, strikes, and tick sizes come from it. Never hardcode lot sizes or expiry weekdays — exchanges revise them.
- **Freeze quantity:** orders above an instrument's freeze limit are auto-sliced (§9.3) or rejected.
- **Price bands / circuits:** respect cash-market circuit filters and F&O dynamic price bands; the OMS never places limit orders outside the band; strategies are told when a stock is locked at a circuit so they don't chase.
- **MIS auto square-off:** close intraday positions before the broker's auto square-off time (configurable per broker, default 10 minutes earlier) to avoid penalty charges.
- **Shorting:** intraday cash shorts only (MIS); no overnight cash shorts (SLB not supported in v1).
- **Settlement:** T+1; track unsettled funds so the Bot never places orders against cash it doesn't have.
- **Costs:** full fee model per broker and segment — brokerage, STT/CTT, exchange transaction charges, SEBI fees, stamp duty, GST, DP charges — loaded from a versioned config file the seller updates when rates change.
- **Daily session tokens:** Indian broker access tokens typically expire daily. Implement a morning re-login flow the **customer** completes (dashboard or Telegram link). Do not store the customer's broker password or automate their login in ways the broker's terms prohibit.
- **SEBI retail algo framework compliance:** tag every order with the broker-provided Algo-ID/strategy ID; enforce static-IP operation; keep orders-per-second below the self-registration threshold unless the customer's registration allows more (configurable, default well below it); retain audit logs for 5 years; export white-box strategy documentation. See §11.

### 4.4 Multi-currency
- FX service converts all P&L, exposure, and limits to the customer's **base currency** using live rates.
- Risk limits are defined in base currency and percentage of equity.
- Cross-currency exposure is itself a risk bucket (§8.3).

---

## 5. Data layer
- Normalized quotes and OHLCV per adapter; Parquet cache with gap detection and repair.
- **Stale data guard:** every quote carries exchange timestamp and receive timestamp; data older than a configurable threshold (default 5 s intraday) marks the instrument untradeable until fresh.
- Corporate actions (splits, dividends, bonuses, rights) applied to history; survivorship-bias-free universes for backtests where the data source allows.
- Optional external sources behind one interface: FMP, Polygon, QuiverQuant, Alpha Vantage, TrueData / Global Datafeeds (India), broker-native data.
- Exchange calendars via `exchange_calendars` / `pandas_market_calendars`, overridden by rule-pack data.
- Economic/event calendar (central bank decisions, CPI, budget day in India, earnings) used by the Risk Engine's event blackout (§8.3).

> **As built.** A bundled calendar (Fed, BLS, ECB, BoE, BoJ, RBI, India budget; to 2026-12-31) is layered with the customer's `data/events.yaml`; an ended calendar fails closed for new entries (DECISIONS 94). Earnings are not bundled. External sources: Polygon (now Massive) and Alpha Vantage are implemented from current documentation, FMP is daily-history only (documentation could not be fetched; intraday refused), QuiverQuant is alternative data only, and **TrueData is not implemented** (its API documentation is not public; DECISIONS 98). Splits and bonuses are applied by a corporate-action runner from a customer file or adapter feed.


---

## 6. Strategy engine
- Plugin interface: `on_bar`, `on_quote`, `on_fill`, `on_session_open/close`, `parameters() -> ParamSpace`, `requirements() -> Requirements` (markets, timeframes, capabilities, min capital).
- Same code path in LIVE, PAPER, SHADOW, and BACKTEST.
- Strategies output **signals with a stop and a target**, never raw orders. Sizing belongs to the Risk Engine.
- Ship a diversified strategy library, each with documentation, walk-forward reports, and suitable markets:
  1. Trend following (multi-timeframe MA + ATR trailing stop) — futures, FX, crypto, index ETFs
  2. Mean reversion (RSI-2 / Bollinger on liquid large caps) — US, India cash, EU
  3. Opening-range breakout with volume filter — India index futures, US equities
  4. Cross-sectional momentum rotation (weekly) — ETF and large-cap universes
  5. Volatility-targeted index core — any market, low turnover
  6. Pairs / statistical arbitrage (cointegration) — same-sector equities
  7. Options premium selling with defined risk (spreads only, no naked short options) — US and India index options; disabled by default, requires the Aggressive profile and explicit opt-in
  8. AI-assisted swing: rule-based candidates, Claude review, Risk Engine sizing
- Combining uncorrelated strategies is the main tool for lowering drawdown; the allocator (§7.3) and correlation limits (§8.3) enforce it.

> **As built.** Strategy 7 (option spreads) is executable but **opt-in, live-only and Aggressive-profile-only** (the stricter of §6.7 and §8.2; DECISIONS 100): registry status `opt_in`, never offered by the wizard, cannot be backtested (no historical option data), Alpaca is the only adapter that lists option contracts so far, and a spread is opened as a pair, long leg first (DECISIONS 95, 96). Strategy 8's Claude review is opt-in per strategy and on by default for `ai_swing` when the AI layer is enabled (DECISIONS 92). Circuit locks are visible to strategies, which are told not to chase (`MarketView`).


---

## 7. Self-learning loop (premium feature)

The Bot improves only through **measured, gated, reversible** changes. It may tune strategy parameters and allocation; it may **never** modify risk limits, risk profiles, or seller ceilings.

### 7.1 Trade journal and attribution
Store per trade: strategy + version, parameters hash, market, regime label, signal time vs order time vs fill time, expected vs actual fill (slippage), all costs, MAE/MFE, holding time, AI verdict and thesis, exit reason, P&L in instrument and base currency.
Nightly analytics per strategy × market × regime: expectancy, win rate, payoff ratio, profit factor, Sharpe, Sortino, MAR, max drawdown, slippage drift, cost drag.

### 7.2 Regime detection
Explainable daily regime label per market: trend strength (e.g., ADX / slope) × volatility percentile, optionally a 2–4 state Hidden Markov Model. Stored on every bar and trade.

### 7.3 Allocation
Thompson-sampling (or similar) bandit over strategies, conditioned on regime, using after-cost risk-adjusted returns. Constraints: per-strategy cap, minimum floor to keep collecting evidence, max allocation change per week, correlation penalty.

### 7.4 Parameter re-optimization
Weekly walk-forward optimization per strategy and market. Mandatory overfitting defenses:
- Minimum trade count before results count.
- Score parameter **neighborhoods** (plateaus), not single best points.
- Compute Deflated Sharpe Ratio and Probability of Backtest Overfitting; reject candidates above a threshold.
- Out-of-sample must be at least 30% of the evaluation window.
- Use measured costs and slippage.

### 7.5 AI lesson distillation
Monthly, Claude reads reflection memory and proposes candidate rule changes (plain language + code diff + expected effect). Candidates enter the promotion pipeline; they are never deployed directly.

### 7.6 Promotion pipeline
```
candidate → walk-forward backtest → SHADOW alongside LIVE (≥ N signals or ≥ M weeks)
         → customer approval in dashboard → LIVE at ramp size (§1.2) → full size
```
- Advance only if it beats the incumbent on out-of-sample MAR without a worse max drawdown.
- Every version is immutable and tagged; one-click rollback.
- **Auto-demotion:** live drawdown > 1.5× backtested max, or expectancy turning negative over the last N trades → revert to last good version, alert customer.

> **As built.** The running bot wires the loop end to end: configured strategies become the first live versions, the runner follows version changes without a restart, a shadow runner scores SHADOW candidates on live bars, the weekly job gets an evaluator over broker history, and the nightly allocation halves and flags any strategy with negative after-cost expectancy (G-05, G-06, G-07). Trades are recorded as whole round trips with every §7.1 field. Shadow results ignore costs beyond the stop-before-target rule (`docs/learning.md`).


---

## 8. RISK ENGINE (the core of the product)

### 8.1 Design rules
- **Deterministic code only.** No LLM calls inside the Risk Engine.
- **Fail closed.** Any exception, missing data, stale quote, or unknown state → reject the order and alert. Never "allow by default."
- **Single chokepoint.** The OMS accepts orders only from the Risk Engine, enforced in code (orders carry a Risk Engine approval token the OMS verifies; direct adapter calls from strategies or AI are impossible by design and covered by tests).
- **Signed limits.** Limits live in `risk_limits.yaml`. On save, the dashboard signs the file (HMAC with a key held in the OS keychain). The Bot refuses to trade if the signature doesn't match. The learning loop and AI have no write access.
- **Seller ceilings.** The license encodes absolute maximums (e.g., max risk per trade, max leverage, max daily loss) that customers cannot exceed even by editing config. This protects customers and limits the seller's liability.
- **Every decision logged** with inputs, the rule that fired, and the result.

### 8.2 Risk profiles (customer-selectable)
| Setting | Conservative | Balanced (default) | Aggressive |
|---|---|---|---|
| Risk per trade (% equity at stop) | 0.25% | 0.5% | 1.0% |
| Max daily loss → halt new entries | 1% | 2% | 3% |
| Max weekly loss → halt until next week | 2.5% | 4% | 6% |
| Max drawdown from equity peak → full stop, manual re-arm | 8% | 12% | 20% |
| Max gross exposure (× equity) | 1.0× | 1.5× | 2.5× |
| Max leverage (margin products) | 2× | 3× | 5× |
| Max open positions | 8 | 12 | 20 |
| Max per instrument (% equity notional) | 10% | 15% | 25% |
| Max per sector / correlated cluster | 25% | 35% | 50% |
| Options strategies | off | spreads only | spreads only |

> **As built.** §6.7 says the options strategy requires the Aggressive profile, while this table also lists "spreads only" for Balanced. The stricter reading is applied: the runner refuses an option spread under any profile but Aggressive, and the Risk Engine keeps options off for Conservative (DECISIONS 100).

Customers may customize within seller ceilings. Values are defaults; document the reasoning in `docs/risk.md`.

### 8.3 Checks, by layer
**Pre-trade (every order):**
1. Mode and kill-switch state allow trading
2. Instrument whitelisted, tradeable now (session, not halted, not in circuit lock, data fresh)
3. Market rules pass: tick size, lot size, price band, freeze qty, order type supported, short-sale permitted
4. Signal has a stop; stop distance sane (not zero, not beyond N× ATR)
5. Position size = (equity × risk%) ÷ (stop distance × multiplier × FX), rounded **down** to lot size; if rounding gives zero lots → reject (never round up risk)
6. Resulting per-instrument, per-sector, per-currency, gross, and net exposure within limits
7. Margin check: required margin (broker's estimate where available) ≤ available margin × safety factor (default 80%)
8. Cash/settlement check (T+1 unsettled funds, no buying with unsettled cash where not allowed)
9. Fat-finger: limit price within X% of last trade / mid; notional ≤ Y% of equity; quantity ≤ Z% of average daily volume
10. Order rate: per-second and per-minute caps (also enforces jurisdiction OPS limits)
11. Duplicate guard: no identical order (same instrument, side, qty, strategy) within N seconds
12. Event blackout: no new entries within configurable windows around high-impact events for affected markets
13. Correlation check: new position's correlation with existing book doesn't push cluster exposure over limit

**In-trade (continuous):**
- Every position has a live protective stop: native bracket/OCO where supported; otherwise a synthetic stop managed by the OMS with a heartbeat. If the synthetic-stop process dies, the watchdog flattens that position.
- Trailing-stop and time-stop management per strategy rules.
- Gap handling: if price opens beyond the stop, exit at market immediately (configurable limit-with-offset for illiquid instruments).
- Margin monitor: if margin usage exceeds warning level, block new entries; at critical level, reduce largest-risk positions first.

**Portfolio / account circuit breakers:**
- Daily loss, weekly loss, and max-drawdown halts from the profile (measured on **equity including unrealized P&L**, in base currency).
- Consecutive-loss breaker: after N consecutive losses in one strategy, pause that strategy for the day.
- Volatility breaker: if market volatility spikes above a percentile threshold, cut new position sizes by half.

**System-level:**
- Heartbeats for data feeds, broker connections, OMS, and Risk Engine. Missing heartbeat → block new orders; prolonged outage → alert; configurable auto-flatten.
- Clock drift check.
- Reconciliation mismatch → halt that adapter.

> **As built.** A reduce-only protective exit passes the circuit breaker's cool-off, an "unreachable" reconciliation flag and a silent market-data feed; a real position mismatch or an authentication block still stops it (DECISIONS 93). Heartbeats for the stop watchdog tick every 2.5 s, independent of the 45 s OMS cycle (BUG-051: before this fix the heartbeat lapsed about three quarters of the time and exits were refused). An outage monitor raises prolonged-outage alerts on its own timer and can auto-flatten (off by default). The margin monitor closes the largest-risk position first at critical margin and closes a spread as a pair, short leg first (BUG-048). The consecutive-loss breaker is fed per round trip.


### 8.4 Kill switch
Available from dashboard, CLI, Telegram `/kill`, and a local hotkey. Two actions: **Freeze** (cancel all open orders, block new orders) and **Flatten** (Freeze + close all positions at market, respecting market rules and slicing). Must complete across all adapters within 5 seconds in tests. Re-arming requires dashboard login + 2FA.

### 8.5 Risk Engine tests (must all pass before any LIVE code path is enabled)
- Property-based tests: for random equity/stop/price/lot inputs, computed risk never exceeds the limit.
- Adversarial suite: oversize, wrong tick, outside band, missing stop, zero stop distance, stale quote, duplicate, runaway loop (1,000 orders/second), negative prices (some futures), NaN/None fields, currency mismatch, halted instrument, after-hours order — 100% rejected.
- Chaos tests: kill the Risk Engine process mid-order, drop the broker connection, corrupt the limits file → system fails closed every time.

---

## 9. Execution / OMS

### 9.1 Order state machine
`PENDING_RISK → APPROVED → SUBMITTING → ACKNOWLEDGED → PARTIALLY_FILLED → FILLED | CANCELLED | REJECTED | EXPIRED`, plus `UNKNOWN` for ambiguous states. Every transition is persisted **before** the side effect it describes (write-ahead).

### 9.2 Idempotency and retries
- Every order has a unique `client_order_id` generated and persisted before submission.
- On timeout or connection loss after submit: **query `order_status` by client_order_id before any retry.** Never resubmit blindly.
- Exponential backoff with jitter; circuit breaker per adapter.

### 9.3 Smart order handling
- Auto-slice orders above exchange freeze quantities or a % of average volume; slices tracked as children of one parent.
- Limit-first execution with configurable chase logic; market orders only for exits and kill switch, with protection where the venue supports it.
- Bracket/OCO emulation when the broker lacks native support.

> **As built.** Option spreads are the one multi-leg order: the long leg first, the short leg only after the long has filled, closed short leg first, guarded as a pair (no per-leg stop), and repaired on restart (`bot/oms/spreads.py`; DECISIONS 96; BUG-046).


### 9.4 Reconciliation and crash recovery
- Every 30–60 s: compare internal positions and open orders with the broker. Mismatch → halt that adapter, alert, show a resolution screen.
- On startup (including after a crash): load persisted state, pull broker state, reconcile, **adopt or cancel orphan orders** according to config, rebuild synthetic stops for every open position **before** accepting new signals.
- Fills that arrive while disconnected are recovered from the broker's execution history on reconnect.

---

## 10. Backtester
- Event-driven, same strategy + Risk Engine + market rules code as live.
- Fill models: spread, volume-based slippage, partial fills, queue position approximation for limit orders, gap-through-stop fills, per-market full cost models (including Indian taxes and charges).
- No look-ahead: signals computed on bar close execute no earlier than the next bar/tick (unit-tested with a deliberately "leaky" strategy that must fail the test).
- Walk-forward, Monte Carlo trade reshuffling and bootstrap for drawdown distributions, parameter-sensitivity heatmaps.
- Report (HTML + PDF): equity curve, drawdown, monthly returns, trade list, all metrics from §7.1, in-sample vs out-of-sample clearly separated, cost breakdown.

---

## 11. Compliance module
Hooks and tooling, not legal advice. Config field `jurisdiction` (customer) plus `seller_jurisdictions` (license).
- **India:** Algo-ID/strategy ID tagging on every order; static IP enforcement and setup guide; OPS limiter; 5-year audit retention; white-box strategy documentation export; broker-side algo registration workflow documented in `docs/india-compliance.md`. The seller must complete exchange empanelment (through a broker) before selling to Indian customers, and a black-box offering additionally requires SEBI Research Analyst registration — list this in `SELLING_CHECKLIST.md`.
- **US:** pattern-day-trader (or its current replacement rule) checks for small margin accounts; short-sale restriction (SSR) and limit-up/limit-down halt awareness; wash-sale tagging in tax exports.
- **EU/UK:** product eligibility flags for retail (e.g., instruments retail clients can't buy under local rules) surfaced from the broker's rejects and a configurable blocklist.
- **China Stock Connect / other restricted markets:** rule packs mark no-day-trading (T+1) and daily price limits.
- **All:** exportable audit trail (orders, modifications, cancels, risk decisions, AI verdicts, parameter versions), tax-lot CSV export, data retention settings.

---

## 12. AI layer (Claude)
Claude is advisory and never in the order path.
1. **Trade reviewer** (opt-in per strategy): returns strict JSON `{decision: approve|reject|reduce, confidence, thesis, invalidation}`. Timeout (default 10 s) or malformed output twice → skip the trade.
2. **Reflection writer:** after each closed trade and end of day, stores a structured lesson tagged by strategy/market/regime.
3. **Research assistant:** portfolio Q&A over journal and account data.
4. **Natural-language control:** maps user text to typed, whitelisted commands; any command that trades or changes settings requires a confirm button.

**Model routing (config-driven, customer supplies their own API key):**
- Command parsing, headline tagging, daily summaries → Claude Haiku 4.5
- Trade reviews and reflections → Claude Sonnet 5.5
- Monthly lesson distillation → Claude Opus 5.5

**Token efficiency:** only call the AI on rule-filtered candidates, never per bar; prompt caching for static system prompts; Batch API for nightly/monthly jobs; retrieve top 5–10 lessons only; summarized features instead of raw bars; short JSON outputs; per-day token budget with graceful degradation (skip AI review, don't block trading).

**Prompt-injection defense:** news, webhook payloads, Telegram text, and any external content are untrusted data — delimited, labelled as data, and unable to change settings or cause orders. Tested with injection fixtures.

> **As built.** The reviewer and the reflection loop run inside the bot (a lesson per closed trade, a daily summary; lessons persist on disk). An AI review that fails, times out or runs out of budget skips the *trade*, never the Risk Engine. Bot-initiated actions are audited with the source `system`.


---

## 13. Control surfaces
- **Dashboard (responsive, works on phone):** mode banner, equity and P&L in base currency, positions by broker/market, risk-limit utilization gauges, circuit-breaker status, strategy allocation, journal browser, backtest runner, promotion pipeline with approve/reject, compliance exports, kill switch.
- **Telegram:** whitelisted user IDs, `/status /pnl /positions /risk /pause /resume /freeze /kill /login /ask`; trade/settings commands need inline confirm with 60 s expiry; push alerts for fills, breaker trips, reconciliation issues, token expiry, preflight failures; daily and weekly reports.
- **CLI:** full parity with the dashboard.
- **Webhooks:** HMAC-signed, timestamped, replay-protected.
- **Notifications:** email and Telegram; optional SMS via customer-provided provider.

> **As built.** Fills are pushed to every configured channel. The dashboard API and the local control socket have a per-address / per-user request rate limit (default 60 per minute, configurable; 0 disables).


---

## 14. Security
- Secrets in OS keychain / Docker secrets / env; never in code, logs, DB plaintext, or LLM prompts (tested with canary secrets).
- Dashboard: password + TOTP 2FA, HTTPS, session timeout, IP allowlist option.
- Broker sockets bound to localhost; crypto API keys with withdrawals disabled (preflight checks key permissions where the exchange exposes them).
- Encrypted DB backups; `pip-audit` and dependency pinning in CI; signed release artifacts.

> **As built.** `bot backup create|list|verify|restore` and a daily loop make encrypted SQLite backups (AES-256-GCM in authenticated chunks, scrypt key from the secret `backup_passphrase`); PostgreSQL installs use `pg_dump`. One dependency advisory with no upgrade path (multidict, via `ccxt`) is mitigated and listed explicitly in the audit (BUG-049, DECISIONS 99).


---

## 15. KNOWN BUG CLASSES — mandatory fixes and tests
Every item below needs code that prevents it and a test that proves it. Track status in `docs/bug-matrix.md`.

| # | Bug class | Required fix |
|---|---|---|
| 1 | Float rounding in prices/money | `Decimal` everywhere; tick rounding via rule pack; ban `float` in core via lint rule |
| 2 | Duplicate orders after timeout/retry | Persisted client_order_id + status query before retry (§9.2) |
| 3 | Look-ahead bias in backtests | Next-bar execution, leaky-strategy test |
| 4 | Survivorship bias | Point-in-time universes where available; warn in report when not |
| 5 | Timezone and DST errors | All internal times UTC; exchange-local conversion only in rule packs; DST transition tests for US/EU/AU |
| 6 | Wrong lot/tick/expiry after exchange revisions | Daily instrument master refresh; no hardcoded values; preflight check |
| 7 | Orders outside price bands / circuit | Rule-pack validation + OMS clamp |
| 8 | Freeze-quantity rejections | Auto-slicing with parent/child tracking |
| 9 | Partial fills leaving unprotected quantity | Stop quantity always tracks filled quantity; tested with fragmented fills |
| 10 | Orphan orders after crash | Startup reconciliation adopts/cancels (§9.4) |
| 11 | Lost synthetic stops after restart | Stops rebuilt before new signals; watchdog |
| 12 | Stale data trading | Freshness guard marks instruments untradeable |
| 13 | Rate-limit bans | Token-bucket per adapter per endpoint, from docs |
| 14 | Reconnect storms | Backoff with jitter, single reconnect owner per adapter |
| 15 | Token/session expiry mid-day | Expiry tracking, early alert, block new orders, keep stops alive where broker-native |
| 16 | IBKR daily restart / pacing violations | Scheduled reconnect around restart window; historical-data pacing queue |
| 17 | MIS auto square-off penalties (India) | Configurable early exit before broker cutoff |
| 18 | Trading on unsettled funds | Settlement-aware cash ledger |
| 19 | Currency mix-ups in P&L/limits | Money type carries currency; FX conversion only via FX service; type checks |
| 20 | Corporate action breaking positions/stops | Detect splits/bonuses; adjust stops and history; alert |
| 21 | Expiry-day surprises (physical settlement, auto-exercise) | Close or roll derivatives N days before expiry per config; India stock F&O physical settlement handled |
| 22 | Holiday/half-day miscalculation | Calendar + rule pack; preflight verifies today's session |
| 23 | Negative or zero prices | Validation allows negatives only where the instrument supports them; zero rejected |
| 24 | Race conditions between strategies on same instrument | Per-instrument lock in OMS; net position awareness |
| 25 | Clock drift | NTP check in preflight and hourly |
| 26 | Memory/CPU leaks in long runs | 14-day soak test with resource monitoring |
| 27 | Log/DB growth filling disk | Rotation, retention, disk-space preflight |
| 28 | Paper/live state leakage | Separate DBs and ID namespaces; test |
| 29 | AI hallucinated tickers/quantities | AI outputs validated against instrument master and Risk Engine; never trusted directly |
| 30 | Prompt injection via external text | Injection guard + fixtures (§12) |

---

## 16. Commercial packaging (what makes it worth a premium price)
- **Installer:** one-command Docker Compose for Linux/macOS/Windows, plus a VPS guide (static-IP providers for India) and a small-PC/Mac mini guide.
- **First-run wizard:** broker connect → preflight → risk profile → strategy selection → go live (or switch to paper).
- **Licensing:** signed license keys, machine binding with transfer allowance, offline grace period, seller ceilings (§8.1), tiers:
  - *Standard:* 1 broker, core strategies, dashboard, Telegram
  - *Pro:* all adapters, full strategy library, learning loop, AI layer
  - *Enterprise / white-label:* branding, multi-account, priority support

> **As built.** Tiers are enforced when a LIVE bot starts: brokers are counted by adapter type, a second account of the same broker needs the multi-account feature (`max_accounts` per broker), and the strategy, learning and AI features are checked against the license; every violation is listed together. PAPER is unrestricted. White-label currently means the licensed product name on the dashboard.

- **Reports customers love:** daily and weekly PDF/Telegram reports, monthly performance statement, tax-lot export.
- **Docs site:** per-broker quick-starts (including every Indian broker), risk guide, strategy explanations, troubleshooting, FAQ, video-script outlines.
- **Transparency pack:** reproducible walk-forward reports with out-of-sample periods labelled; a dated live or paper track record from the seller's own account.
- **Legal files:** commercial EULA, `DISCLAIMER.md` (no investment advice, no guaranteed returns, past performance does not predict future results, customer is responsible for their trades, their account, and compliance in their jurisdiction), privacy notice, opt-in telemetry only.
- **Updates:** signed releases with changelog; updates never apply automatically while positions are open in LIVE; rollback supported.
- **Marketing copy rule:** no promised returns, win rates, or "risk-free" language anywhere in code, UI, docs, or generated marketing material. Describe features, risk controls, and verified historical results with dates and disclaimers.

---

## 17. Build milestones
1. **Foundation:** repo, domain models with `Decimal` and `Money`, config, journal DB, logging, CI, lint rules.
2. **Market rules layer + instrument master** for India and US first, then the rest.
3. **Risk Engine** with profiles, signing, seller ceilings, and the full test suite in §8.5.
4. **OMS:** state machine, idempotency, slicing, reconciliation, crash recovery.
5. **First adapters:** Zerodha Kite, IBKR, Alpaca — contract tests on paper/sandbox.
6. **Backtester** + strategy library + reports.
7. **Live Preflight, wizard, mode handling, ramp-up, kill switch.**
8. **Dashboard, Telegram, CLI, webhooks.**
9. **AI layer** with routing, token budget, injection guard.
10. **Learning loop** with promotion pipeline and rollback.
11. **Remaining adapters** (other Indian brokers, MT5, cTrader, OANDA, Saxo, Schwab, Tradier, Tradovate, CCXT) + Adapter SDK.
12. **Compliance module + audit exports.**
13. **Packaging:** installer, licensing, docs, legal files, reports.
14. **Hardening:** go through §15 line by line; 14-day continuous soak across ≥ 4 adapters in paper mode plus a small-size live validation on the seller's own account; fix everything found.

---

## 18. Acceptance criteria (release blockers)
- [ ] Fresh install → live preflight passing in under 20 minutes with the quick-start.
- [ ] Every adapter passes the contract suite.
- [ ] Every row in §15 has a passing test.
- [ ] Risk Engine adversarial and chaos suites: 100% pass; fails closed.
- [ ] Computed risk never exceeds limits (property tests, 100k cases).
- [ ] Kill switch flattens across all adapters in < 5 s.
- [ ] Crash at any point in the order lifecycle → restart recovers with zero duplicate orders and every open position protected.
- [ ] Backtest vs paper for the same period within documented tolerance.
- [ ] Learning loop and AI cannot modify risk limits or ceilings (tested).
- [ ] Injection fixtures cause zero orders or config changes.
- [ ] No secrets in logs/prompts (canary test).
- [ ] 14-day soak: no memory growth trend, no unreconciled state.
- [ ] Zero return guarantees in any text.

> **Status.** The boxes are left unticked on purpose: evidence for each criterion, what passed, and what is blocked (the 14-day soak, the live validation, broker sandboxes) is in `RELEASE_READINESS.md`, not in this file.


---

## 19. Deliverables
Source code, full test suite, Docker deployment, dashboard, Telegram bot, CLI, Adapter SDK, market rule packs, strategy library with reports, docs site, `DECISIONS.md`, `docs/bug-matrix.md`, `DISCLAIMER.md`, `LICENSE` (EULA), `SELLING_CHECKLIST.md` (per-jurisdiction steps the seller must complete, including India empanelment and registration), and release scripts.

**Start with Milestone 1.** After each milestone, report what was built, test results, open risks, and the next step.

---

## Appendix A — As-built index (added after Task 7)

| Where | Requirement | As built | Reference |
|---|---|---|---|
| §3 | React or HTMX dashboard | FastAPI + plain JavaScript | DECISIONS 91 |
| §3 | Prometheus metrics | `/metrics`, bearer token | SPEC_GAPS G-01 |
| §5 | Event calendar | bundled to 2026-12-31, ended calendar fails closed | DECISIONS 94 |
| §5 | TrueData | not implemented (documentation not public) | DECISIONS 98 |
| §6.7 | Option spreads | opt-in, live only, Alpaca only, not backtestable | DECISIONS 95, 96 |
| §6.7 / §8.2 | Spreads: Aggressive profile (§6.7) vs "spreads only" for Balanced (§8.2) | the stricter applies: Aggressive only | DECISIONS 100 |
| §6.8 | Claude review | opt-in per strategy; on for `ai_swing` | DECISIONS 92 |
| §8.3 | Protective exits during an outage | pass the circuit cool-off and "unreachable" flags | DECISIONS 93 |
| §8.3 | Pre-send rule check | cannot-check never blocks a reduce-only order | DECISIONS 97 |
| §8.3 | Heartbeats | stop watchdog ticks every 2.5 s | BUG-051 |
| §14 | Encrypted backups | SQLite built in; PostgreSQL via `pg_dump` | SPEC_GAPS G-02 |
| §14 | Dependency audit | one explicit, mitigated exception | BUG-049, DECISIONS 99 |
| §16 | Tiers | enforced at LIVE start-up; accounts per broker | SPEC_GAPS G-20 |
| §17.14, §18 | 14-day soak, live validation | blocked on the seller's hardware and account | RELEASE_READINESS.md |

