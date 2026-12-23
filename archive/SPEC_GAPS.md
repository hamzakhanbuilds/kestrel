# SPEC gap analysis (Task 7)

Started 2026-10-03. `SPEC.md` is the master specification. One row per requirement, section by section. This file is the working record
for Task 7: rows move to ✅ only with a passing test or a reproducible check named in the Evidence column.

Legend: ✅ done (evidence named) · 🟡 partial · ❌ missing · ⛔ blocked (needs something outside the repository; the reason is given).
**Gap ids** (`G-nn`) in the Action column are the Phase B work items, listed with their order at the end.

How this was done: every requirement was checked against the code (not only against `AUDIT.md`), with particular attention to whether a
component that exists and is unit-tested is actually **used by the running bot** (`bot/runtime/app.py::build_app`). Several are not; those
rows are 🟡 even though the library code and its tests are complete.

## §0 Role, priorities and working rules

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 0 | Priorities: no loss through a software bug, risk limits without exception, risk-adjusted return, polish | ✅ | ordering used in every task; Task 6 `BUGS.md` (33 fixed) | — |
| 0 | Read each broker's current official docs before writing an adapter | ✅ / ⛔ | `docs/brokers/*.md` list the docs read and what is UNVERIFIED; the adapters touched in Task 7 (Tradovate, Breeze, Alpaca incl. options) were checked against current docs; Fyers, Saxo and Schwab drafts rest on partly unreadable docs and stay UNVERIFIED until each broker's sandbox is available | ⛔ broker sandboxes |
| 0 | Reversible decisions recorded in `DECISIONS.md` | ✅ | `DECISIONS.md` (90 entries) | new decisions 91+ |
| 0 | Every milestone ends with passing tests and a summary | ✅ | `HANDOFF.md`, `TASK6_REPORT.md` | — |

## §1 Operating modes

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 1 | Four modes LIVE, PAPER, BACKTEST, SHADOW | ✅ | `Mode`; SHADOW candidates run beside LIVE in the running bot (`bot/runtime/shadow.py`, hooked into `StrategyRunner.on_bar`); `tests/runtime/test_learning_runtime.py` | G-07 closed |
| 1 | LIVE is the shipped default | ✅ | `tests/test_core_rules.py` (LIVE default); `config.example.yaml` `mode: live` | — |
| 1 | PAPER via one setting / one dashboard toggle | ✅ | `tests/interfaces/test_modes.py::test_switch_to_paper_and_back_needs_2fa_each_time` | — |
| 1 | BACKTEST from CLI and dashboard | ✅ | `bot backtest` op; `tests/interfaces/test_ops_cli_hotkey.py` (parity), dashboard Backtest card | — |
| 1.1 | Config ships `mode: live` | ✅ | `config.example.yaml`; `tests/test_config_secrets.py::TestConfigLayers` | — |
| 1.1 | Wizard step 1: connect live account; verify credentials, account type, permissions, base currency | ✅ | `bot/interfaces/wizard.py` (`base_currency`, `permissions` checks); `tests/interfaces/test_wizard.py::test_live_dry_run_walks_the_whole_path_and_saves_nothing_final` | — |
| 1.1 | Wizard step 2: Live Preflight must pass | ✅ | `tests/interfaces/test_wizard.py`, `tests/interfaces/test_preflight.py` | — |
| 1.1 | Wizard step 3: risk disclosure, typed acknowledgment, stored with timestamp and license id | ✅ | `bot/interfaces/disclosure.py`; `tests/interfaces/test_wizard.py` | — |
| 1.1 | Wizard step 4: risk profile, default Balanced | ✅ | `tests/interfaces/test_wizard.py`; `bot/risk/limits.py::profile_limits` | — |
| 1.1 | Preflight: broker connection, account id match, market-data subscription per instrument | ✅ | `tests/interfaces/test_preflight.py::test_each_failing_check_blocks_live_start` | — |
| 1.1 | Preflight: NTP drift < 500 ms | ✅ | same (clock case); `bot/core/clock.py` | — |
| 1.1 | Preflight: book reconciles with broker positions and orders | ✅ | same (reconciliation case) | — |
| 1.1 | Preflight: risk limits present, valid, signature matches | ✅ | same (limits cases) | — |
| 1.1 | Preflight: static IP where required (India) | ✅ | same (static-IP case) | — |
| 1.1 | Preflight: instrument master refreshed today | ✅ | same (instrument-master case) | — |
| 1.1 | Preflight: kill switch reachable from dashboard and Telegram | ✅ | same (kill-switch case) | — |
| 1.1 | Preflight: free disk, DB writable, journal writable | ✅ | same (storage cases) | — |
| 1.1 | Preflight runs at every LIVE start; any failure blocks trading and alerts with the failing check and fix | ✅ | `tests/interfaces/test_modes.py::test_live_start_is_blocked_by_a_failing_preflight_but_paper_is_not`; `bot/runtime/app.py` (`runtime.preflight_failed` alert) | — |
| 1.2 | Ramp-up 50 % for the first 10 live days | ✅ | `bot/risk/rampup.py`; `tests/risk/test_policy_checks.py` | — |
| 1.2 | Ramp-up 50 % for 10 days after any strategy version change | ✅ | `RampUpTracker` per-strategy counter; `tests/risk/test_policy_checks.py` | — |
| 1.2 | Customer may turn it off after acknowledging a warning | ✅ | `tests/interfaces/test_service.py::test_ramp_up_can_only_be_acknowledged_off_with_the_exact_text_and_2fa` | — |
| 1.3 | Paper uses broker sandbox where available, else the internal simulator | ✅ | `bot/brokers/registry.py::create_for_mode`; `tests/brokers/test_registry.py` | — |
| 1.3 | Paper and live never share order ids, journals or state (separate DBs) | ✅ | `tests/test_journal.py::TestModeIsolationBug28`; `tests/interfaces/test_modes.py::test_live_and_paper_use_separate_databases_and_id_namespaces` | — |
| 1.3 | Large coloured mode banner always shown (red LIVE, blue PAPER) | ✅ | `bot/interfaces/static/index.html` `#banner`, `style.css` `.banner-live/.banner-paper`; `tests/interfaces/test_dashboard.py` | — |

## §2 Objective function

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 2 | Optimise out-of-sample MAR (Calmar), secondary Sortino, subject to max-drawdown limit, minimum trades, positive after-cost expectancy | ✅ | `bot/learning/optimizer.py`, `promotion.py::beats`; `tests/learning/test_optimizer.py`; the running bot's weekly job now has an evaluator over broker history (`tests/runtime/test_learning_runtime.py::test_the_weekly_job_has_an_evaluator_and_loads_history`) | G-07 closed |
| 2 | Win rate reported, never optimised alone; profit factor and expectancy reported | ✅ | `bot/learning/analytics.py`, `bot/backtest/metrics.py`; `tests/learning/test_analytics_regime.py` | — |
| 2 | Optimisation uses costs measured from the journal | ✅ | `bot/learning/loop.py::run_weekly` (`calibrate_costs(measured_costs(...))`); `tests/learning/test_loop.py`; fee-rate units: BUG-041 | — |
| 2 | Negative after-cost expectancy over the last N trades → allocator downweights and flags | ✅ | `downweight_negative_expectancy` in the nightly allocation (size x0.5 over the last 30 trades, at least 10), flags raised as alerts by the running bot; `tests/learning/test_allocation.py::test_negative_after_cost_expectancy_is_downweighted_and_flagged`, `tests/runtime/test_feeds_app.py::test_the_nightly_report_is_acted_on` | G-05 closed |

