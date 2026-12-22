# Task 6 audit

Started 2026-10-02. This file is the working record for Task 6. Phase 0 is the baseline, taken before any code changes.

> **Repository note:** at the start of Task 6 the folder was not a git repository; a repository (branch `main`, no commits) appeared
> during the session, and the first commit records the Phase 0 baseline plus Phase 1 progress so far. CI only runs once it is pushed to GitHub.

## Phase 0 — Baseline (raw results, before any change)

| Check | Command | Result |
|---|---|---|
| Lint | `ruff check .` | All checks passed |
| Format | `ruff format --check .` | 343 files already formatted |
| Types (strict packages) | `mypy --strict bot/core bot/risk bot/oms bot/markets` | Success: no issues found in 80 source files |
| Types (whole package, project config) | `mypy bot` | Success (196 files) |
| Float ban | `python tools/check_no_float.py` | OK |
| Tests + coverage | `pytest -m "not slow" --cov=bot --cov-branch` (two heavy property tests deselected, see below) | **1471 passed, 77 skipped**, 0 failed, 127.8 s |
| Heavy property tests | the two 100k-example tests, run separately (`--no-cov`) | 2 passed (~45 s) |
| Coverage, overall | | **91 %** (lines 93.4 %, branches 82.3 %) |
| Coverage, `bot/risk` | target ≥ 95 % lines and branches | lines **98.9 %**, branches **96.2 %** ✅ |
| Coverage, `bot/oms` | target ≥ 90 % | lines **88.9 %**, branches **74.7 %** ❌ below target |
| Coverage, others | | ai 91.4/81.8, backtest 89.9/71.1, brokers 92.5/80.7, core 93.4/80.1, data 98.8/96.6, licensing 88.8/70.8, markets 95.4/85.6, strategies 94.5/82.2, webhooks 95.7/89.7 (lines/branches) |
| Dependency audit | `pip-audit --skip-editable` | No known vulnerabilities |
| Copy check | `python tools/copy_check.py` | passed |
| Bandit | `bandit -r bot` (installed in this task: `bandit==1.8.6`) | 57 Low, 1 Medium, 0 High. 45 × B101 `assert` (32 in `bot/risk/engine.py`), 6 × B311 random (backtest simulation), B506 yaml load (`bot/core/dataio.py`, Medium), B110 try/except/pass (`bot/risk/engine.py`), B105 ×3, B603/B404 subprocess (`bot/licensing/machine.py`). **To triage in hunt 15.** |
| Dead code | `vulture bot --min-confidence 80` (installed: `vulture==2.14`) | 5 findings: template unreachable code ×2, `zerodha/adapter.py:163 for_orders` unused, `secrets.py` `format_spec`/`memo` (dunder signature args). 387 lines at 60 % confidence (mostly pydantic fields and protocol members) |
| Unfinished-code scan | `grep -rnE "TODO\|FIXME\|XXX\|HACK\|NotImplementedError" bot/` | Only `bot/brokers/_template/adapter.py` (the Adapter SDK skeleton; intentional, documented in `docs/adapter-sdk.md`) |
| `pass`-only lines | `grep -rnE "^\s*pass\s*$" bot/` | exception subclasses (fine) plus `bot/oms/handle.py:146,159` and `bot/risk/engine.py:1451` inside `except` blocks: **to audit in hunt 4** |
| `...` lines | | Protocol / abstract method bodies only |
| Skips in tests | `grep -rnE "skip\|xfail" tests/` | No `xfail`. `pytest.skip` only in `tests/contract/`: missing sandbox credentials (68), "paper market closed", "cannot force a disconnect", and `test_history_returns_bars_in_order` skipping for every provider without a public `clock` (**weak test, log in hunt 1/11**) |

