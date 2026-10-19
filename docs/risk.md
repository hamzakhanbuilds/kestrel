# Risk Engine

The Risk Engine (`bot/risk`) is the single gate every order passes. It is deterministic (no AI, no
network, no randomness in a decision), it fails closed (anything missing, stale, non-finite or
unexpected → **reject** and alert), and it cannot be changed by the AI layer, the learning loop or a
strategy. This page describes every check, every limit, the reasoning behind the defaults, how
customers change limits, what each breaker does, and the approval-token contract the OMS relies on.

> Nothing here is a promise of returns. Risk limits bound losses from *individual rules*; markets can
> gap through stops, brokers can fail, and a diversified book can still lose money.

## 1. How an order is decided

```
Signal (with stop) ──► RiskEngine.evaluate(signal, context) ──► Decision
                                                                  ├─ approved → ApprovedOrder(s) + token ──► OMS ──► verify_approval() ──► broker
                                                                  └─ rejected → reason, rule, alert (for faults)
Every decision (inputs, each check's result, sizing math, outcome) is written to the journal.
If the journal write fails, the decision becomes a rejection.
```

The `RiskContext` holds everything the engine reads: the reconciled account snapshots, the book, working
orders, the instrument spec, the latest quote and its freshness verdict, market state (halt, circuit,
bands), the FX service's cached rates, the event calendar, ATR, average daily volume, the volatility
percentile, the clock-drift check, and so on. The engine fetches nothing itself, which is why a
decision can be replayed from the journal.

### Entries: checks in order (first failure rejects)

| # | Check | Rejects when |
|---|---|---|
| 0 | `inputs` | a model fails re-validation (for example, built without validation), or any number anywhere in the inputs is NaN/Infinity |
| 1 | `mode_and_state` | limits unverifiable (signature, schema, seller ceiling, keychain); context mode ≠ engine mode; kill switch not ARMED; clock went backwards, drift check missing/failed/older than 2 h; a heartbeat is missing; the adapter is flagged by reconciliation; account snapshot missing, unreconciled or older than 120 s; equity not convertible to base; a breaker halts entries (daily, weekly, drawdown, strategy pause); margin usage at warning level or above |
| 2 | `instrument` | spec ≠ signal; blacklisted / not whitelisted / not tradable; halted; circuit-locked against the order side; calendar unknown; not in the **continuous** session; in the first/last N minutes (default 5); no fresh quote (freshness guard, both timestamps); average daily volume below the minimum |
| 3 | `market_rules` | the rule pack rejects a provisional one-lot order (tick, band, order type in this session, product, short-sale rule, MIS cut-off …). Freeze quantity is *not* a rejection: the OMS slices. |
| 4 | `stop` | no entry/reference price; stop zero, negative where not allowed, on the wrong side, off the tick grid, closer than `min_stop_ticks` (2) ticks, or farther than `max_stop_atr_multiple` (5) × ATR; ATR unknown |
| 5 | `sizing` | FX to base unavailable/stale; a multiplier outside [0, 1]; quantity rounds down to zero ("position too small for the risk budget"); the sized order fails the full rule-pack validation |
| 6 | `exposure` | after the order (book + working entry orders + this order, in base currency): per-instrument > limit, gross > limit, net > limit, per-sector > cluster limit, per-currency > cap, open positions > limit, leverage (margin products) > limit |
| 7 | `margin` | a margin product without a broker margin estimate, or required margin > available margin × safety factor (0.8) |
| 8 | `cash_settlement` | cash buy needing more than *settled* cash (T+N unsettled proceeds never count; working buy orders are reserved; broker buying power also caps) |
| 9 | `fat_finger` | limit price > 5 % from last/mid; notional > 25 % of equity; quantity > 1 % of average daily volume; no reference price or ADV |
| 10 | `order_rate` | more than 5/second (or the jurisdiction OPS cap, if lower) or 60/minute approvals |
| 11 | `duplicate` | same instrument + side + quantity + strategy approved in the last 10 s |
| 12 | `event_blackout` | a high-impact event for this market/instrument within −30/+15 min; no event calendar configured |
| 13 | `correlation` | the new position plus every held instrument with \|ρ\| ≥ 0.7 (unknown ρ counts as correlated) would exceed the cluster cap |
| 14 | `options` | options switched off in the profile; strategy not opted in; a naked short option (only defined-risk verticals via `evaluate_spread`) |

### Sizing

```
qty = (equity_base × risk% × ramp × volatility × allocator) ÷ (|entry − stop| × multiplier ÷ price_divisor × fx_to_base)
```

