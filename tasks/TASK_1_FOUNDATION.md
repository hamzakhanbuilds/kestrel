# TASK 1 — Foundation, Market Rules and Data Layer

**Recommended model:** Claude Opus 5.5 for the first session (sections 1.1–1.3, the architecture), then Claude Sonnet 5.5 for the rest.
**Depends on:** nothing. This is the first task.
**Source of truth:** `SPEC.md` (§0, §1, §3, §4.2–§4.4, §5, §15). If this file and SPEC.md disagree, SPEC.md wins.

---

## Your role
You are a principal quantitative engineer setting up the foundation of a commercial trading system that customers will run with **real capital** (LIVE is the default mode; PAPER is for testing). Everything later — the Risk Engine, OMS, broker adapters, AI and learning loop — builds on the models and layers you create here, so correctness and clean interfaces matter more than speed.

Before starting: read `SPEC.md` fully, and `HANDOFF.md` if it exists.

---

## Scope

### 1.1 Repository and tooling
- Create the repo layout from SPEC §3 (`bot/core`, `bot/brokers`, `bot/markets`, `bot/data`, `bot/strategies`, `bot/risk`, `bot/oms`, `bot/ai`, `bot/learning`, `bot/backtest`, `bot/interfaces`, `bot/compliance`, `bot/licensing`, `tests/`, `docs/`, `deploy/`). Empty packages get an `__init__.py` and a one-line docstring saying what belongs there.
- Python 3.12, `pyproject.toml`, pinned dependencies, `ruff`, `mypy --strict` on `bot/core`, `bot/risk`, `bot/oms`, `bot/markets`.
- Custom lint rule (ruff config or a small AST check in CI) that **bans `float`** in `bot/core`, `bot/risk`, `bot/oms`, `bot/markets` (bug class #1).
- `pytest`, `hypothesis`, coverage; GitHub Actions CI running lint, types, tests, `pip-audit`.
- `DECISIONS.md`, `HANDOFF.md`, `docs/bug-matrix.md` (copy the 30 rows from SPEC §15 with a Status column, all `open`).

### 1.2 Core domain models (`bot/core`)
All `pydantic` v2, immutable where practical, `Decimal` for every price, quantity and amount.
- `Money` (amount + ISO currency; arithmetic only between same currency; raises otherwise — bug class #19)
- `Instrument` / `InstrumentSpec` (symbol, exchange, asset class, currency, tick size table, lot size, multiplier, expiry, strike, option type, freeze qty, price band, tradable flags)
- `Quote`, `Bar` (both carry `exchange_ts` and `receive_ts` in UTC)
- `Signal` (instrument, side, entry type, **required stop**, optional target, strategy id + version, reason)
- `OrderRequest`, `Order`, `OrderAck`, `Fill`, `Position`, `AccountSummary`
- `Mode` enum: `LIVE` (default), `PAPER`, `BACKTEST`, `SHADOW`
- `Timeframe`, `Side`, `OrderType`, `TimeInForce`, `Capability` enums
- Time rules: every timestamp is timezone-aware UTC internally; conversion to exchange-local time happens only in `bot/markets` (bug class #5).

### 1.3 Configuration
- Layered config: defaults → `config.yaml` → env vars. Validated by pydantic.
- `mode: live` is the shipped default. `mode: paper` switches everything to paper.
- Separate database and ID namespace per mode (bug class #28): e.g., `data/live.db`, `data/paper.db`; client order IDs prefixed `L-` / `P-`.
- Secrets never in config files: load from env / OS keychain (`keyring`) / Docker secrets. A `SecretStr`-style wrapper that refuses to print its value.

### 1.4 Journal database
- SQLAlchemy 2.x + Alembic migrations. SQLite default, PostgreSQL supported.
- Append-only tables: `events` (every signal, risk decision, order transition, fill, AI verdict, parameter change, config change), plus normalized `orders`, `fills`, `positions_snapshots`, `trades` (fields from SPEC §7.1).
- Write-ahead helper: persist a record, then perform the side effect (the OMS in Task 3 depends on this).
- Log rotation and retention settings; disk-space check helper (bug class #27).

### 1.5 Market rules layer (`bot/markets`)
- `RulePack` interface: sessions and auctions, holidays and half-days, tick size lookup (price-dependent), lot sizes, price bands / circuit limits, short-sale rules, settlement cycle, supported order types, max order size / freeze qty, currency, fee and tax model.
- `validate(order_request, instrument_spec, market_state) -> list[Violation]` and `normalize(order_request) -> OrderRequest` (round price to tick in the safe direction, quantity **down** to lot).
- Rule data loaded from versioned data files (YAML/JSON) refreshed daily — never hardcoded constants.
- Build packs in this order: **India (NSE, BSE, MCX)** → **US (NYSE, Nasdaq, CME, CBOE)** → UK (LSE) → EU (Xetra, Euronext) → Japan (TSE) → Hong Kong (HKEX) → Australia (ASX) → Canada (TSX) → Singapore (SGX) → Crypto (24/7) → Forex (24/5). If time runs short, finish India and US completely and leave stubs with clear TODOs for the rest in `HANDOFF.md`.
- India specifics from SPEC §4.3: segments (CNC, MIS, F&O, MCX, currency), freeze quantities, circuit filters and F&O dynamic price bands, MIS auto square-off time per broker (configurable), T+1 settlement, no overnight cash shorts, full Indian fee model (brokerage, STT/CTT, exchange charges, SEBI fees, stamp duty, GST, DP charges) in a versioned file.
- Fee/tax values change: put them in data files with an `effective_from` date and a source note, and tell the seller in `docs/` how to update them.

### 1.6 Data layer (`bot/data`)
- `InstrumentMaster`: loads each broker's/exchange's instrument file daily; lookups by symbol, token and ISIN; flags when today's file is missing (the Live Preflight in Task 4 blocks trading if so — bug class #6).
- Calendars: `exchange_calendars` / `pandas_market_calendars` overridden by rule-pack holiday data (bug class #22).
- Market data interface with a Parquet cache, gap detection and repair.
- **Freshness guard**: quotes older than a configurable threshold (default 5 s intraday) mark the instrument untradeable (bug class #12).
- Corporate actions: apply splits, bonuses and dividends to history; emit events so later tasks can adjust stops (bug class #20).
- `FXService`: converts `Money` to base currency with live rates; stale FX rates are treated like stale quotes.
- Event calendar interface (central banks, CPI, India budget day, earnings) for the Risk Engine's event blackout.
- External data sources behind one interface (FMP, Polygon, QuiverQuant, Alpha Vantage, TrueData/Global Datafeeds) — stubs with clear adapters are fine; keys from secrets only.

### 1.7 Clock
- NTP drift check helper (bug class #25) returning drift in ms; used later by the preflight.

---

## Tests required
- Unit tests for every model, especially `Money` arithmetic and currency mismatch errors.
- Property tests (`hypothesis`): tick rounding always produces a valid tick; lot rounding never rounds quantity up.
- DST transition tests for US, EU and Australia sessions; India has no DST but test IST conversion.
- Rule-pack tests with real sample data for NSE equity, NSE index F&O (freeze qty, band), MCX, NYSE, CME.
- Freshness guard test with stale and fresh quotes.
- Paper/live isolation test: writing in one mode is invisible in the other.
- Mark bug-matrix rows #1, #5, #6, #12, #19, #22, #25, #27, #28 as `in progress` or `done` with the test name that covers each.

---

## Done when
- [ ] CI is green (lint, types, tests, pip-audit).
- [ ] India and US rule packs complete and tested; other packs complete or stubbed with TODOs listed in `HANDOFF.md`.
- [ ] `docs/architecture.md` explains the layers and the flow Signal → Risk Engine → OMS → Market Rules → Adapter.
- [ ] `HANDOFF.md` updated for Task 2, listing: core model import paths, `RulePack` interface, `InstrumentMaster` and `FXService` APIs, journal write-ahead helper, config fields, and how to run tests.

**Next task:** `TASK_2_RISK_ENGINE.md` (switch to Opus 5.5).