**Why two tests are deselected under coverage:** `tests/risk/test_sizing.py::test_property_high_precision_inputs_never_exceed_the_limit`
and `tests/risk/test_exits.py::test_property_an_approved_exit_never_increases_exposure` run in about 45 s normally, but take far longer
than 10 minutes under the coverage tracer. They are run separately and they pass. The tests themselves are unchanged. The CI
workflow runs them inside the coverage job, so CI time is a packaging issue to log (LOW).

## Repository map (what each package actually contains)

| Package | Contents |
|---|---|
| `bot/core` | models (`instruments`, `market`, `orders`, `money`, `currency`, `ticks`, `types`, `enums`, `ids`), `config`, `secrets`, `logging` (redaction, rotation), `disk`, `clock` (NTP drift), `dataio`, `decimals`, `journal/` (SQLAlchemy models, Alembic migrations 0001–0003, write-ahead helper) |
| `bot/markets` | `RulePack` (`pack.py`), registry, loader, schedule/sessions, fees, India and US specifics; data files for in, us, uk, eu, jp, hk, au, ca, sg, crypto, forex |
| `bot/data` | instrument master, calendars, freshness guard, FX service, corporate actions, event calendar, market-data Parquet cache with gap repair, external-source stubs |
| `bot/risk` | engine (pre-trade checks), limits/profiles, signing, ceilings, sizing, tokens, breakers, kill switch, heartbeat, ledger, margin, options, rampup, ratelimit, reporting, stops |
| `bot/oms` | manager (submit, retries, fills, cancel, chase), states, store, write-ahead, protection (native/synthetic stops, OCO, watchdog), recovery (reconcile, startup), sessions (MIS, expiry, token), kill-switch bridge, locks, circuit, faults |
| `bot/brokers` | base protocol, restbase, http, ratelimit, backoff, refstate, india helpers, registry, paper simulator, 18 adapters (zerodha, alpaca, ibkr, ccxt, oanda, tradier, upstox, angelone, fyers, dhan, breeze, kotakneo, tradovate, saxo, schwab, ctrader, mt5) + `_template` |
| `bot/backtest` | engine, fills, portfolio, metrics, look-ahead guard, walk-forward, Monte Carlo, sensitivity, synthetic data, HTML/PDF report |
| `bot/strategies` | base plugin interface, indicators, 8 strategies, registry |
| `bot/ai` | gateway, client, budget, safety (injection guard, scrubber), schemas, prompts, lessons (FTS5), reviewer, reflection, research, commands, headlines, service |
| `bot/webhooks` | TradingView receiver (HMAC/passphrase, replay cache, ASGI app) |
| `bot/licensing` | Ed25519 verification, claims/tiers, machine fingerprint, clock guard, revocations, `LicenseManager` |
| `bot/learning`, `bot/interfaces`, `bot/compliance` | **empty packages** (docstring only) |
| `tools/` | float ban, copy check, strategy reports/docs, MT5 bridge, seller license CLI |

## Completion matrix

Legend: ✅ done (test named) · 🟡 partial · ❌ missing · ⛔ blocked (needs something outside the repo)

### Task 1 — Foundation, market rules, data