rounded **down** to the lot/quantity step. Equity is broker equity **including unrealized P&L**,
converted to base currency, from reconciled snapshots no older than 120 s. The multipliers can only
reduce size (each must be in [0, 1]; a value above 1 is a rejection). Optional fractional Kelly
(capped at 0.25 × Kelly) and volatility targeting can only lower the result.

Every computation runs at 60 digits with explicit rounding: per-unit loss rounds **up**, budget and
quotient round **down**, and the final `qty × per-unit ≤ budget` check rounds the product **up**. A
property test checks 100,000 random cases, and a high-precision property test checks 20,000 cases with
30-digit inputs. The high-precision test exists because an earlier version lost digits outside the
controlled context.

### Exits, flatten and spreads

* `evaluate_exit(request, context)`: for reduce-only orders. It runs `inputs`, `exit_state` (limits,
  mode, kill switch, clock, broker heartbeat, reconciliation), `exit_integrity`, `market_rules`,
  `fat_finger` and `order_rate`. **Breaker halts do not block exits.** `exit_integrity` guarantees an exit
  can never increase or reverse a position: it must be reduce-only, on the closing side, and no larger
  than the position minus exits already working. A property test covers this.
* `evaluate_flatten(request, flatten_context)`: kill-switch orders. Only accepted while the kill switch
  is FLATTENING; runs `inputs`, `exit_integrity` and `market_rules` only. Broken limits, missing
  heartbeats or stale data do not stop a flatten; a closed session does.
* `evaluate_spread(spread, long_ctx, short_ctx)`: defined-risk vertical option spreads. Sized by the
  spread's maximum loss; both legs are approved together (same `group_id`).

## 2. Limits and profiles

Limits live in `risk_limits.yaml` with `risk_limits.yaml.sig` (HMAC-SHA256 of the exact bytes, key in
the OS keychain). The file names a profile and may override individual fields.

| Setting | Conservative | Balanced (default) | Aggressive |
|---|---|---|---|
| Risk per trade (% equity at stop) | 0.25 % | 0.5 % | 1.0 % |
| Max daily loss → halt new entries | 1 % | 2 % | 3 % |
| Max weekly loss → halt until next week | 2.5 % | 4 % | 6 % |
| Max drawdown from peak → full stop, 2FA re-arm | 8 % | 12 % | 20 % |
| Max gross exposure (× equity) | 1.0× | 1.5× | 2.5× |
| Max leverage (margin products) | 2× | 3× | 5× |
| Max open positions | 8 | 12 | 20 |
| Max per instrument (% equity notional) | 10 % | 15 % | 25 % |
| Max per sector / correlated cluster | 25 % | 35 % | 50 % |
| Options strategies | off | spreads only | spreads only |

**Why these defaults.** With 0.5 % risk per trade, four consecutive stop-outs cost about 2 % (the daily
limit), and it takes about 24 consecutive full losses to reach the 12 % drawdown stop. That gives time to
notice a broken strategy long before the account is badly damaged. The daily < weekly < drawdown ordering
is enforced by validation. Per-instrument and cluster caps stop a single name or correlated group from
dominating. Gross exposure is kept below leverage, so in the default profiles the gross check binds
first; the leverage check matters when a customer raises gross above leverage. Conservative disables
options entirely.

Other configurable limits (defaults): fat-finger 5 % price deviation / 25 % notional / 1 % ADV;
5 orders/s and 60/min, plus an optional jurisdiction OPS cap (India's retail algo framework: keep below
the self-registration threshold); duplicate window 10 s; stop sanity 2 ticks to 5 × ATR; margin safety
factor 0.8, warning 70 %, critical 90 %; event blackout −30/+15 min; no-trade windows 5 min after the
open and 5 min before the close; 4 consecutive losses; volatility breaker at the 95th percentile (×0.5);
instrument white/blacklists; minimum ADV; per-currency exposure caps (default 100 % for any non-base
currency); correlation threshold 0.7; equity snapshot max age 120 s; approval-token lifetime 30 s.

### How customers change limits

1. In the dashboard (or with `bot limits --profile ... --set NAME=VALUE`), pick a profile and adjust fields. The dashboard writes the YAML and signs
   it (`bot.risk.signing.write_signed_limits`). Any value above the seller ceiling is refused.
2. Editing the file by hand invalidates the signature. The engine then **approves nothing** until the
   file is re-signed through the dashboard or CLI.
3. Seller ceilings (from the license) can only be tightened by the customer. At load time any value
   above a ceiling makes the whole file invalid; at use time the effective value is always
   `min(customer, ceiling)`.
4. The live ramp-up (half size for the first 10 live trading days, and for 10 days after any strategy
   version change) can be switched off only with `ramp_up_enabled: false` **and** a recorded
   acknowledgment. A license can require it to stay on.

## 3. Breakers

