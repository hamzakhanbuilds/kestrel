# MULTI_AUDIT: where the code assumes one account (Task 9, Phase 0)

Method: read of `bot/risk`, `bot/oms`, `bot/runtime`, `bot/core` (config, orders, journal), `bot/compliance`, `bot/licensing` and
`bot/interfaces` for how "the broker" is identified. No code was changed in this phase.

## What already helps
* The system is already keyed by an **adapter name**, not by a broker type: `OrderManager.handles: dict[name, AdapterHandle]`, stop registry
  `(adapter, instrument_key)`, OMS indexes `(adapter, broker order id)`, `RiskContext.adapter`, per-adapter reconciliation flags,
  per-adapter heartbeats, `OrderManager.submit(approved, adapter=...)`, and the kill switch already cancels and flattens **adapters in parallel**.
* `BrokerSettings.name` (unique label) is separate from `BrokerSettings.adapter` (the broker type), so two accounts at one broker are
  expressible today with two names. `AppConfig.brokers` is a list, and licensing already counts `max_brokers`.
* The journal already has `broker` and `account_id` columns on fills/positions snapshots.

**Design decision (DECISIONS 105):** an *account* is a configured connection. Its `account_id` is the existing adapter-handle name (unique,
pattern-checked). Everything keyed by adapter name therefore becomes keyed by account with no rename; the new `Account` model, registry,
modes, colours, attestation, assignments and routing sit on top. This keeps the diff small and the existing 1,000+ tests meaningful.

## Findings, ranked by safety impact

| # | Where | Today | Risk with several accounts | Change needed |
|---|---|---|---|---|
| 1 | `risk/tokens.py` `_bound_fields`, `ApprovedOrder`, `oms/manager.py:304 submit(approved, adapter=)` | The approval token binds the order fields but **not the account**. The adapter is a separate argument to `submit`. | A token approved for account A can be submitted to account B. **Violates rule 1.** | Add `account_id` to the request/approval, bind it in the MAC, and make the OMS refuse any `adapter` that differs. Test it. |
| 2 | `risk/engine.py:543 _equity` and sizing (`w.equity`) | Equity is the **sum of all account snapshots** in base currency; position size, per-trade risk, notional %, cluster % and exposure % all divide by that total. | An order for a small account is sized from the combined equity: it can be far too large for that account. **Violates the per-account sizing rule.** | Compute `account_equity` for the target account for sizing and every per-account check; keep `portfolio_equity` for portfolio checks. |
| 3 | `risk/engine.py:~1030` (cash check), `_system_guards` (`ctx.account()`), margin checks | Cash, margin and buying power use `ctx.account()` = the order's adapter, with `ctx.pending` filtered by adapter. | Mostly correct already; limits (exposure caps, leverage, per-instrument %) are not per account. | Run the exposure/leverage/instrument checks twice: per account (own equity, own positions) and for the portfolio. |
| 4 | `risk/breakers.py BreakerBoard` (`_KEY = "breakers"`) | One board: one high-water mark, daily/weekly anchors, drawdown halt and strategy pauses, fed with *total* equity. | A loss on one account is diluted by the others; no per-account halt exists. | One board per account plus the portfolio board. A portfolio trip stops entries everywhere; an account trip stops that account. All persisted per key. |
| 5 | `risk/rampup.py`, `risk/ratelimit.py OrderRateLimiter`, `DuplicateGuard` | One ramp-up tracker, one order-rate window, one duplicate window. | A new account inherits another's ramp-up; order-rate counts mix brokers (India limits are per broker/account and must never be pooled). | Per-account instances keyed by account id; the rate cap checked per account and per broker. |
| 6 | `compliance/gate.py` (India Algo-ID, static IP, orders per second) | Config is global (`algo_ids` by strategy). | Algo-ID, static IP and rate counters must be per Indian account. | Key compliance state by account; Algo-ID mapping per account. |
| 7 | `risk/killswitch.py`, `interfaces/control_socket`, dashboard `/api/freeze|flatten` | Global only (parallel across adapters). | No per-account or per-broker level; results are per adapter already. | Add scope (account, broker, global) to the kill switch and its API, Telegram and dashboard; per-account result rows. |
| 8 | Strategies / runner: `StrategySettings.broker` (one broker, "defaults to the only broker"), `runtime/runner.py` bindings | A strategy binds to one adapter. | No weights, no several accounts per strategy, no routing rules; "defaults to the only broker" must disappear (a signal with no rule goes nowhere). | Strategy assignments with weights; explicit routing rules; no default account once more than one exists. |
| 9 | OMS: no basket concept; `oms/store.py` keys orders by client order id | One order = one decision. | A multi-account trade has no parent, no partial state, no protect-first coordination. | `Basket` parent record + child orders, write-ahead transitions, protect-first and no-reroute logic, crash recovery. |
| 10 | `core/orders.py` `OrderRequest` | No account field. `Position`/`Fill` have `broker` and an optional `account_id`. | Journal rows can't always be attributed to an account; `basket_id` doesn't exist. | `account_id` on request/order/fill/trade/decision/AI-verdict rows and `basket_id` on orders; Alembic migration (existing rows get the single account's id). |
| 11 | `data/instrument_master.py`, `core/instruments.py` keys `EXCHANGE:SYMBOL` | Instrument key is the broker-independent form already, but per-broker symbol/lot/multiplier mapping is per adapter ad hoc. | Same instrument at two brokers with different symbols, lots, contract types. | Canonical instrument id + per-account mapping view; "unavailable on this account" is explicit, never guessed. |
| 12 | `licensing/manager.py:163` | `len(names) > max_brokers` is checked on configured names when the license is evaluated. | Must also refuse at connect time (registry and API), fail closed. | The account registry refuses over the limit; dashboard and CLI go through it. |
| 13 | `runtime/app.py`, `runtime/setup.py`, `interfaces/connect.py` | `build_app` builds adapters from `cfg.brokers`; the connect flow writes one broker's secrets and config. | Adding an account at runtime, per-account secrets names, per-account rate limiters and reconnect owners. | An `AccountRegistry` that builds one adapter per account, with secret names derived from the account id. |
| 14 | `oms/recovery.py`, reconciliation flags | Already per adapter. | The combined view must mark an unreconciled account "not verified" and exclude it from combined figures. | Surface per-account verified state in `/api/overview`; combine only verified accounts. |
| 15 | `interfaces/service.py`, dashboard, Task 8 UI | Views list adapters; no "active account", no aggregate, no ticket. | Phase 6 screens. The top bar already reserves `#account-switcher-slot`. | Build the switcher, All accounts, trade ticket, account detail on top of Task 8's components. |
| 16 | Mixed modes | A single `Mode` for the whole app (`LIVE` or `PAPER`). | A basket or aggregate could combine LIVE and PAPER if modes ever become per account. | Per-account `mode`; the aggregate and basket builders reject a mix; PAPER excluded from LIVE totals. |

## Order of work
1. Phase 1 account model/registry (+ license gate, canonical instrument view, migration).
2. Phase 2 risk: findings 1, 2, 3, 4, 5 first (these are the safety-critical ones), then portfolio checks.
3. Phase 3 baskets (9, 8), Phase 4 kill switch levels (7), Phase 5 journal/compliance (6, 10), Phase 6 screens (15), Phase 7 tests, Phase 8 report.

Findings 1 and 2 are real defects for any install with more than one adapter *today* and are fixed first, with tests that fail before the fix.