| Item | Status | Evidence / gap |
|---|---|---|
| 1.1 Repo layout from SPEC §3 | ✅ | all packages present; `tests/test_architecture.py::test_layering` |
| 1.1 Python 3.12, pinned deps, ruff, mypy strict on core/risk/oms/markets | ✅ | baseline above |
| 1.1 Float ban lint | ✅ | `tests/test_no_float_lint.py` |
| 1.1 pytest, hypothesis, coverage, GitHub Actions (lint, types, tests, pip-audit) | ⛔ (CI run) | workflow exists; it has never run because the folder is not a git repo on GitHub. Local equivalents all green |
| 1.1 DECISIONS.md, HANDOFF.md, bug-matrix | ✅ | files present |
| 1.2 Core models (Money, Instrument/Spec, Quote/Bar, Signal, orders, Mode, enums, UTC) | ✅ | `tests/test_models.py`, `tests/test_decimals_money.py` |
| 1.3 Layered config, live default, per-mode DB/ID namespace, secrets wrapper | ✅ | `tests/test_config_secrets.py::TestConfigLayers`, `::TestModeIsolation`, `::TestSecret` |
| 1.4 Journal (events, orders, fills, positions_snapshots, trades), Alembic, write-ahead | ✅ | `tests/test_journal.py::TestEventsAndChain`, `::TestOrdersFillsTrades`, `::TestWriteAhead`, `::TestSchema` |
| 1.4 PostgreSQL supported | ✅ (schema) / ⛔ (live server) | `tests/test_postgres_schema.py` compiles every table and index for the PostgreSQL dialect and checks the append-only guard has a PostgreSQL form; running the migrations against a real server needs one (`database.backend: postgresql` with `postgres_url_template`) |
| 1.4 Log rotation/retention, disk-space check | ✅ | `TestLoggingCanary::test_retention_cleanup`, `TestDiskAndClock::test_disk_space_checks` |
| 1.5 RulePack interface, validate/normalize (tick safe direction, lot down) | ✅ | `tests/test_rules.py`, `tests/test_ticks.py` (property tests) |
| 1.5 Rule data from versioned files, fee files with effective_from + docs | ✅ | `bot/markets/rules/**`, `TestFees`, `docs/rules-data-updates.md` |
| 1.5 India (NSE, BSE, MCX) complete | ✅ | `TestIndiaNseEquity`, `TestIndiaIndexFnO`, `TestMCX`, `tests/test_schedule.py::TestIndia` |
| 1.5 US (NYSE, Nasdaq, CME, CBOE) complete | ✅ | `TestUSEquities`, `tests/test_rules.py::TestCME` (added), schedules in `tests/test_schedule.py` |
| 1.5 Other packs (UK, EU, JP, HK, AU, CA, SG, crypto, forex, China) complete or stubbed and listed in HANDOFF | ✅ | HANDOFF lists which are complete (India, US) and which are partial: sessions and settlement for all, fees only for HK and UK, no price-band or short-sale data outside India/US |
| 1.6 InstrumentMaster daily load, lookups, missing-file flag | ✅ | `tests/test_data_layer.py::TestInstrumentMasterBug6` |
| 1.6 Calendars overridden by packs | ✅ | `TestCalendarsBug22` |
| 1.6 Market data Parquet cache, gap detection/repair | ✅ | `TestMarketDataCache` |
| 1.6 Freshness guard | ✅ | `TestFreshnessGuardBug12` |
| 1.6 Corporate actions | ✅ | `TestCorporateActionsBug20` |
| 1.6 FXService (stale = untradeable) | ✅ | `TestFXBug19` |
| 1.6 Event calendar | ✅ | `TestEventCalendar` |
| 1.6 External sources behind one interface (stubs ok) | ✅ | `TestExternalSourceStubs` |
| 1.7 NTP drift helper | ✅ | `TestDiskAndClock::test_drift_measurement_and_limit` |
| Tests: DST US/EU/AU, IST | ✅ | `tests/test_schedule.py::TestUSDaylightSaving`, `TestEuropeDaylightSaving`, `TestAustraliaDaylightSaving`, `TestIndia` |
| Tests: rule packs NSE eq, NSE F&O, MCX, NYSE, CME | ✅ | `tests/test_rules.py::TestCME` added |
| Tests: paper/live isolation | ✅ | `tests/test_journal.py::TestModeIsolationBug28` |
| Done: `docs/architecture.md` | ✅ | present |

### Task 2 — Risk Engine