All measured on **equity including unrealized P&L, in base currency**. Each trips at `loss ≥ limit`,
is persisted before it is reported, and survives restarts.

| Breaker | Effect | Clears |
|---|---|---|
| Daily loss | no new entries (exits allowed) | automatically at the next trading day |
| Weekly loss | no new entries | automatically at the next ISO week |
| Max drawdown from high-water mark | full stop for entries; alert | only by a manual **re-arm with 2FA** (the high-water mark restarts at current equity) |
| Consecutive losses (default 4) in a strategy | that strategy paused | next trading day |
| Volatility (≥ 95th percentile, or unknown) | new sizes × 0.5 | when volatility normalises |
| Margin warning / critical | block entries / emit "reduce" actions, largest risk first | when usage falls |
| Missing heartbeat / clock drift / reconciliation mismatch | block orders (on that adapter) | when healthy again |

## 4. In-trade protection

* `ProtectiveStopRegistry`: every open position must have a stop covering its **full** filled quantity.
  Fragmented fills that outgrow the stop raise alerts; uncovered quantity older than the grace period
  (10 s) escalates to FLATTEN; a stop larger than the position is reported (it could flip the book).
* Synthetic stops (`trail_stop`, `check_synthetic_stop`): trailing stops only tighten, time stops exit
  after a holding limit, and a gap through the stop exits at market (or limit-with-offset for illiquid
  instruments). The OMS (Task 3) executes them.

## 5. Kill switch

`KillSwitchController.freeze()` cancels every open order on every adapter concurrently and blocks new
orders. `flatten()` additionally closes every position: a market order, or, where the session refuses
market orders, a marketable limit at the price-band edge. Each flatten order is itself approved by the
Risk Engine. The new state is persisted **before** any side effect; triggering twice is safe; the target
is under 5 s across all adapters. Re-arming requires 2FA (TOTP, RFC 6238, codes single-use).

## 5a. Several accounts (Task 9)

* **One order, one account.** `OrderRequest.account_id` is part of the signed approval; the OMS refuses an approval used on a
  different account (`oms.account_mismatch`), and the engine's `account` check refuses exits and flattens named for another one.
* **Per account and portfolio.** Sizing, the fat-finger notional limit, exposure (instrument, sector, currency, gross, net,
  leverage, open positions) and the correlated-cluster cap use the order's own account equity and positions. With several
  accounts the exposure and correlation limits run again over every account against total equity (messages end with
  `[all accounts together]`). Equity, FX and freshness are checked for every account: any stale or unreconciled account refuses.
* **Breakers.** The portfolio board (`breakers`) sees total equity and stops new entries everywhere. Each account has its own
  board (`breakers.<account>`) for its own daily, weekly and drawdown limits.
* **Counters.** Order-rate windows and the duplicate guard are per account (India's order rate per account and exchange in the
  compliance gate, never pooled).
* **Preview.** `RiskEngine.preview()` runs the real entry checks and records nothing. The trade ticket shows this.
* **Kill switch.** Account and broker holds (`kill_switch.accounts`) sit beside the global state; each account runs in parallel
  within its own budget. See `docs/multi-account.md`.

## 6. Approval tokens (for the OMS)

```
v1.<base64url(JSON payload)>.<hex HMAC-SHA256(key, "bot-approval-v1\n" + "v1." + payload)>
```

The payload binds: client order id, mode, instrument, side, quantity, order type, limit/stop price,
trail amount, time in force, product, reduce-only flag, strategy id and version, parent id. It also
carries the decision id, kind, group id, key id, a random nonce, issue time and expiry (30 s).

The OMS must call `RiskSystem.require_approval(approved_order, now)` (or `require_valid_approval`)
immediately before sending. It raises `ApprovalError` if the token is missing, malformed, forged, signed
with another key, altered in any bound field, expired, issued in the future (> 2 s skew) or already used.
Nonces are consumed atomically and persisted in the journal, so a restart does not open a replay window.
**Slicing**: a sliced parent is verified (and consumed) once, before its children are created from it;
children must not be sent without that verification.

## 7. Isolation from the AI and learning loop

`bot.ai` and `bot.learning` may import only `bot.risk.reporting` (`RiskReadOnlyView`). This is enforced
by an import scan in the test suite and at run time by a stack-inspection guard on every key access and
every limits write (`ForbiddenCallerError`).

## 8. Running the risk test suites

```bash
uv run pytest tests/risk -q                      # everything (includes the 100,000-case property test, ~4 min)
uv run pytest tests/risk -q -m "not slow"        # quick run without the 100k property test
uv run pytest tests/risk/test_adversarial.py     # the must-reject list
uv run pytest tests/risk/test_chaos.py           # faults -> fail closed
uv run pytest --cov=bot/risk --cov-branch tests/risk
```