## §3 Architecture and stack

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 3 | Command Gateway: auth, 2FA, rate limit, audit, injection filter | ✅ | auth/2FA/audit (`bot/interfaces/service.py::_audit`, `auth.py`), Telegram rate limit, AI injection guard, and a per-IP (dashboard) and per-user (control socket) request rate limit (`RequestRateLimiter`; `tests/interfaces/test_dashboard.py`, `test_ops_cli_hotkey.py`) | G-19 closed |
| 3 | AI layer, strategy engine, learning loop all feed the Risk Engine; learning never touches limits | ✅ | `tests/risk/test_isolation.py` | — |
| 3 | Risk Engine → OMS → market rules → adapters | ✅ | `tests/test_order_path.py` | — |
| 3 | Data layer, instrument master, FX, calendars, journal DB, metrics/alerts | ✅ | all present; metrics are the Prometheus endpoint `/metrics` (`bot/interfaces/metrics.py`) | G-01 closed |
| 3 | Python 3.12, asyncio, pydantic v2, Decimal everywhere | ✅ | `pyproject.toml`; `tests/test_no_float_lint.py` | — |
| 3 | PostgreSQL (SQLite for single-user) | ✅ (schema) / ⛔ (live server) | `tests/test_postgres_schema.py`; a server is needed to run the migrations live | — |
| 3 | FastAPI; React or HTMX dashboard | ✅ with a recorded deviation | FastAPI dashboard; the front end is dependency-free JavaScript (no React/HTMX build): DECISIONS 91 | — |
| 3 | Docker Compose, pytest + hypothesis, structlog JSON logs | ✅ | `deploy/`, `tests/`, `bot/core/logging.py` | — |
| 3 | Prometheus metrics | ✅ | `bot/interfaces/metrics.py`, `/metrics` behind a bearer token; `tests/interfaces/test_dashboard.py` (2) | G-01 closed |
| 3 | Repo layout | ✅ | `tests/test_architecture.py::test_layering` | — |

## §4 Global market coverage

### §4.1 Broker adapters

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 4.1 | One `BrokerAdapter` protocol with the listed methods and capabilities | ✅ | `bot/brokers/base.py`, `bot/core/enums.py::Capability` (all 15) | — |
| 4.1 | Every adapter passes the same contract suite against its paper/sandbox | ✅ (fakes) / ⛔ (sandboxes) | `tests/contract/` all pass against each adapter's stateful fake; 62 provider cases skip without credentials | ⛔ credentials |
| 4.1 | Interactive Brokers via `ib_async` | ✅ (fake) | `bot/brokers/ibkr/`, `tests/brokers/test_ibkr.py` | — |
| 4.1 | Saxo OpenAPI | ✅ code / ⛔ sandbox | `bot/brokers/saxo/` written from partly unreadable docs (UNVERIFIED list in `docs/brokers/saxo.md`); fake-transport tests pass | ⛔ Saxo sandbox account |
| 4.1 | MetaTrader 5 and cTrader Open API | ✅ (fake) | `bot/brokers/mt5/` (+ `tools/mt5_bridge.py`), `bot/brokers/ctrader/` | — |
| 4.1 | OANDA v20 | ✅ (fake) | `tests/brokers/test_oanda.py` | ⛔ practice account |
| 4.1 | CCXT (spot and perpetuals) | ✅ (fake) | `tests/brokers/test_ccxt.py` | ⛔ testnet |
| 4.1 | Alpaca, Schwab, Tradier, Tradovate | ✅ (fakes) / ⛔ (sandboxes; Schwab docs partly unreadable) | Alpaca crypto quotes and bars (v1beta3), Tradovate quotes and charts over its market-data WebSocket (docs read 2026-10-03); `tests/brokers/test_alpaca.py`, `test_tradovate.py`, contract suite | G-16 closed |
| 4.1 | Zerodha, Upstox, Angel One, Fyers, Dhan, ICICI Breeze, Kotak Neo | ✅ (fakes) / ⛔ (live accounts; Fyers docs partly unreadable) | Breeze history from `/historicalcharts` (docs read 2026-10-03); `tests/brokers/test_breeze.py::test_history_comes_from_historicalcharts_in_chunks` | G-16 closed |
| 4.1 | TradingView webhooks (HMAC), signals still pass the Risk Engine | ✅ | `tests/webhooks/test_tradingview.py` | — |
| 4.1 | Adapter SDK (template, contract tests, docs) | ✅ | `bot/brokers/_template/`, `docs/adapter-sdk.md` | — |