| Item | Status | Evidence / gap |
|---|---|---|
| Design rules 1–7 (deterministic, fail closed, token, signed limits, ceilings, isolation, logged) | ✅ | `tests/risk/test_determinism.py`, `test_chaos.py`, `test_tokens.py`, `test_limits_signing.py`, `test_isolation.py`, `test_engine_baseline.py` |
| 2.1 RiskLimits + 3 profiles + configurable extras | ✅ | `tests/risk/test_components.py`, `test_limits_signing.py` |
| 2.1 Live ramp-up multiplier (risk side) | ✅ | `tests/risk/test_policy_checks.py` (ramp, persist-failure case); wiring and acknowledgement: Task 4 A.4 ✅ (`tests/interfaces/test_service.py::test_ramp_up_can_only_be_acknowledged_off_with_the_exact_text_and_2fa`) |
| 2.2 Sizing (fixed fractional, round down, vol targeting, capped Kelly, multipliers only reduce, stale equity rejects) | ✅ | `tests/risk/test_sizing.py` incl. 100k property test |
| 2.3 Pre-trade checks 1–14 in order | ✅ | `tests/risk/test_adversarial.py`, `test_policy_checks.py`, `test_edge_paths.py` |
| 2.3 Exits differently; flatten only market rules | ✅ | `tests/risk/test_exits.py` |
| 2.4 Protective stop registry, synthetic stop policy, margin monitor | ✅ | `tests/risk/test_components.py`, `tests/oms/test_protection.py` |
| 2.5 Breakers (daily, weekly, drawdown + 2FA re-arm, consecutive losses, volatility), persistence | ✅ | `tests/risk/test_breakers.py` |
| 2.6 Heartbeats, clock-drift guard, reconciliation flag | ✅ | `tests/risk/test_chaos.py`, `test_components.py` |
| 2.7 Kill switch (freeze/flatten, idempotent, persists, 2FA re-arm, < 5 s with mocks) | ✅ | `tests/risk/test_killswitch.py` |
| 2.8 Reporting API | ✅ | `bot/risk/reporting.py`; covered in `tests/risk/test_components.py` (to confirm in hunt 1) |
| 2.9 `docs/risk.md`, bug-matrix rows | ✅ | present |
| Tests: property ≥ 100k, adversarial, chaos, breakers, isolation, exits, determinism | ✅ | listed above |
| Tests: `bot/risk` coverage ≥ 95 % lines and branches | ✅ | 98.9 % / 96.2 % |

### Task 3 — OMS, adapters, backtester, strategies

