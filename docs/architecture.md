# Architecture

This document explains the layers built in Task 1 and the path every order takes. The full
design is in `SPEC.md` (§3); where they differ, `SPEC.md` wins.

## The order path

```
Strategy ──signal (with stop)──▶ Risk Engine ──approved order──▶ OMS ──▶ Market Rules ──▶ Broker Adapter ──▶ Broker
   ▲                                │  ▲                          │           │
   │                                │  └── signed limits           │           └── validate + normalize again
   └── AI / learning loop           └── every decision journalled  └── write-ahead: persist, then act
       (advisory; never in the path)
```

1. **Signal.** A strategy emits a `Signal` (`bot.core.orders`). A signal *cannot be constructed
   without a stop*. Strategies never size and never place orders.
2. **Risk Engine** (`bot.risk`, Task 2). Deterministic, fails closed. Sizes the position, runs the
   14 pre-trade checks (including market-rule validation), journals every decision, and issues an
   HMAC approval token bound to the exact order. The OMS refuses anything without a valid, unexpired,
   unused token (`RiskSystem.require_approval`). Details: `docs/risk.md`.
3. **OMS** (Task 3). State machine with write-ahead persistence through
   `bot.core.journal.WriteAhead`: the intent is durable *before* the broker is contacted, so a
   crash leaves a recoverable record, never a duplicate order.
4. **Market rules** (`bot.markets`, built here). Validates and normalises per exchange: session,
   tick, lot, price band, freeze quantity, order type, product, short-sale rules, MIS cut-off. It runs
   twice: inside the Risk Engine and again in the OMS just before sending.
5. **Broker adapter** (Task 3). One interface, one package per broker.

## Layers and dependency rules

```
bot.core      domain models, money, config, secrets, logging, clock, journal     (imports nothing from bot)
bot.markets   rule packs, sessions/DST, fees, rule-data loader                   (imports bot.core only)
bot.data      instrument master, calendars, market-data cache, FX, freshness,    (imports bot.core, bot.markets)
              corporate actions, event calendar
bot.risk      Risk Engine, limits/ceilings/signing, approval tokens, breakers,   (imports core, markets, data)
              kill switch, read-only reporting view (see docs/risk.md)
bot.brokers   adapters, paper simulator, registry                               (imports core, markets, data)
bot.oms       order management, protection, reconciliation, recovery             (imports core, markets, data, risk, brokers)
bot.backtest  engine, fills, walk-forward, reports                               (imports core, markets, data, risk, strategies)
bot.licensing signed licenses                                                    (imports core, risk)
bot.compliance, bot.learning, bot.interfaces, bot.runtime                        (above everything; the exact allowed imports are the table in
                                                                                  tests/test_architecture.py, and bot.ai / bot.learning may import
                                                                                  only bot.risk.reporting from the risk package)
```

`tests/test_architecture.py` enforces these import rules and that time-zone conversion happens
only in `bot.markets`. `mypy --strict` applies to `bot.core`, `bot.markets`, `bot.risk` and
`bot.oms`. `tools/check_no_float.py` bans `float` in those same packages.

## Key design rules

| Rule | Where it lives |
|---|---|
| All money, prices and quantities are `Decimal`; floats are rejected at every model boundary | `bot/core/decimals.py`, `bot/core/types.py`, lint in `tools/check_no_float.py` |
| Money carries its currency; conversion only through `FXService` | `bot/core/money.py`, `bot/data/fx.py` |
| Timestamps are UTC-aware everywhere; local time only in `bot.markets` | `bot/core/types.py` (`UtcDatetime`), `bot/markets/schedule.py` |
| Exchange rules come from dated data files, never constants | `bot/markets/rules/`, `bot/markets/loader.py` |
| Instrument facts (lot, tick, freeze, bands) come from the daily instrument master | `bot/data/instrument_master.py` |
| Fail closed: unknown calendar, missing tick size, stale quote/FX rate, no fee rules all block | `bot/markets/pack.py`, `bot/data/freshness.py`, `bot/data/fx.py` |
| Each mode has its own database and its own order-ID namespace | `bot/core/config.py`, `bot/core/journal/` |
| The journal is append-only and hash-chained; decimals are stored as exact text | `bot/core/journal/` |
| Secrets never appear in config files, logs or repr output | `bot/core/secrets.py`, `bot/core/logging.py` |

## Market rules in more detail

`RulePack` (`bot/markets/pack.py`) is the interface; `DataDrivenRulePack` implements it from
the data files, and `IndiaRulePack` / `USRulePack` add the few rules that are code (fee
segments; the US short-sale restriction).

* `normalize(request, spec)` rounds a limit/stop price onto the tick grid in the *safe direction*
  (BUY down, SELL up, so a buyer never pays more and a stop never fires later) and rounds the
  quantity **down** to the lot. A quantity that rounds to zero raises `NormalizationError`.
* `validate(request, spec, state)` returns **every** violation; any violation blocks the order.
* `clamp_to_band(...)` pulls a limit price inside the band, but only in the direction that is
  safe for the trader.
* Precedence for numbers: instrument master (`InstrumentSpec`) > pack data file.

Calendar precedence (`bot/markets/schedule.py`): the pack's special sessions, holidays and early
closes; then the baseline `exchange_calendars` calendar; then the weekday pattern, but only for
years the pack declares complete. Otherwise the session state is `UNKNOWN` and the order is rejected.

## Journal

`bot.core.journal.Journal` wraps one database per mode. `events` is append-only (database
triggers reject UPDATE/DELETE) and hash-chained (`Journal.verify_chain()`); `orders`, `fills`,
`positions_snapshots` and `trades` are the normalised tables. `WriteAhead` implements
*persist intent, act, persist outcome*; after a crash, `WriteAhead.unresolved()` lists every
intent whose outcome is unknown, for recovery to resolve by asking the broker.