### §4.2 Market rules layer

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 4.2 | Every order validated/normalised by its rule pack before the Risk Engine | ✅ | Risk Engine check 3 (`bot/risk/engine.py`), runner normalises prices (`bot/runtime/runner.py`) | — |
| 4.2 | ... **and again before sending** | ✅ | `RulePack.validate_presend` (order type, lot, minimum, freeze, tick grid) in `OrderManager._send` for every order the OMS sends (slices, reprices, stops, targets, exits); refused orders are recorded REJECTED and never sent; protective prices rounded to the grid the safe way; `tests/oms/test_presend_rules.py` | G-13 closed |
| 4.2 | Packs load from data files refreshed daily, not constants | ✅ | data files in `bot/markets/rules/**`; the instrument master reloads each day in a running bot (`TradingApp.refresh_master`, 30 min loop) | G-14 closed |
| 4.2 | Each pack defines sessions/auctions, holidays/half-days, tick tables, lots, bands, short rules, settlement, order types, freeze qty, currency, fees | ✅ (data verification ⛔ where marked) | `tests/test_rules.py::TestInternationalPacks`; Tokyo ticks, yen daily limits, short-sale price test, hours verified on jpx.co.jp; HKEX spread table after both 2025/2026 reductions; ASX, TSX, SGX ticks verified; fee files for every equity pack (HK verified, China Stock Connect verified, France FTT 0.4 %, UK SDRT, SG fees from brokers' schedules, none in JP/AU/CA/DE); UK/EU ticks are per-instrument by regulation (MiFID liquidity bands) and come from the instrument master; some session hours still marked VERIFY in the files | G-15 closed |
| 4.2 | Required packs: India (NSE, BSE, MCX) | ✅ | `TestIndiaNseEquity`, `TestIndiaIndexFnO`, `TestMCX` | — |
| 4.2 | US (NYSE, Nasdaq, CME, CBOE) | ✅ | `TestUSEquities`, `TestCME` | — |
| 4.2 | UK (LSE), EU (Xetra, Euronext), JP (TSE), HK (HKEX), AU (ASX), CA (TSX), SG (SGX), crypto 24/7, forex 24/5 | ✅ | see the row above; crypto and forex take tick, lot and fees from each venue's instrument list | G-15 closed |

### §4.3 India

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 4.3 | Segments: cash CNC/MIS, F&O index and stock, MCX, currency derivatives | ✅ | `bot/markets/rules/india/exchanges.yaml`, `tests/test_rules.py` | — |
| 4.3 | Instrument master from each broker's daily file at start-up; nothing hardcoded | ✅ | `bot/data/instrument_master.py`; `TestInstrumentMasterBug6`; daily reload `tests/runtime/test_feeds_app.py::test_the_instrument_master_is_reloaded_when_the_day_changes` | G-14 closed |
| 4.3 | Freeze quantity: auto-slice or reject | ✅ | `tests/oms/test_smart_orders.py` | — |
| 4.3 | Circuit filters and F&O dynamic bands respected; OMS never places limits outside the band | ✅ | `bot/markets/pack.py::clamp_price`; BUG-015 tests | — |
| 4.3 | Strategies are told when a stock is locked at a circuit | ✅ | the running bot derives a circuit lock from the quote (last trade at the band edge, nobody on the other side: `ContextBuilder.market_state`), shows it to strategies (`StrategyContext.market` → `MarketView`), and the runner never sends an entry into the lock (`BarReport.skipped_circuit`); the Risk Engine's `CIRCUIT_LOCK` check now sees real locks too. `tests/runtime/test_runner_context.py::test_a_stock_locked_at_its_upper_circuit_is_shown_to_strategies_and_not_chased` | G-04 closed |
| 4.3 | MIS square-off before the broker's time (default 10 min earlier) | ✅ | `bot/oms/sessions.py`; `tests/oms/test_reconcile_killswitch_sessions.py` | — |
| 4.3 | Intraday cash shorts only (MIS), no overnight cash shorts | ✅ | `ShortSaleRule.INTRADAY_ONLY`; `tests/test_rules.py::TestIndiaNseEquity` | — |
| 4.3 | T+1, unsettled funds tracked | ✅ | `bot/oms/settlement.py`; `tests/oms/test_settlement.py` | — |
| 4.3 | Full fee model (brokerage, STT/CTT, exchange, SEBI, stamp, GST, DP) from a versioned file | ✅ | `bot/markets/rules/india/fees.yaml`; `tests/test_rules.py::TestFees` | — |
| 4.3 | Daily session tokens: morning re-login completed by the customer (dashboard/Telegram), no stored password | ✅ | `bot/oms/sessions.py` token expiry, Telegram `/login`; `tests/interfaces/test_telegram_notify.py` | — |
| 4.3 | SEBI: Algo-ID on every order, static IP, OPS below threshold, 5-year audit, white-box export | ✅ | `tests/compliance/test_gate.py`, `test_exports_oms.py`; `bot/compliance/retention.py` | — |

### §4.4 Multi-currency

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 4.4 | FX service converts P&L, exposure and limits to base currency with live rates | ✅ | `bot/data/fx.py`; `TestFXBug19` | — |
| 4.4 | Limits in base currency and % of equity | ✅ | `bot/risk/limits.py` | — |
| 4.4 | Cross-currency exposure is a risk bucket | ✅ | per-currency exposure limit (`bot/risk/limits.py`, engine exposure check); `tests/risk/test_policy_checks.py` | — |

## §5 Data layer

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 5 | Normalised quotes/OHLCV; Parquet cache with gap detection and repair | ✅ | `bot/data/market_data.py`; `TestMarketDataCache` | — |
| 5 | Stale-data guard (exchange and receive timestamps; default 5 s) | ✅ | `bot/data/freshness.py`; `TestFreshnessGuardBug12` | — |
| 5 | Corporate actions applied to history | ✅ | `bot/data/corporate_actions.py`; `TestCorporateActionsBug20` | — |
| 5 | Survivorship-bias-free universes where the source allows | ✅ | `bot/backtest/universe.py`; `tests/backtest/test_universe.py` | — |
| 5 | Optional external sources (FMP, Polygon, QuiverQuant, Alpha Vantage, TrueData) behind one interface | ✅ / ⛔ TrueData | Polygon (Massive) and Alpha Vantage implemented from current docs, FMP daily (path UNVERIFIED), QuiverQuant is alternative data only; TrueData refuses (its API docs are not public) | ⛔ TrueData documentation and an account |
| 5 | Exchange calendars overridden by rule-pack data | ✅ | `TestCalendarsBug22` | — |
| 5 | Economic/event calendar used by the event blackout | ✅ | bundled calendar from the publishers' schedules (`tools/gen_event_calendar.py`, `bot/data/event_calendar.yaml`: Fed, BLS CPI and payrolls, ECB, BoE, BoJ, RBI, India budget) layered with `data/events.yaml` (`LayeredEventCalendar`), used by the running bot; ended calendar fails closed; preflight check; `tests/test_event_calendar.py`, `tests/interfaces/test_preflight.py` | G-11 closed |

## §6 Strategy engine

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 6 | Plugin interface: on_bar, on_quote, on_fill, on_session_open/close, parameters(), requirements() | ✅ | `bot/strategies/base.py` | — |
| 6 | Same code path in LIVE, PAPER, SHADOW, BACKTEST | ✅ | LIVE/PAPER/BACKTEST (`tests/backtest/test_paper_parity.py`); SHADOW runs the same strategy classes on the same bars (`bot/runtime/shadow.py`) | G-07 closed |
| 6 | Signals carry a stop and a target, never raw orders; sizing by the Risk Engine | ✅ | `tests/strategies/test_logic.py`, `tests/risk/test_adversarial.py` (missing stop) | — |
| 6 | Each strategy has documentation and walk-forward reports | ✅ docs / ⛔ real-data reports | `docs/strategies/*`; reports in `docs/strategies/reports/` use **synthetic** data; real reports need a historical data subscription | ⛔ data |
| 6.1 | Trend following | ✅ | `bot/strategies/trend_following.py` | — |
| 6.2 | Mean reversion | ✅ | `mean_reversion.py` | — |
| 6.3 | Opening-range breakout | ✅ | `opening_range_breakout.py` | — |
| 6.4 | Cross-sectional momentum rotation | ✅ | `cross_sectional_momentum.py` | — |
| 6.5 | Volatility-targeted index core | ✅ | `vol_targeted_core.py` | — |
| 6.6 | Pairs / statistical arbitrage | ✅ | `pairs_stat_arb.py` | — |
| 6.7 | Options premium selling with defined risk (spreads only), off by default, Aggressive + opt-in | ✅ (live only) / ⛔ live check | executable end to end: `OptionChain` model, Alpaca chain (contracts + snapshots, docs read 2026-10-09), `OptionsSpreads` emits `SpreadSignal`, the runner gives both legs to `evaluate_spread` and `SpreadManager` opens them long leg first; status `opt_in` (never offered by the wizard, cannot be backtested: no option data); tests `tests/runtime/test_options_spreads_runtime.py` (8), `tests/brokers/test_alpaca.py::test_option_chain_joins_contracts_and_snapshots`; only Alpaca lists contracts so far | G-03 closed |
| 6.8 | AI-assisted swing: rule-based candidates, **Claude review**, Risk Engine sizing | ✅ | `ai_swing` candidates go through the Claude reviewer by default when the AI layer is on (DECISIONS 92), then the Risk Engine; `tests/runtime/test_ai_runtime.py::test_ai_enabled_wires_the_reviewer_and_lessons_persist` | G-08 closed |
| 6 | Uncorrelated strategies combined; allocator and correlation limits enforce it | ✅ | allocator (`tests/learning/test_allocation.py`); the running bot supplies bar-based correlations and configured sectors (`bot/runtime/correlation.py`, `risk_data.sectors`); `tests/runtime/test_correlation.py` | G-12 closed |

## §7 Self-learning loop

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 7 | Tunes parameters and allocation only; never limits, profiles or ceilings | ✅ | `tests/risk/test_isolation.py`, `tests/learning/test_loop.py::test_the_loop_never_calls_approve_and_the_package_never_writes_limits_or_touches_keys` | — |
| 7.1 | Per-trade: strategy+version, parameters hash, market, regime, signal vs order vs fill time, expected vs actual fill, all costs, MAE/MFE, holding time, AI verdict and thesis, exit reason, P&L in instrument and base currency | ✅ | whole round trips with every field (migration 0005: entry fees, entry order, extremes, round-trip accumulators; `submit(attribution=)`); `tests/oms/test_trade_journal.py` (5); the AI verdict and thesis reach the journal (`tests/runtime/test_ai_runtime.py::test_a_reduce_halves_the_size_and_the_verdict_is_kept_for_the_journal`); BUG-034, 035, 036, 039 fixed | G-06 closed |
| 7.1 | Nightly analytics per strategy × market × regime (expectancy, win rate, payoff, PF, Sharpe, Sortino, MAR, max DD, slippage drift, cost drag) | ✅ | `bot/learning/analytics.py`; `tests/learning/test_analytics_regime.py` | (slippage depends on G-06) |
| 7.2 | Explainable daily regime label (trend × volatility, optional HMM), stored on bars and trades | ✅ | `bot/learning/regime.py`; `tests/oms/test_core.py::test_the_regime_label_known_at_entry_is_stored_on_the_trade` | — |
| 7.3 | Thompson-sampling allocation by regime, after-cost risk-adjusted rewards, cap, floor, weekly change, correlation penalty | ✅ | `tests/learning/test_allocation.py` | — |
| 7.4 | Weekly walk-forward re-optimisation with min trades, plateaus, DSR, PBO, OOS ≥ 30 %, measured costs | ✅ | `tests/learning/test_optimizer.py`, `test_stats.py`; the running bot fetches history (`TradingApp.load_learning_history`) and builds a `BacktestEvaluator` per strategy | G-07 closed |
| 7.5 | Monthly AI lesson distillation → candidates only | ✅ | `tests/learning/test_distill.py`; `build_app` gives the loop a `Distiller` when the AI layer is enabled (⛔ live model calls need the customer's key) | G-07 closed |
| 7.6 | Promotion: candidate → walk-forward → SHADOW → customer approval → LIVE ramp → full | ✅ | `tests/learning/test_versions_promotion.py`; SHADOW scored by the running bot (`tests/runtime/test_learning_runtime.py`, 3 shadow tests); ramp completion from the Risk Engine's ramp status; approvals, rollbacks and demotions take effect without a restart (BUG-044) | G-07 closed |
| 7.6 | Advance only if it beats the incumbent on OOS MAR without worse max DD | ✅ | `promotion.py::beats`; tests above | — |
| 7.6 | Immutable tagged versions; one-click rollback | ✅ | `bot/learning/versions.py`; `rollback` op | — |
| 7.6 | Auto-demotion on live DD > 1.5× backtested max or negative expectancy over N trades | ✅ | `tests/learning/test_loop.py`, `test_versions_promotion.py` | — |

## §8 Risk Engine

### §8.1 Design rules

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 8.1 | Deterministic, no LLM calls | ✅ | `tests/risk/test_determinism.py`, `test_isolation.py` | — |
| 8.1 | Fail closed on exception, missing data, stale quote, unknown state | ✅ | `tests/risk/test_chaos.py`, `test_edge_paths.py` | — |
| 8.1 | Single chokepoint: approval token verified by the OMS; no direct adapter calls (tested) | ✅ | `tests/risk/test_tokens.py`, `tests/test_order_path.py`, `tests/oms/test_core.py::test_only_the_oms_and_the_adapters_call_place_order` | — |
| 8.1 | Signed `risk_limits.yaml` (HMAC, key in OS keychain); dashboard signs on save; refuse on mismatch | ✅ | `tests/risk/test_limits_signing.py`; `limits` op re-signs (2FA) | — |
| 8.1 | Seller ceilings in the license, cannot be exceeded by config | ✅ | `bot/risk/ceilings.py`; `tests/runtime/test_licensing_wiring.py` | — |
| 8.1 | Every decision logged with inputs, rule and result | ✅ | `tests/risk/test_engine_baseline.py` | — |

### §8.2 Profiles

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 8.2 | Conservative / Balanced (default) / Aggressive values as tabled | ✅ | `bot/risk/limits.py::_PROFILE_TABLE` matches the table; `tests/risk/test_components.py` | — |
| 8.2 | Customisation only within seller ceilings | ✅ | `tests/risk/test_limits_signing.py` | — |
| 8.2 | Reasoning documented in `docs/risk.md` | ✅ | `docs/risk.md` | — |

### §8.3 Checks

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 8.3.1 | Mode and kill-switch state allow trading | ✅ | `tests/risk/test_adversarial.py` | — |
| 8.3.2 | Whitelisted, tradeable now (session, not halted, not circuit-locked, fresh data) | ✅ | `tests/risk/test_adversarial.py` (halted, after-hours, stale) | — |
| 8.3.3 | Market rules (tick, lot, band, freeze, order type, short sale) | ✅ | `tests/risk/test_adversarial.py` | — |
| 8.3.4 | Stop present, distance sane (not zero, ≤ N × ATR) | ✅ | same | — |
| 8.3.5 | Size = equity × risk ÷ (stop × multiplier × FX), rounded down to lot; zero lots → reject | ✅ | `tests/risk/test_sizing.py` (100k property test) | — |
| 8.3.6 | Per-instrument, per-sector, per-currency, gross, net exposure | ✅ | `tests/risk/test_policy_checks.py`; sectors from `risk_data.sectors` reach the context, book and pending orders (`tests/runtime/test_runner_context.py::test_sectors_and_correlations_reach_the_risk_context`) | G-12 closed |
| 8.3.7 | Margin check (broker estimate) ≤ available × 80 % | ✅ | `tests/risk/test_policy_checks.py`; `ContextBuilder._margin_estimator` | — |
| 8.3.8 | Cash/settlement check | ✅ | `tests/oms/test_settlement.py`, `tests/risk/test_policy_checks.py` | — |
| 8.3.9 | Fat finger (price vs last/mid, notional % equity, quantity % ADV) | ✅ | `tests/risk/test_adversarial.py` | — |
| 8.3.10 | Order rate per second and per minute (and jurisdiction OPS) | ✅ | `bot/risk/ratelimit.py`; adversarial runaway loop (1,000/s) | — |
| 8.3.11 | Duplicate guard | ✅ | `tests/risk/test_adversarial.py` | — |
| 8.3.12 | Event blackout | ✅ | `tests/risk/test_policy_checks.py`; the running bot's calendar: G-11 (`tests/test_event_calendar.py`) | G-11 closed |
| 8.3.13 | Correlation check | ✅ | `BarCorrelations` (Pearson of shared close-to-close returns, Decimal, unknown below 20 shared returns); `tests/runtime/test_correlation.py` incl. `::test_a_correlated_cluster_is_capped_and_an_uncorrelated_one_is_not` | G-12 closed |
| 8.3 in-trade | Every position has a live protective stop: native where supported, else synthetic with heartbeat; watchdog flattens if the stop process dies | ✅ | `tests/oms/test_protection.py`, `test_crash_chaos.py` | — |
| 8.3 in-trade | Trailing and time stops per strategy | ✅ | `bot/risk/stops.py`; `tests/risk/test_components.py` | — |
| 8.3 in-trade | Gap through stop: market exit (limit-with-offset configurable) | ✅ | `bot/risk/stops.py::GapMode`; `tests/oms/test_protection.py` | — |
| 8.3 in-trade | Margin monitor: warning blocks new entries | ✅ | engine margin level check; `tests/risk/test_policy_checks.py` | — |
| 8.3 in-trade | Margin monitor: critical → reduce largest-risk positions first | ✅ | `bot/oms/margin.py::MarginMonitor`, run on every account refresh (`bot/runtime/feeds.py::refresh_accounts`); `tests/oms/test_margin_monitor.py`, `tests/runtime/test_feeds_app.py::test_every_account_refresh_runs_the_margin_monitor` | G-09 closed |
| 8.3 breakers | Daily, weekly, max-DD halts on equity incl. unrealised P&L, base currency | ✅ | `tests/risk/test_breakers.py` | — |
| 8.3 breakers | Consecutive-loss breaker per strategy per day | ✅ | same | — |
| 8.3 breakers | Volatility breaker halves new sizes | ✅ | `bot/risk/engine.py` (volatility multiplier); `tests/risk/test_breakers.py` | — |
| 8.3 system | Heartbeats for feeds, brokers, OMS, Risk Engine; missing → block new orders | ✅ | `bot/risk/heartbeat.py`; `tests/risk/test_chaos.py` | — |
| 8.3 system | Prolonged outage → alert | ✅ | `bot/runtime/outage.py::OutageMonitor` (own 15 s loop; a component that never beat counts from registration; the feed only while a market is in session); `tests/runtime/test_outage.py` | G-10 closed |
| 8.3 system | Configurable auto-flatten on prolonged outage | ✅ | `heartbeats.auto_flatten` (feed, broker, stops, oms; off by default) flattens through the kill switch once per outage; `tests/runtime/test_outage.py::test_auto_flatten_runs_once_per_outage_and_only_when_configured`, `::test_the_configuration_maps_component_kinds` | G-10 closed |
| 8.3 system | Clock drift check | ✅ | `feeds.watch_clock` (hourly); `tests/risk/test_chaos.py` | — |
| 8.3 system | Reconciliation mismatch → halt that adapter | ✅ | `tests/oms/test_reconcile_killswitch_sessions.py` | — |

### §8.4 Kill switch and §8.5 tests

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 8.4 | Dashboard, CLI, Telegram `/kill`, local hotkey | ✅ | `tests/interfaces/test_dashboard.py`, `test_telegram_notify.py`, `test_ops_cli_hotkey.py` | — |
| 8.4 | Freeze and Flatten (respecting market rules and slicing) | ✅ | `tests/risk/test_killswitch.py`, `tests/oms/test_reconcile_killswitch_sessions.py` | — |
| 8.4 | < 5 s across all adapters in tests | ✅ (simulated latency) / ⛔ real | `::test_kill_switch_finishes_inside_five_seconds_across_six_adapters` | ⛔ sandboxes |
| 8.4 | Re-arm needs dashboard login + 2FA | ✅ | `tests/risk/test_killswitch.py`, `tests/interfaces/test_service.py` | — |
| 8.5 | Property tests: risk never exceeds the limit | ✅ | `tests/risk/test_sizing.py` (100k, `-m slow`) | — |
| 8.5 | Adversarial suite (oversize, wrong tick, outside band, missing stop, zero stop, stale, duplicate, runaway 1,000/s, negative prices, NaN/None, currency mismatch, halted, after-hours) → 100 % rejected | ✅ | `tests/risk/test_adversarial.py` | Phase C re-check |
| 8.5 | Chaos: kill the engine mid-order, drop the broker, corrupt the limits file → fail closed | ✅ | `tests/risk/test_chaos.py` | Phase C re-check |

## §9 Execution / OMS

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 9.1 | State machine with the listed states plus UNKNOWN; write-ahead | ✅ | `bot/oms/states.py`, `bot/core/enums.py::OrderStatus`; `tests/oms/test_core.py`, `test_crash.py` | — |
| 9.2 | client_order_id generated and persisted before submission | ✅ | `tests/oms/test_crash.py` | — |
| 9.2 | On timeout/loss: query order_status before any retry | ✅ | `tests/oms/test_core.py`; BUG-001/030 tests | — |
| 9.2 | Backoff with jitter; circuit breaker per adapter | ✅ | `bot/brokers/backoff.py`, `bot/oms/circuit.py`; tests in `tests/oms/` | — |
| 9.3 | Auto-slice above freeze qty or % of ADV; children of one parent | ✅ | `tests/oms/test_smart_orders.py`; the running bot gives the OMS the same bars-derived ADV as the Risk Engine (`oms.adv = builder.adv`) | G-12 closed |
| 9.3 | Limit-first with configurable chase | ✅ | `OmsConfig.chase_after`; `tests/oms/test_smart_orders.py` | — |
| 9.3 | Market orders only for exits and kill switch, with venue protection | ✅ | `tests/oms/test_smart_orders.py`; Zerodha `market_protection` | — |
| 9.3 | Bracket/OCO emulation | ✅ | `tests/oms/test_protection.py` | — |
| 9.4 | Reconcile every 30-60 s; mismatch → halt adapter, alert, resolution screen | ✅ | `OmsConfig.reconcile_interval` 45 s; dashboard Reconciliation card and `resolve_reconciliation` op | — |
| 9.4 | Start-up: load, pull, reconcile, adopt or cancel orphans per config, rebuild stops before new signals | ✅ | `bot/oms/recovery.py`; `tests/oms/test_crash.py`, `test_crash_chaos.py` | — |
| 9.4 | Fills while disconnected recovered from execution history | ✅ | `OrderManager` `executions_since`; `tests/oms/test_handle_and_recovery_paths.py` | — |

## §10 Backtester

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 10 | Event-driven, same strategy + Risk Engine + rules code | ✅ | `tests/backtest/test_engine.py`, `test_paper_parity.py` | — |
| 10 | Fill models: spread, volume slippage, partial fills, queue approximation, gap-through-stop, full cost models | ✅ | `bot/backtest/fills.py`; `tests/backtest/test_engine.py` | — |
| 10 | No look-ahead; leaky strategy must fail | ✅ | `tests/backtest/test_metrics_lookahead.py` | — |
| 10 | Walk-forward, Monte Carlo reshuffle and bootstrap, sensitivity heatmaps | ✅ | `walkforward.py`, `montecarlo.py`, `sensitivity.py`; `tests/backtest/test_analysis.py` | — |
| 10 | HTML + PDF report with IS vs OOS separated and cost breakdown | ✅ | `tests/backtest/test_report.py` | — |

## §11 Compliance

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 11 | `jurisdiction` (customer) and `seller_jurisdictions` (license) | ✅ | `bot/core/config.py`; `tests/compliance/test_gate.py` | — |
| 11 | India: Algo-ID, static IP, OPS, 5-year retention, white-box export, `docs/india-compliance.md`, SELLING_CHECKLIST items | ✅ | `tests/compliance/*`; docs present | — |
| 11 | US: PDT checks, SSR and LULD awareness, wash-sale tagging | ✅ | `tests/compliance/test_gate.py`, `bot/compliance/tax.py`; SSR now triggers and carries over in the running bot (BUG-038); LULD bands and halts: a halted stock's quotes go stale and the freshness guard refuses it (no adapter reports LULD bands) | — |
| 11 | EU/UK product eligibility (broker rejects + blocklist) | ✅ | `tests/compliance/test_gate.py` | — |
| 11 | China Stock Connect / restricted markets: no day trading, daily limits | ✅ | `bot/markets/rules/china/exchanges.yaml` (`day_trading: prohibited`, 10 %); `tests/test_rules.py` | — |
| 11 | Audit trail export, tax-lot CSV, data retention settings | ✅ | `tests/compliance/test_exports_oms.py`; `bot/compliance/retention.py` | — |

## §12 AI layer

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 12 | Advisory only, never in the order path | ✅ | `tests/risk/test_isolation.py`, `tests/ai/test_safety_and_injection.py` | — |
| 12.1 | Trade reviewer (opt-in per strategy), strict JSON, 10 s timeout, malformed twice → skip | ✅ | `tests/ai/test_reviewer.py`; the runner reviews rule-approved entries of opted-in strategies before sizing (skip sends nothing, reduce lowers the allocator weight, the verdict goes into the trade); `tests/runtime/test_ai_runtime.py` (4) | G-08 closed |
| 12.2 | Reflection after each closed trade and end of day | ✅ | `TradingApp.reflect_once` (5-minute loop) writes a lesson per closed trade and sends the daily summary; lessons persist in `data/ai_lessons.db` (BUG-045); `tests/runtime/test_ai_runtime.py::test_closed_trades_get_a_lesson_and_the_day_a_summary` | G-08 closed |
| 12.3 | Research assistant | ✅ | `ask` op; `tests/ai/test_budget_commands_memory.py` | — |
| 12.4 | Natural-language control → whitelisted commands, confirm for trades/settings | ✅ | `command` / `command_confirm` ops; `tests/ai/test_safety_and_injection.py` | — |
| 12 | Model routing Haiku 4.5 / Sonnet 5.5 / Opus 5.5, customer's own key | ✅ | `bot/ai/config.py` | — |
| 12 | Token efficiency: rule-filtered candidates only, prompt caching, Batch API for nightly/monthly, 5-10 lessons, summarised features, short JSON, daily budget with graceful degradation | ✅ | `bot/ai/client.py` (`cache_control`, batches), `budget.py`; `tests/ai/test_budget_commands_memory.py` | — |
| 12 | Injection defence for news, webhooks, Telegram, external text (fixtures) | ✅ | `tests/ai/test_safety_and_injection.py` | — |

## §13 Control surfaces

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 13 | Dashboard (responsive): banner, equity/P&L, positions, limit gauges, breakers, allocation, journal, backtest runner, promotion approve/reject, compliance exports, kill switch | ✅ | `bot/interfaces/static/index.html` (all cards), `tests/interfaces/test_dashboard.py` | — |
| 13 | Telegram: whitelist, `/status /pnl /positions /risk /pause /resume /freeze /kill /login /ask`, 60 s inline confirms | ✅ | `tests/interfaces/test_telegram_notify.py` | — |
| 13 | Telegram push alerts: fills, breaker trips, reconciliation, token expiry, preflight failures | ✅ | fills now push (`OrderManager.fill_notify`, `_make_fill_notify`); `tests/oms/test_core.py` (2); the rest existed | G-18 closed |
| 13 | Daily and weekly reports | ✅ | `_report_loop`; `tests/interfaces/test_reports_pdf.py` | — |
| 13 | CLI parity | ✅ | `tests/interfaces/test_ops_cli_hotkey.py::test_every_operation_exists_on_the_dashboard_the_cli_and_nowhere_else_unlisted` | — |
| 13 | Webhooks HMAC, timestamped, replay-protected | ✅ | `tests/webhooks/test_tradingview.py` | — |
| 13 | E-mail, Telegram, optional SMS | ✅ (fakes) / ⛔ live delivery | `bot/interfaces/notify.py` | ⛔ SMTP/SMS accounts |

## §14 Security

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 14 | Secrets in keychain / Docker secrets / env; never in code, logs, DB, prompts (canary) | ✅ | `tests/security/test_system_canary.py`, `tests/test_config_secrets.py` | — |
| 14 | Dashboard password + TOTP, HTTPS, session timeout, IP allowlist | ✅ | `tests/interfaces/test_auth.py`, `tests/runtime/test_feeds_app.py::test_the_dashboard_really_serves_over_https_from_the_running_app` | — |
| 14 | Broker sockets bound to localhost | ✅ | IBKR/MT5 bridge default `127.0.0.1`; `tests/brokers/test_ibkr.py`, `test_mt5.py` | — |
| 14 | Crypto keys withdrawals disabled (preflight checks) | ✅ | `tests/interfaces/test_preflight.py` (crypto keys), `tests/brokers/test_ccxt.py` | — |
| 14 | **Encrypted DB backups** | ✅ (SQLite) / ⛔ PostgreSQL (`pg_dump` is the database's own tool) | `bot/core/backup.py`, `bot backup create/list/verify/restore`, daily loop (`backup.enabled`, secret `backup_passphrase`); `tests/test_backup.py` (10), `tests/runtime/test_backup_runtime.py` (5) | G-02 closed |
| 14 | pip-audit and pinning in CI; signed releases | ✅ / ⛔ (signing key) | `.github/workflows/ci.yml`, `uv.lock`, `bot/updates.py` | — |

## §15 Known bug classes

All 30 rows have prevention code and a named passing test (`docs/bug-matrix.md`, guarded by `tests/test_bug_matrix.py`). Rows whose
*running-bot* wiring is incomplete are listed here; Phase C re-checks each row's test against SPEC's wording.

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 15.1-5, 7-12, 14-19, 21-25, 27-30 | as tabled | ✅ | `docs/bug-matrix.md` | Phase C re-check |
| 15.6 | Daily instrument-master refresh | ✅ | daily reload, changed specs applied with an alert, new entries stop while the files are out of date; `tests/runtime/test_feeds_app.py::test_the_instrument_master_is_reloaded_when_the_day_changes` | G-14 closed |
| 15.13 | Token buckets per adapter per endpoint, from docs | ✅ / ⛔ | several brokers' limits are UNVERIFIED until live | ⛔ each broker's real limits (Fyers, Saxo, Schwab and others) until a live account |
| 15.20 | Corporate actions: detect, adjust stops and history, alert | ✅ | `bot/runtime/corporate.py::CorporateActionRunner` applies due splits/bonuses (positions, stops, the bars the bot keeps) from `data/corporate_actions.yaml` and any source offering `corporate_actions()`, once, 15 min before they take effect, with alerts; `tests/runtime/test_corporate_runtime.py` (4), `tests/oms/test_corporate_actions.py`. An automatic provider feed is G-17 | G-23 closed |
| 15.26 | 14-day soak | ⛔ | harness ready, 2-hour soak passed (`TASK6_REPORT.md`); the 14-day run is the seller's | ⛔ hardware/time |

## §16 Commercial packaging

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 16 | One-command Docker Compose for Linux/macOS/Windows; VPS and small-PC guides | ✅ / ⛔ (never built here) | `deploy/`, `tests/test_packaging.py`, `docs/guides/` | ⛔ Docker host |
| 16 | First-run wizard: connect → preflight → profile → strategies → live or paper | ✅ | `tests/interfaces/test_wizard.py` | — |
| 16 | Signed license keys, machine binding with transfer allowance, offline grace, seller ceilings | ✅ | `tests/licensing/test_licensing.py`, `test_machine.py` | — |
| 16 | Tiers: Standard (1 broker, core strategies, dashboard, Telegram), Pro (all adapters, full library, learning, AI) | ✅ | enforced at LIVE start-up (`_enforce_license_tier`: brokers by adapter type, accounts, adapters, strategies, learning, AI; every violation listed); `tests/licensing/test_licensing.py` (9) | G-20 closed |
| 16 | Enterprise / white-label: branding, multi-account, priority support | ✅ (branding: product name in the dashboard) | `Feature.WHITE_LABEL` -> `branding.product_name` titles the dashboard app; multi-account: credentials are per entry name (`tests/runtime/test_supervisor_credentials_state.py::test_two_accounts_of_one_broker_use_their_own_credentials`), the license enforces it (`LicenseManager.check_accounts`: a second account of one broker needs the multi-account feature, at most `max_accounts` per broker; `tests/licensing`) | G-20 closed |
| 16 | Daily/weekly PDF and Telegram reports, monthly statement, tax-lot export | ✅ | `tests/interfaces/test_reports_pdf.py`, `tests/compliance/test_exports_oms.py` | — |
| 16 | Docs site: per-broker quick-starts (every Indian broker), risk guide, strategies, troubleshooting, FAQ, video outlines | ✅ | `mkdocs.yml`, `docs/`, `tests/test_docs.py` | — |
| 16 | Transparency pack: reproducible walk-forward with OOS labelled; dated track record from the seller's account | ✅ tooling / ⛔ data | `tools/transparency_pack.py`, `bot/compliance/track_record.py`; real data and the seller's account needed | ⛔ |
| 16 | Legal files: EULA, DISCLAIMER (all listed points), privacy notice, opt-in telemetry | ✅ / ⛔ lawyer | `LICENSE`, `DISCLAIMER.md`, `PRIVACY.md`, `tests/test_telemetry.py` | ⛔ lawyer |
| 16 | Signed releases with changelog; no auto-apply with LIVE positions open; rollback | ✅ | `tests/test_updates.py`, `tests/runtime/test_update_cmd.py` | — |
| 16 | No promised returns anywhere | ✅ | `tools/copy_check.py`, `tests/test_copy_check.py` | — |

## §17 Milestones and §19 deliverables

| SPEC § | Requirement | Status | Evidence | Action |
|---|---|---|---|---|
| 17 | Milestones 1-13 | ✅ / ⛔ | every gap above is closed or blocked with a reason; milestone 14 (hardening) is `RELEASE_READINESS.md` | ⛔ items listed there |
| 17.14 | 14-day soak across ≥ 4 adapters in paper + small live validation on the seller's account | ⛔ | `tools/soak.py`, `tools/live_validation.py`; seller | ⛔ |
| 19 | Source, tests, Docker, dashboard, Telegram, CLI, Adapter SDK, rule packs, strategy library with reports, docs site, DECISIONS, bug matrix, DISCLAIMER, LICENSE, SELLING_CHECKLIST, release scripts | ✅ (strategy reports on synthetic data; some rule-pack numbers need the seller's review) | repository root; `tools/seller/releasectl.py` | ⛔ real-data strategy reports, lawyer review |

## §18 Acceptance criteria

Evaluated one by one in Phase E (`RELEASE_READINESS.md`). Current state: as in `RELEASE_REPORT.md` (criteria 1, 2, 6, 12 partly ⛔).

## Contradictions between SPEC.md and what Tasks 1-6 built (and inside SPEC.md)

| # | Where | SPEC says | Built | Resolution |
|---|---|---|---|---|
| C-1 | §3 stack | React or HTMX dashboard | plain JavaScript front end, no build step | Keep: SPEC lists stack *defaults*, and §0 allows reversible defaults recorded in DECISIONS (91). |
| C-2 | §6.8 | AI-assisted swing = rule-based candidates + **Claude review** | rule-based advisor only | Follow SPEC: G-08 wires the Claude reviewer into the runner for strategies that opt in; `ai_swing` opts in by default when the AI layer is enabled (DECISIONS 92). ✅ |
| C-3 | §8.3 / §8.4 | every position keeps a live protective stop; a reconciliation mismatch halts the adapter | the Risk Engine also refuses a *synthetic stop's exit* during the circuit breaker's 30 s cool-off after a dropped connection (Task 2 decision 30) | Follow SPEC priority 1: a protective exit that only reduces a position is allowed through the circuit cool-off; it is still refused during a reconciliation mismatch (the quantity is unknown). Decided in DECISIONS 93, implemented with G-24 (✅). |
| C-4 | §1 | SHADOW mode is used by the learning loop alongside LIVE | the pipeline has a SHADOW stage, but nothing runs it | Follow SPEC: G-07. |
| C-5 | §16 tiers | Standard is limited to 1 broker and core strategies; Pro unlocks AI and learning | enforced only when the wizard writes the configuration | Follow SPEC: G-20 enforces at start-up of the running bot (LIVE). |
| C-6 | §6.7 vs §8.2 | §6.7: options spreads require the Aggressive profile; §8.2 table: "spreads only" for Balanced too | the Risk Engine's options policy allowed Balanced | Follow the stricter: the runner refuses a spread unless the profile is Aggressive (DECISIONS 100; `tests/runtime/test_options_spreads_runtime.py::test_spreads_need_the_aggressive_profile_even_though_balanced_allows_spreads`). ✅ |

## Phase B work list (safety-first order)

| Gap | Area | Work |
|---|---|---|
| G-09 | Risk/OMS | margin monitor: on CRITICAL margin, reduce largest-risk positions first through the OMS, alert |
| G-10 | Risk/system | heartbeat monitor loop: prolonged-outage alerts independent of orders; configurable auto-flatten wired to the kill switch |
| G-24 | OMS | protective exits pass the circuit cool-off (C-3) |
| G-13 | OMS/rules | rule-pack validation of every order immediately before it is sent |
| G-11 | Risk data | event calendar file (+ provider interface) loaded by the running bot |
| G-12 | Risk data | sector map (configuration / instrument master) and bars-based correlation provider; ADV to the OMS |
| G-23 | OMS | corporate actions from a data file applied by the running bot (stops adjusted, alert) |
| G-14 | Rules | daily instrument-master refresh in a long-running bot |
| G-04 | Rules/strategies | market state (circuit lock, halt) visible to strategies |
| G-15 | Rules | international packs: tick tables, price limits, short-sale rules and fees from current official sources |
| G-16 | Adapters | Tradovate history and quotes, Breeze history, Alpaca crypto data |
| G-06 | OMS/learning | complete trade attribution (entry fees, entry signal/order time, slippage, MAE/MFE, AI verdict, parameters hash) |
| G-05 | Learning | allocator downweights and flags negative after-cost expectancy |
| G-07 | Learning/runtime | weekly optimiser evaluator, monthly distiller, SHADOW runner, ramp advance in the running bot |
| G-08 | AI | trade reviewer per-strategy opt-in in the runner; reflection after closed trades and end of day |
| G-03 | Strategies/OMS | executable defined-risk options spreads (option chain, legged execution long-leg first, max-loss sizing) |
| G-18 | Interfaces | fill notifications |
| G-19 | Interfaces | request rate limit on the dashboard API and control socket |
| G-17 | Data | external sources implemented from current docs (FMP, Polygon, Alpha Vantage; TrueData/Quiver where the docs allow) |
| G-20 | Licensing | tier enforcement in the running bot; white-label branding in the dashboard; multi-account |
| G-01 | Packaging | Prometheus metrics endpoint |
| G-02 | Security | encrypted database backups (and restore) |

## Totals

Counted over the requirement rows above (a row with two statuses counts as its worse code status; "✅, live check ⛔" means the code and its
tests are complete and only a check against a real service remains).

| Status | After Phase A | Final (after Task 7) |
|---|---|---|
| ✅ | 155 | 188 |
| ✅, live check or another outside dependency ⛔ | 10 | 19 |
| 🟡 partial | 36 | 0 |
| ❌ missing | 6 | 0 |
| ⛔ blocked (nothing buildable left) | 2 | 2 |
| **Rows** | **209** | **209** |

The exit gate (every requirement ✅ or ⛔ with a reason) holds: no row is 🟡 or ❌. The 21 rows that carry a ⛔ are code-complete and tested
wherever code can be; each names what is needed (broker sandboxes and live accounts, TrueData documentation, a PostgreSQL server, SMTP/SMS accounts,
the offline signing key, a lawyer, real data for strategy reports, a Docker host, and the two 14-day soak rows). `RELEASE_READINESS.md` repeats them.

**How the final state was checked.** Besides the row-by-row work, the evidence column was audited mechanically: every file and every `file::test` cited in
a row (about 300 file references, 47 of them to a specific test) was looked up in the repository, and every stale one corrected (`promotion.py::compare` is `beats`). The two `data/*.yaml` entries are
customer files created at run time, not repository files. Work-list numbers G-21 and G-22 were never assigned; the list runs G-01 to G-20, G-23 and G-24.

## Phase B log

(entries are added as each gap closes)

* **G-09 margin monitor** — `MarginMonitor` (OMS) closes the adapter's largest-risk position through the Risk Engine's exit approval while margin usage is CRITICAL, one at a time with a settle interval, skipping instruments with a working exit, alerting at every step; unusable limits change nothing and alert. Tests: `tests/oms/test_margin_monitor.py` (6), runtime wiring test.
* **G-10 outages** — `OutageMonitor` runs on its own timer: one CRITICAL alert when an outage becomes prolonged (also for a component that never beat), INFO on recovery, the feed judged only while a traded market is in session; `heartbeats.auto_flatten` (off by default) flattens once per outage through the control plane's audited flatten. `HeartbeatRegistry.register(at=)` and `.configure()`. Tests: `tests/runtime/test_outage.py` (8).
* **G-24 / C-3 exits during outages** — a reduce-only exit passes an open circuit (`AdapterHandle.call(protective=)`, `OrderManager.submit`), an "unreachable" reconciliation flag (`ReconciliationFlags.flag(exits_allowed=)`, persisted) and a silent market-data feed (`register(gates_exits=False)`); a real position difference and an authentication block still stop it. Tests: `tests/risk/test_exits.py` (3 new), `tests/oms/test_core.py::test_an_exit_passes_an_open_circuit_but_an_entry_does_not`, `::test_an_authentication_block_stops_exits_too`, `tests/oms/test_reconcile_killswitch_sessions.py` (2 new); the 150-seed chaos run passes.
* **G-13 rules before sending** — `validate_presend` (structural rules; session and band stay with the approval, judged against the market then) runs in `_send` immediately before the write-ahead SUBMITTING step; a refused order is stored REJECTED (`RULES: ...`) with an alert, and a refused protective order falls back to a synthetic stop as any broker refusal does. Protective stop and target prices are put on the tick grid the safe way. Tests: `tests/oms/test_presend_rules.py` (4).
* **G-11 event calendar** — 49 scheduled high-impact events to the end of 2027 where published (BLS only to December 2026, hence `valid_until` 2026-12-31), each with its source; customer file layered and re-read; events can carry a duration (BoJ, RBI, budget); an ended calendar refuses new entries (DECISIONS 94), preflight `event_calendar` check, daily warning 14 days before the end; the soak harness supplies its own covering calendar. Tests: `tests/test_event_calendar.py` (6), preflight cases (3).
* **G-12 sectors, correlations, ADV** — `risk_data.sectors` (configuration) and `BarCorrelations` (from the bars the bot keeps) reach every risk context, book position and pending order; unknown stays unknown (the engine's safe default); the OMS gets the bars' ADV for slicing. Tests: `tests/runtime/test_correlation.py` (5), runner-context test.
* **G-23 corporate actions** — `CorporateActionRunner` (60 s loop) reads `data/corporate_actions.yaml` (re-read on change, last good list kept) and adapter/data sources, applies each split or bonus once from 15 minutes before it takes effect (`apply_corporate_action` is idempotent and write-ahead), and back-adjusts the bars it holds only for actions that became due while it ran (history loaded later comes adjusted from the broker). Tests: `tests/runtime/test_corporate_runtime.py` (4).
* **G-14 daily instrument master** — a 30-minute loop loads the day's files once the date changes, applies changed specs to the order system and the runner (lot, tick, freeze, multiplier differences alerted), stops new entries for an instrument that left the files, and stops all new entries while a required file is out of date (`master_block`, alerted once each way). Test: `test_the_instrument_master_is_reloaded_when_the_day_changes`.
* **G-04 circuit locks for strategies** — before Task 7 nothing at run time ever set `MarketState.circuit_lock`, so the Risk Engine's circuit-lock check could not fire live either; the lock is now read from the quote against the pack's band, exposed to strategies as `MarketView`, and the runner skips chasing entries. Tests: 2 in `tests/runtime/test_runner_context.py`.
* **G-15 international packs** — Tokyo (ticks, yen daily-limit table via the new `daily_price_limit_table`, short-sale price restriction, hours) from jpx.co.jp; HKEX spread table after phase 2 (3 Aug 2026); ASX/TSX/SGX ticks verified; fee files for every equity pack; the short-sale price test became rule data (`short_sale_trigger_pct`, `short_sale_price_test`) used by US and Japan; the runtime uses yesterday's close (BUG-037) and carries a triggered test to the next trading day (BUG-038). Fee data now has a coverage check (`FeeSchedule.covered_until`, preflight `fee_rules`, daily warning): US fee data ends 31 Dec 2026. Tests: `tests/test_rules.py::TestInternationalPacks` (4), preflight (2), runtime (2).
* **G-16 adapters** — Tradovate quotes and chart history over the market-data WebSocket (`bot/brokers/tradovate/md.py`: open frame, authorize, `md/subscribeQuote`, `md/getChart` until end of history, `md/cancelChart`, `[]` heartbeats), ICICI Breeze history from `/historicalcharts` in chunks, Alpaca crypto quotes and bars from v1beta3; docs read 2026-10-03, unknowns marked UNVERIFIED. Every adapter now implements history and quotes. Tests: Tradovate (3 new, fake WebSocket), Breeze (1), Alpaca (2 changed), contract suite (2 fewer skips).
* **G-06 trade attribution** — a position remembers the order that opened it, the fees paid for it and its price extremes, and accumulates partial exits; the trade is the whole round trip with all costs, entry signal and order times, parameters hash, AI verdict/thesis (passed by the runner with the entry), slippage, MAE/MFE; P&L divides by the price divisor. Every round trip now feeds the consecutive-loss breaker (BUG-040). Tests: `tests/oms/test_trade_journal.py` (5).
* **G-05 negative expectancy** — the nightly allocation halves the size multiplier of, and flags, any strategy with negative after-cost expectancy over its last 30 trades (at least 10); the running bot now acts on the nightly report (flags as alerts, and a demotion with no fallback version pauses the strategy: BUG-042). Tests: 1 allocation, 1 runtime, 1 outage path.
* **G-07 learning loop in the running bot** — configured strategies become the first live versions (BUG-043); the runner follows the live version (BUG-044); a `ShadowRunner` scores SHADOW candidates on the same bars (R-sized hypothetical trades, stop before target, gaps at the open); the weekly job fetches up to 1,500 bars of broker history and builds a `BacktestEvaluator`; the monthly job gets a `Distiller` when the AI layer is on; ramp completion reads the Risk Engine's ramp status. `docs/learning.md`. Tests: `tests/runtime/test_learning_runtime.py` (6).
* **G-08 AI in the running bot** — the runner asks the trade reviewer about every rule-approved entry of an opted-in strategy (summaries only; skip, reduce, proceed; a failing reviewer skips the trade) and stores the verdict with the trade; a reflection loop writes a lesson per closed trade and sends the daily summary; lessons persist on disk (BUG-045). Tests: `tests/runtime/test_ai_runtime.py` (6).
* **G-17 external data sources** — `bot/data/sources.py` (docs read 2026-10-04, nothing called live): Polygon/Massive aggregates (host `api.massive.com`, epoch-ms bars, pagination without a doubled key) and snapshot quote (real bid/ask/last with the snapshot's own nanosecond time, so a stale one looks stale; `None` without a time), Alpha Vantage daily (OHLC scaled onto the adjusted close) and intraday (stamps are US Eastern), both US-only and refusing premium/error replies, FMP daily only (docs returned 403: path UNVERIFIED; intraday refused, timezone unknown). **TrueData is not implemented (⛔ no public API docs; nothing guessed)**; QuiverQuant has no price history. Review found and fixed before commit: fabricated bid=ask quote with `now` timestamp, UTC-vs-Eastern intraday, mixed adjusted/unadjusted bars. Tests: `tests/test_external_sources.py` (9).
* **G-19 request rate limiting** — `RequestRateLimiter` in `bot/interfaces/auth.py`: sliding-window per-key counter (default 60 requests/minute); dashboard wires it in the `guard` middleware per client IP (configurable via `DashboardConfig.requests_per_minute`; 0 disables); control socket wires it in `_handle` per UID (configurable via `ControlServer.__init__`); a refused request gets a 429/error immediately without running the operation. Tests: 4 unit tests in `test_auth.py`, 2 in `test_dashboard.py`, 1 in `test_ops_cli_hotkey.py`.
* **G-02 encrypted backups** — every SQLite database in the data directory is copied with SQLite's online-backup API (consistent while the bot writes), packed with a SHA-256 manifest and encrypted as 1 MiB AES-256-GCM chunks authenticated with their position and a last-chunk flag (scrypt key from the secret `backup_passphrase`, random salt per file). A wrong passphrase, a flipped bit, a dropped/reordered chunk and a truncated file are all refused. Restore verifies into a staging folder first, never overwrites without `--replace`, keeps replaced files as `.pre-restore[.n]`, and refuses to restore over a running bot's data directory. Daily loop with pruning (`keep`), failures alert CRITICAL and never touch trading. PostgreSQL installs are not covered (use `pg_dump`). Also fixed: float `poll` in `SpreadManager` (no-float guard), a key-shaped fake in a test (secrets scanner).
* **G-01 Prometheus metrics** — `bot/interfaces/metrics.py` renders the text exposition (no client library) from the control plane: trading active, kill-switch state, halts, open positions, reconciliation flags, per-strategy pause and allocation multiplier, equity, realized P&L, unprotected positions. Served at `/metrics` on the dashboard (HTTPS, allowlist and rate limit apply) behind a bearer token from the secret `metrics_token`; no token = 404. Tests: 2 in `tests/interfaces/test_dashboard.py`.
* **G-20 tier enforcement** — in LIVE, start-up (`_enforce_license_tier`) refuses a configuration the license does not cover: more brokers than `max_brokers`, an adapter not in the license, a non-core strategy without the full library, the learning loop or AI layer without Pro; every violation is listed in one `BuildError`. PAPER stays free. White-label: the license's `branding.product_name` titles the dashboard app (no license: default name; a missing-claims crash was caught by mypy). Multi-account (several accounts of one broker) is still not supported by the configuration: ❌ remains. Tests: 5 in `tests/licensing/test_licensing.py`, 1 in `test_dashboard.py`.
* **G-18 fill notifications** — `OrderManager.fill_notify` (G-18): an optional async hook `(adapter, fill, order, meta) → None` is called from `_on_fill_core` as a fire-and-forget task after every applied fill; failures are contained. `_make_fill_notify` in `app.py` wires the notifier: `"Fill: {side} {qty} {key} @ {price}"` subject with adapter/kind/strategy/fee detail body; the rate-limit code is `"oms.fill"` (INFO, per the 5-minute window per code; critical fills go out immediately). Tests: `tests/oms/test_core.py::test_fill_notify_is_called_after_a_fill_is_applied`, `::test_fill_notify_failure_does_not_crash_the_order_path`.
* **G-03 options spreads** — `SpreadManager` (`bot/oms/spreads.py`): legged open (long first, write-ahead before anything is sent, short sent only after the long fills completely), short-first close (the long is kept until its short is flat), per-spread guard (stop at half max-loss, take-profit at half credit, close 5 days before expiry), interrupted-open repair on restart. The kill switch sorts short option legs before long ones and refuses to sell a spread's long leg while its short is open. The stop-order watchdog leaves spread legs to the spread guard (no per-leg stop). Integration: `ProtectionManager` skips spread legs; `startup_recovery` skips them; `run_cycle` calls `spreads.check()`; `SessionWatcher._expiry` skips them. Tests: `tests/oms/test_spreads.py` (10). Note: the `OptionsSpreads` strategy stub still raises `NotImplementedError` (option-chain model and legged routing are out of scope for this task).
* **G-03 options spreads, strategy and runner** — `bot/core/options.py` (chain model, vendor quote times kept), `AlpacaAdapter.option_chain` (contracts joined to snapshots; untradable or unquoted contracts left out), `PaperBroker.option_chains`, `ChainBook` (stale chain = no chain), `SpreadSignal` and the optional `OptionContext`, `OptionsSpreads` (trend direction, expected-move short strike, worst-case credit floor), runner `_refresh_chain` and `_handle_spread` (tick-grid limits rounded the safe way, `options_opt_in` now reaches the Risk Engine - before, no live context could ever carry it). Registry status `opt_in`; the backtester ignores spread signals with a warning. Existing tests that asserted the old limitation were replaced by equivalent tests of the new gate (wizard still refuses it, default off, no chain = no trade). The Risk Engine's own checks (fat-finger, freshness, tick, profile) were seen refusing spreads in tests, as intended.
* **G-20 multi-account** — brokers are counted by adapter type (`max_brokers`), accounts per broker by `max_accounts`, and a second account of the same broker needs `Feature.MULTI_ACCOUNT` (`LicenseManager.check_accounts`, used by the LIVE start-up check). Found while doing it: the first G-20 check compared the entry's *label* with the license's adapter list, so `alpaca-main` would have been refused under an `alpaca` license; it now uses the adapter type. Tests: 4 in `tests/licensing/test_licensing.py`, 1 in `tests/runtime/test_supervisor_credentials_state.py`.