| Item | Status | Evidence / gap |
|---|---|---|
| A.1 State machine, persisted before side effect, illegal transitions raise | ✅ | `tests/oms/test_core.py`, `bot/oms/states.py` |
| A.2 Single entry point + scan test | ✅ | `tests/oms/test_core.py::test_only_the_oms_and_the_adapters_call_place_order` |
| A.3 Idempotency, status-before-retry, backoff, circuit, single reconnect owner | ✅ | `tests/oms/test_core.py`, `test_crash.py` |
| A.4 Slicing (freeze qty), parent/child, limit-first + chase, market only for exits/kill, OCO emulation, per-instrument lock | ✅ | `tests/oms/test_smart_orders.py`, `test_protection.py` |
| A.4 Slicing by % of ADV | ✅ | was configured but unused (`max_adv_fraction`); now implemented with a slice cap: `tests/oms/test_smart_orders.py::test_entries_are_sliced_by_average_daily_volume`, `::test_too_many_slices_is_refused_before_anything_is_sent` |
| A.5 Native/synthetic stops, qty = filled, watchdog, gap-through | ✅ | `tests/oms/test_protection.py` |
| A.6 Reconciliation loop, startup sequence, fill recovery on reconnect | ✅ | `tests/oms/test_reconcile_killswitch_sessions.py`, `test_crash.py` |
| A.7 Kill switch wiring, < 5 s | ✅ (simulated latency) / ⛔ (real paper adapters) | `test_kill_switch_finishes_inside_five_seconds_across_six_adapters`; a real measurement needs sandbox credentials |
| A.8 MIS square-off, expiry close/roll, token expiry | ✅ | `tests/oms/test_reconcile_killswitch_sessions.py` |
| A.9 OMS tests (crash at every transition, timeout no-dup, fragmented fills, mismatch blocks, race) | ✅ | `tests/oms/test_crash.py`, `test_core.py`, `test_protection.py` |
| B.1 BrokerAdapter protocol, contract suite, skip without creds, token buckets | ✅ | `tests/contract/`, `tests/brokers/test_registry.py` |
| B.1 Contract `test_history_returns_bars_in_order` | ✅ | now runs for every provider (fakes must return bars; only adapters with no history API skip, with the reason) |
| B.2 Kite, IBKR, Alpaca pass contract on paper/sandbox | ⛔ | needs Kite (no sandbox: live account), IBKR paper TWS/Gateway, Alpaca paper keys |
| B.2 Zerodha Algo-ID / strategy-ID on every order | ✅ | the broker attaches the exchange Algo-ID (no API field exists); the compliance gate refuses entries for a strategy with no recorded Algo-ID and writes it into the audit record of every order (`tests/compliance/test_gate.py`, `test_exports_oms.py`) |
| B.2 Remaining Indian brokers, CCXT, MT5, cTrader, OANDA, Saxo, Schwab, Tradier, Tradovate | ✅ (fakes) / ⛔ (sandbox) | per-adapter tests + contract providers; Fyers/Saxo/Schwab written from partly unreadable docs (listed UNVERIFIED) |
| B.2 CCXT withdrawals-disabled key check | ✅ | `CcxtAdapter.withdrawals_disabled()` (Binance `apiRestrictions.enableWithdrawals`, docs read); `tests/brokers/test_ccxt.py::test_withdrawal_permission_is_read_where_the_venue_exposes_it` |
| B.2 TradingView receiver | ✅ | `tests/webhooks/test_tradingview.py` |
| B.3 Adapter SDK (template, harness, doc) | ✅ | `bot/brokers/_template/`, `docs/adapter-sdk.md` (now covers `restbase.py`, `wire_number`, `utc_from` and the quick-start generator) |
| C Backtester: same code paths, fill models, Indian costs, next-bar, leaky strategy caught, survivorship warning, walk-forward, Monte Carlo, sensitivity, HTML/PDF report, paper simulator | ✅ | `tests/backtest/*` (`test_metrics_lookahead.py` leaky strategy, `test_report.py`) |
| C Survivorship: point-in-time universe loader | ✅ | `bot/backtest/universe.py`; `tests/backtest/test_universe.py` |
| D 8 strategies with docs and walk-forward reports | ✅ | `bot/strategies/*`, `docs/strategies/*`, `tests/strategies/*` |
| Done: bug-matrix rows updated | ✅ | all 30 rows done: `docs/bug-matrix.md`, `tests/test_bug_matrix.py` |
| Done: HANDOFF for Task 4 | ✅ | |

### Task 4 — Live startup, AI, learning, interfaces

| Item | Status | Evidence / gap |
|---|---|---|
| A.1 Modes; switching needs stop + flatten/confirm + 2FA; separate DBs and ID namespaces | ✅ | `tests/interfaces/test_modes.py` (`test_switch_to_paper_and_back_needs_2fa_each_time`, `test_open_positions_must_be_flattened_or_confirmed`, `test_live_and_paper_use_separate_databases_and_id_namespaces`) |
| A.2 Live Preflight, one test per check | ✅ | `tests/interfaces/test_preflight.py::test_each_failing_check_blocks_live_start` (17 cases) + session, crypto-key, storage and fail-closed tests; `test_modes.py::test_live_start_is_blocked_by_a_failing_preflight_but_paper_is_not` |
| A.3 First-run wizard (paper path and live dry run) | ✅ | `tests/interfaces/test_wizard.py::test_paper_path_end_to_end`, `::test_live_dry_run_walks_the_whole_path_and_saves_nothing_final`; terminal front end `bot setup`: `tests/runtime/test_cli_entrypoints.py` |
| A.4 Ramp-up wiring | ✅ | Risk Engine tests (unchanged); the ramp-up acknowledgment is now reachable from the dashboard/CLI: `tests/interfaces/test_service.py::test_ramp_up_can_only_be_acknowledged_off_with_the_exact_text_and_2fa` |
| B AI layer | ✅ | `tests/ai/*` |
| C.1 Journal analytics + measured costs | ✅ | `tests/learning/test_analytics_regime.py` |
| C.2 Regime detection (explainable labels, optional HMM, stored on trades) | ✅ | `tests/learning/test_analytics_regime.py`, `tests/oms/test_core.py::test_the_regime_label_known_at_entry_is_stored_on_the_trade` |
| C.3 Allocation (Thompson sampling, cap/floor/weekly change/correlation, multiplier <= 1) | ✅ | `tests/learning/test_allocation.py`, `tests/learning/test_loop.py` |
| C.4 Weekly walk-forward re-optimisation (plateaus, DSR, PBO, OOS >= 30 %) | ✅ | `tests/learning/test_optimizer.py`, `tests/learning/test_stats.py` |
| C.5 Monthly distillation (candidates only) | ✅ | `tests/learning/test_distill.py` |
| C.6 Promotion pipeline, immutable versions, rollback, auto-demotion | ✅ | `tests/learning/test_versions_promotion.py`, `tests/learning/test_loop.py` |
| C.7 Learning cannot write limits or read keys; overfit candidate rejected | ✅ | `tests/risk/test_isolation.py`, `tests/learning/test_loop.py::test_the_loop_never_calls_approve_and_the_package_never_writes_limits_or_touches_keys`, `tests/learning/test_optimizer.py` |
| D Dashboard (FastAPI, password + TOTP, HTTPS, session timeout, IP allowlist) | ✅ | `tests/interfaces/test_dashboard.py`, `test_auth.py` |
| D Telegram (whitelist, 60 s confirms, push alerts, reports, /login) | ✅ | `tests/interfaces/test_telegram_notify.py` |
| D CLI (full parity) and local hotkey | ✅ | `tests/interfaces/test_ops_cli_hotkey.py::test_every_operation_exists_on_the_dashboard_the_cli_and_nowhere_else_unlisted` |
| D Notifications (Telegram, e-mail, SMS via a customer provider) | ✅ | `tests/interfaces/test_telegram_notify.py` (fakes; no real SMTP/SMS gateway was used: ⛔ for a live delivery check) |
| D Kill switch from dashboard, Telegram, CLI and hotkey | ✅ | `test_dashboard.py::test_flatten_and_freeze_from_the_dashboard_need_no_code`, `test_telegram_notify.py::test_freeze_and_kill_work_from_telegram_after_confirm`, `test_ops_cli_hotkey.py::test_the_cli_drives_the_running_bot`, `::test_the_hotkey_freezes_through_the_control_socket_with_debounce` |
| (glue) Runtime: composition root, strategy runner, feeds, supervisor, `bot run` | ✅ (paper simulator) | `tests/runtime/*` incl. `test_feeds_app.py::test_the_paper_bot_starts_trades_and_stops_without_closing_anything`; real brokers ⛔ (credentials) |

### Task 5 — Compliance, packaging, hardening

| Item | Status | Evidence / gap |
|---|---|---|
| A Compliance module (India Algo-ID and OPS, US margin/PDT, EU/UK blocklist, restricted markets, audit/tax/strategy exports, retention) | ✅ | `tests/compliance/test_gate.py`, `test_exports_oms.py`, `test_track_record.py`; `docs/compliance.md`, `india-compliance.md`, `us-compliance.md` |
| B Licensing (keys, binding, grace, tiers, seller CLI) | ✅ | `tests/licensing/test_licensing.py` |
| B Licensing wired into the running product (ceilings to the Risk Engine, entry gate, trusted keys) | ✅ | `tests/runtime/test_licensing_wiring.py`, `bot/licensing/trusted_keys.py` |
| C Installer (Docker Compose, Linux/macOS/Windows), VPS and small-PC guides | ✅ (not run on a real Docker host: ⛔) | `deploy/`, `tests/test_packaging.py` (hardening rules, installer syntax), `docs/guides/{install,vps,small-pc}.md` |
| C Signed updates, no auto-apply with LIVE positions open, rollback | ✅ | `bot/updates.py`, `bot/runtime/update_cmd.py`, `tools/seller/releasectl.py`; `tests/test_updates.py`, `tests/runtime/test_update_cmd.py` |
| C Reports (daily/weekly/monthly, PDF, Telegram, tax-lot export) | ✅ | `tests/interfaces/test_reports_pdf.py`, `test_dashboard.py::test_reports_are_served_as_text_and_as_pdf_files`, `tests/compliance/test_exports_oms.py` (tax lots) |
| C Docs site (MkDocs) with a quick-start for every adapter, guides, FAQ, video outlines | ✅ (site not built: `mkdocs` is a docs-only dependency) | `mkdocs.yml`, `docs/quickstart/*` (generated from the adapters by `tools/gen_quickstarts.py`), `tests/test_docs.py` |
| C Transparency pack and track-record template | ✅ | `tools/transparency_pack.py`, `bot/compliance/track_record.py`, `tools/seller/trackrecord.py`; `tests/test_transparency_pack.py`, `tests/compliance/test_track_record.py` |
| C Legal templates, SELLING_CHECKLIST, copy check in CI, opt-in telemetry | ✅ (lawyer's review ⛔) | `LICENSE`, `DISCLAIMER.md`, `PRIVACY.md`, `SELLING_CHECKLIST.md`, `tests/test_copy_check.py`, `bot/telemetry.py` + `tests/test_telemetry.py` |
| D.1 Bug matrix 30/30 | ✅ | `docs/bug-matrix.md`; `tests/test_bug_matrix.py` fails if a row is not done or names a missing test |
| D.2 Soak harness and a short soak | ✅ (the 14-day run itself ⛔: seller, release hardware) | `tools/soak.py`, `docs/soak.md`, `tests/test_soak.py` |
| D.3 Live-validation checklist and scripts | ✅ (the live run ⛔: seller, own account) | `tools/live_validation.py`, `docs/live-validation.md`, `tests/test_live_validation.py` |
| D.4 Security review (secrets scan, canary, dependencies, dashboard auth, webhooks, file permissions) | ✅ | `tools/security_check.py`, `docs/security-review.md`, `tests/security/*` |
| D.5 RELEASE_REPORT.md, signed artifacts, tag | ✅ (report) / ⛔ (signed artifacts, tag) | `RELEASE_REPORT.md` (13 criteria with evidence and the seller's open steps); artifacts are signed with the seller's offline key (`tools/seller/releasectl.py`); the version is 1.0.0rc1 and no tag was created |

## Remaining work, ordered by safety impact (Phase 0 step 5)

1. **Risk Engine:** no open completion items. The bug hunt (Phase 2) starts here.
2. **OMS / submission / stops / kill switch / reconciliation:** coverage 88.9 % (target 90 %); ADV-based slicing to verify; bug-matrix #13/#18/#20 OMS-side items (settlement ledger fed from fills, corporate-action stop adjustment and alert in the OMS).
3. **Market rules / instrument master:** CME rule-pack test; list complete vs stubbed packs; #6/#22 preflight wiring (Task 4).
4. **Broker adapters:** CCXT withdrawals-disabled check; Zerodha Algo-ID field; weak contract history test; sandbox runs ⛔.
5. **Backtester:** point-in-time universe loader (#4).
6. **Live preflight and modes (Task 4 A):** missing.
7. **Learning loop (Task 4 C):** missing.
8. **AI layer:** done.
9. **Interfaces (Task 4 D):** missing.
10. **Compliance (Task 5 A):** missing.
11. **Licensing:** wiring into the runner.
12. **Packaging and docs (Task 5 C, D):** installer, updates, reports, docs site, soak, live validation, security review, release report.

## Phase log
* 2026-10-02 — Phase 0 complete (baseline above; no code changed except installing `bandit` and `vulture` as pinned dev tools).

* 2026-10-02 — **Phase 1 in progress (stopped at a safe point on the owner's request).**
  Done in Phase 1 so far (all with passing tests unless noted):
  - OMS: ADV-based slicing + slice cap (`bot/oms/manager.py::_slice_plan`, `OmsConfig.max_slices`); settlement ledger fed from fills and
    re-synced at reconciliation (`bot/oms/settlement.py`, bug #18); corporate actions rescale positions/stops (`bot/oms/corporate.py`, bug #20);
    `OrderManager(adv=, registry=, entry_gate=)` parameters; `is_leveraged` moved to `bot/risk/ledger.py` (engine behaviour unchanged).
  - OMS coverage raised: lines 88.9 % → **92.5 %** (branches 79 %) via `tests/oms/test_handle_and_recovery_paths.py`.
  - Market rules: `tests/test_rules.py::TestCME`. Rule-pack inventory: in/us complete; uk/eu/jp/hk/au/ca/sg/crypto/forex have sessions,
    settlement and (some) ticks but **no fee files except hk/uk** and no price-band/short-sale data (to list in HANDOFF).
  - Adapters: CCXT withdrawals check; contract history test strengthened (paper provider now has recorded bars).
  - Backtester: point-in-time universe (bug #4).
  - Task 4 A.2: Live Preflight module written.
  Last test runs: `tests/oms` 121 passed; `tests/backtest` 34 passed; `tests/contract` 214 passed / 62 skipped; `tests/test_rules.py -k TestCME` 4 passed.
  **Not yet re-run since these changes: the full suite.**

  **Where it stopped:** `tests/interfaces/test_preflight.py` — the "everything good" fixture fails on the disk check because this Mac
  really has only ~5 GB free, below the default 5 % rule (`check_disk_space(min_free_percent=5)`). The fixture must pass a percentage
  (add `min_free_percent` to `PreflightInputs`, default 5, and set 0 in the test) — the check itself is correct. Then run the file,
  fix any further failures, and fix the one lint finding (PLW0108 lambda at `tests/interfaces/test_preflight.py:74`).

  **Next, in order:** finish A.2 tests → Task 4 A.1 modes (switch needs flat/confirmed positions + 2FA; needs a TOTP helper) → A.3
  wizard → Task 4 C learning loop → Task 4 D dashboard/Telegram/CLI/hotkey → Task 5 A compliance (incl. Indian Algo-ID on every order)
  → licensing wiring → Task 5 C/D packaging, soak, live validation, security review → Phase 2 hunts → Phase 3 fixes (BUG-001 first) → Phase 4.

* 2026-10-02 (session 2) — **Task 4 finished** (A.1–A.3 modes/wizard/preflight, C learning loop, D dashboard/Telegram/CLI/hotkey/notifications) plus the runtime
  that ties it together (`bot/runtime`: composition root, supervisor, feeds, strategy runner, `bot run|setup|auth`). Real bugs the new tests found and
  fixed on the way: entries must be marketable limits (the runner now prices them), repricing counted the order being replaced as a duplicate, options for
  optional adapter parameters were ignored, the control socket accepted `args: []`, a deep data directory exceeded the Unix-socket path limit, redaction
  missed unregistered credentials, the dashboard's TLS key was briefly world-readable. Full non-slow suite after this: 1857+ passed.
  **Next:** Task 5 A compliance → licensing wiring check → Task 5 C packaging/docs/reports → Task 5 D soak, live validation, security review, bug matrix 30/30
  → Phase 2 hunts (17) → Phase 3 fixes → Phase 4 report.
