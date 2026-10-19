**Task 9 IN PROGRESS (multiple broker accounts). Brief: `tasks/TASK_9_MULTI_BROKER.md`; audit: `MULTI_AUDIT.md`; DECISIONS 105.** DONE: Phase 0 audit. Phase 2 first slice (committed a78b1a8): approval tokens are bound to `OrderRequest.account_id` (OMS `submit` refuses a different account, `oms.account_mismatch`; the engine's `account` check rejects exit/flatten requests for the wrong account); sizing, fat-finger % and exposure/correlation limits use the order's OWN account equity and positions, and with several accounts are checked again for the whole portfolio (message ends `[all accounts together]`); order-rate windows and the duplicate guard are per account (a basket's second leg is no longer a 'duplicate'). Tests: tests/risk/test_multi_account.py, tests/oms/test_core.py. NOT DONE (in order): per-account breakers + portfolio breaker, per-account ramp-up, per-broker rate counters, FX/stale-equity wording (already fail-closed), warnings (hedge, concentration); Phase 1 Account model/registry/migration/canonical instruments/license at connect time; Phase 3 baskets; Phase 4 kill switch levels; Phase 5 journal account_id/basket_id + India per-account; Phase 6 screens (use `#account-switcher-slot`); Phase 7 tests; Phase 8 MULTI_REPORT.md. tests/runtime/test_feeds_app.py needs port 8443 free (the demo uses it): stop the demo before running it.

**Task 8 COMPLETE (stopped after Phase 8). Read `UI_REPORT.md`.** Phase 7.1 languages: chrome wired (see UI_REPORT.md item 2); lessons/glossary/Connect/Standard/Pro still English; catalogues `msg-en/ar/hi.json` and `i18n.js` exist and sign-in, offline text, the Gate and the language picker use them; most other screens still hold English strings. Ar/hi are drafts (no `risk.*` keys by design). Nothing is pushed.

**Task 8 in progress (Premium UI, Easy Mode, the built-in guide).** Brief: `tasks/TASK_8_PREMIUM_UI_EASY_MODE.md`. DONE and committed: Phase 0 (`UI_AUDIT.md`), 1 (`DESIGN.md`, `tokens.css`, DECISIONS 101-104), 2 (`components.js/.css`, `/design`), 3 (shell, modes, preferences, `/api/overview`, kill switch everywhere), plus Phase 5.1 (`bot/interfaces/explain.py`, 135 tests) and 4.1/4.3 (Easy Home, Activity feed, `/api/activity`). ALSO DONE: Phase 7.2 accessibility (axe-core 4.x over every Easy screen, Standard, Pro, sign-in, gallery, kill sheet and Ask panel in light+dark at 390 and 1440: zero violations; needs ~/.cache/kestrel-axe/axe.min.js, tests skip without it; keyboard-only pass: every control reachable with a visible focus ring; chart summaries; state always a word); Phase 7.3 performance + 7.4 offline (gzip+ETag for static files only, lazy connect/gate/ask, sign-in picture lazy, top bar height reserved via a local signed-in hint, CLS 0.29 -> 0.033, cold 168 KB -> 27 KB; offline banner with last-good time and dimmed 'not live' numbers; budgets in tests/interfaces/test_ui_performance.py; numbers in UI_AUDIT.md §10); Phase 6 delight (gate.js: the Gate animates real risk decisions with WAAPI, static under reduced motion, announced politely; Mascot inline vector in components.js blinks/hops, hidden in CSS under reduced motion; the guide note on Home never shows over a warning and can be hidden in Home or Safety; moments.js celebrate() only for broker/check/lesson set-up steps, a test forbids any other caller; sounds off by default and only via moments.js); 4.1 Home 'Getting started' checklist (broker from status, check/profile/paper/lesson saved in prefs.setup); 4.4 Ask + 5.2/5.3 the guide (bot/interfaces/guide.py + static/ask.js: advice and commands refused in en/ar/hi before any AI call; glossary, FAQ and event templates answered with no AI; open questions and the recap go to the AI via new roles GUIDE (Haiku) and RECAP (Sonnet) and every reply is validated: numbers must come from the supplied facts, no advice/promise/link/claim of having acted, else the template is shown with a plain note; injection fenced with wrap_untrusted; Scrubber blocks secrets; arabic/hindi refusals are drafts marked needs native review; /api/guide/ask + /api/guide/status; the validator is a regex backstop, the real protection is that the guide has no capabilities); 4.2 Connect a broker (connect.py BrokerConnector: side-effect-free test + guarded save; /api/brokers/catalog|test|connect, /api/public-ip; brokers.json = editable copy for all 17 brokers; connect.js flow; secrets scrubbed from every message, 422 handler never echoes input, tested keys held server-side <=10 min, single use; connecting never changes the mode; web form needs a fresh 2FA code per test + confirm sheet); 4.6 Safety (safety.js: profile picker with on-your-account preview via /api/limits + 2FA, pause/resume, start-up check as a checklist via /api/preflight `checks`, settings; the notification toggles are REAL: Notifier.mute + PreferencesStore.is_muted, critical never muted); 4.5 Learn (10 lessons + 35-term glossary as data files in static/, learn.js with demos on the customer's own settings, /api/profiles, glossary-backed Term tooltips; tests/interfaces/test_learn.py). NOT DONE: [4.5 Learn done] (lessons.json + glossary.json + learn.js; lesson ids already referenced by explain.py: what-the-bot-does, risk-per-trade, stop-losses, position-size, drawdown, margin, paper-vs-live, risk-profiles, kill-switch, why-orders-get-rejected), Phases 6, 7, 8. Easy Learn and Safety screens are still placeholders. Tests: run from a clean cwd (a local config.yaml in ~/dev/work breaks two tests); browser tests need Chrome. Nothing is pushed to GitHub.

**Reserved for Task 9 — account switcher.** The top bar keeps an empty, clearly marked slot for an account switcher (owner's request, 2026-10-19): `<div id="account-switcher-slot" data-slot="account-switcher">` in the shell, with a comment `TASK 9: account switcher goes here`. No logic, no API and no state behind it in Task 8; Task 9 builds it. It must not be removed by Task 8 refactors.

**Task 7 complete. Read `RELEASE_READINESS.md` first (verdict, totals, what is blocked), then `SPEC_GAPS.md` (every SPEC requirement with its evidence and the Phase B log), `BUGS.md` (50 entries, BUG-034 to 050 are Task 7) and `DECISIONS.md` (decisions 91 and later).**

# HANDOFF (after Task 7: SPEC gap analysis, gaps closed, second bug hunt)

## Where things are
* All seven task briefs are in `tasks/` (start with `tasks/00_START_HERE.md`); `SPEC.md` stays in the root.
* The repository is `~/Desktop/trading-bot` (a fresh clone of `~/dev/work`, whose history starts at the baseline commit `4e50317`). The old folder was renamed `trading-bot.damaged-20261008` after iCloud eviction and a full disk corrupted its git database; keep the repository outside synced folders.

## What Task 7 added (by module)
* **Option spreads (G-03):** `bot/oms/spreads.py` (`SpreadManager`: legged open long first, short-first close, per-spread guard, restart repair, in-flight set), `bot/core/options.py` (chain model), `AlpacaAdapter.option_chain`, `bot/strategies/options_spreads.py` (`SpreadSignal`), runner `_refresh_chain` / `_handle_spread`, registry status `opt_in`. Off by default, live only, Aggressive profile, cannot be backtested.
* **Safety:** margin monitor (`bot/oms/margin.py`), outage monitor (`bot/runtime/outage.py`), exits pass an open circuit or an "unreachable" reconciliation flag, pre-send market-rule check that never blocks a reduce-only order (BUG-047), kill switch closes short option legs first.
* **Trade records:** full round-trip attribution (entry fees, entry order, MAE/MFE, partial exits, divisors); the consecutive-loss breaker is fed per round trip.
* **Market data and rules:** event calendar with validity and a customer layer, correlations and sectors, corporate-action runner, daily instrument-master reload, circuit locks visible to strategies, international rule packs (JP, HK, AU, CA, SG, EU, UK fees), Tradovate/Breeze/Alpaca data paths.
* **Learning and AI wired into the running bot:** shadow runner, evaluators, distiller, lessons on disk, reviewer per opted-in strategy.
* **Interfaces and packaging:** fill notifications, request rate limits (dashboard and control socket), Prometheus `/metrics` (bearer token), encrypted backups (`bot backup create|list|verify|restore`, daily loop), tier and multi-account enforcement at LIVE start-up, white-label product name, external data sources (Polygon/Massive, Alpha Vantage, FMP daily).

## How to run and test
```
uv sync                                   # or use an existing venv
PYTHONPATH=. pytest -q                    # ~2,480 tests, ~10 minutes with coverage; 60 skip without broker credentials
ruff check . && ruff format --check . && mypy bot
python tools/copy_check.py && python tools/check_no_float.py
python tools/security_check.py all        # needs uv, pip-audit and bandit on PATH
python tools/soak.py run --hours 2 --sample-every 5 --chaos-every 300 --out soak-2h     # real time; 14 days: --hours 336
```
Before every commit run the guard tests too: `tests/test_architecture.py tests/test_no_float_lint.py tests/security tests/test_docs.py tests/test_bug_matrix.py`; each of them caught Task 7 code at least once. The project skill `close-gap` (`.claude/skills/close-gap/SKILL.md`) has the workflow.

## Things a future session should know
* A soak at one real minute per bar needs no lead; a faster one must keep its virtual history within the bot's 5-day poll window (the harness now refuses otherwise: BUG-050).
* `MULTIDICT_NO_EXTENSIONS=1` is set on import (BUG-049, an advisory with no upgrade path while `ccxt` pins multidict). Remove the exception in `tools/security_check.py` and the setting when a newer `ccxt` allows multidict 6.9.1 or later.
* Provider data keeps its own timestamps; exchange-local times are converted only in `bot/markets/localtime.py`.
* Registry status `opt_in` means executable but never offered by the wizard; enabling is a deliberate edit of the configuration.
* Tests that asserted old limitations (options spreads "cannot be enabled", the wizard's "planned" wording) were replaced by equivalent tests of the new gate; none were deleted or skipped.

## Soak
Two 2-hour real-time soaks passed (7,201 s each, 23 injected connection drops, 0 crashes, flat memory and handles). The second traded throughout (137 closed trades); the first went idle after 9 minutes because the consecutive-loss breaker paused the synthetic strategy (BUG-052, harness fixed). The seller's 14-day run: `python tools/soak.py run --hours 336 --out soak-14d`.

## Blocked (⛔)
See `RELEASE_READINESS.md`: the 14-day soak, the live validation on the seller's account, broker sandboxes, TrueData documentation, a PostgreSQL server, SMTP/SMS accounts, the offline signing key, a lawyer, India empanelment.

_Task 6 complete (summary below)._

# HANDOFF (after Task 6: finish everything from Tasks 1-5, find and fix every bug)

Read `TASK6_REPORT.md` first (what was verified, bug totals, what is blocked), then `RELEASE_REPORT.md` (the 13 acceptance criteria with evidence),
`AUDIT.md` (completion matrix), `BUGS.md` (33 defects, all fixed, each with its regression test) and `DECISIONS.md` (90 decisions). SPEC.md was
deliberately not read during Task 6: the next job is to compare the codebase with it.

## State in one paragraph

All five build tasks are implemented, tested and documented: foundation and market rules (Task 1), the Risk Engine (2), the OMS, 17 broker adapters,
the backtester and eight strategies (3), the AI layer, learning loop, dashboard, CLI, Telegram and kill switch (4), compliance, licensing, Docker
packaging, signed updates, reports, docs site, soak, live validation and security tooling (5). The product is version **1.0.0rc1**. It has never
traded real money: every broker adapter was tested against a simulation of its documented API. See "Blocked" below for exactly what is
needed to unblock each ⛔.

## How to run and test everything

The project lives under an iCloud-synced Desktop folder, which stalls file reads; run through a local mirror (the session used `~/dev/trading-bot-run`):

```bash
rsync -a --delete --exclude .venv --exclude .git --exclude '/data' --exclude .hypothesis --exclude .mypy_cache \
      --exclude __pycache__ --exclude docs/strategies/reports ~/Desktop/trading-bot/ ~/dev/trading-bot-run/
cd ~/dev/trading-bot-run
V=$HOME/.venvs/trading-bot/bin            # the virtual environment lives outside iCloud too (uv sync --frozen)
PYTHONPATH=. $V/pytest -q -m "not slow" -p no:cacheprovider                       # ~2.7 min, 2300+ tests
PYTHONPATH=. $V/pytest -q -m slow --no-cov -p no:cacheprovider                    # the 100,000-example sizing property test (~2 min)
PYTHONPATH=. $V/pytest -m "not slow" --cov=bot --cov-branch --cov-report=term     # coverage (see numbers below)
$V/ruff check bot tests tools && $V/ruff format --check bot tests tools
MYPY_CACHE_DIR=$HOME/.cache/mypy-trading-bot $V/mypy bot                            # strict on core, risk, oms, markets
$V/python tools/check_no_float.py && $V/python tools/copy_check.py
$V/python tools/security_check.py all --data-dir ./data                           # secrets, permissions, pip-audit, bandit
$V/python tools/soak.py run --seconds 120 --chaos-every 20 --out soak-short       # short soak (docs/soak.md for the 14-day run)
```

There is no `timeout` command on macOS; there is no Docker on this machine. Long runs are best started in the background with output to a file.

## Numbers at the end of Task 6

* Tests: 2300+ passed, 62 skipped (provider tests that need sandbox credentials), 1 slow test (100,000-example property test) passed separately.
* Coverage (lines and branches together): overall **92 %** (target 80), `bot/risk` **98 %** (target 95), `bot/oms` **91 %** (target 90).
* `ruff`, `mypy --strict` on the critical packages, float ban, copy check, bandit (medium and above), `pip-audit`: clean.
* Bugs: 33 found in Task 6, all fixed (5 CRITICAL, 12 HIGH, 13 MEDIUM, 3 LOW). Bug matrix: 30 of 30 `done`.
* 2-hour accelerated soak of the whole bot (4 paper adapters, chaos every 5 minutes): **PASSED** (7,203 s, 1,428 samples, 120 closed trades, up to 5 positions open at once, 23 injected connection drops; memory flat at 115 to 185 MB with a projected growth of 0.5 MB over the run, file handles 12, threads 2 and tasks 20 constant, 0 unprotected positions, 0 crashes, 0 restarts, longest unreconciled stretch 30 s against a 75 s grace, 0 book mismatches at the end). It ran on an accelerated paper clock on a laptop, so it says nothing about real brokers and does not replace the 14-day run

## Repository map

```
bot/core        domain models, money, config, secrets, logging, journal DB and migrations (0001-0004)
bot/markets     rule packs and data: india, us, uk, eu, jp, hk, au, ca, sg, china, crypto, forex (see "Rule-pack inventory")
bot/data        instrument master, calendars, FX, freshness, corporate actions, bar cache
bot/risk        Risk Engine: limits, ceilings, signing, tokens, breakers, kill switch, stops, reporting view
bot/oms         order management: write-ahead orders, protection (stops and targets), reconciliation, recovery, kill switch, sessions
bot/brokers     17 adapters + paper simulator + registry; wire.py (exact numbers), timeparse.py (zoned times), restbase.py
bot/backtest    engine, fills, walk-forward, Monte Carlo, sensitivity, reports
bot/strategies  eight strategies; bot/webhooks TradingView receiver
bot/ai          advisory AI layer;  bot/learning  proposals and demotion only
bot/interfaces  control plane, dashboard, CLI, Telegram, notifications, reports, PDF, hotkey, wizard, preflight, modes
bot/compliance  per-jurisdiction gate, audit/tax/strategy exports, retention, track record
bot/licensing   signed licenses; bot/updates.py signed releases; bot/telemetry.py opt-in reporter
bot/runtime     composition root (build_app), supervisor, feeds, runner, setup, update command, secret stores
deploy/         Dockerfile, compose file, installers;  tools/ seller and release tools;  docs/ customer site + developer references
tests/          mirrors bot/ plus security/, backtest parity, soak, docs, packaging
```

Commands: `bot setup | run | auth <user> | status | preflight | freeze | flatten | update ... | telemetry ... | fingerprint | version` and every control-plane
operation (`bot --help`). In Docker, commands that talk to the running bot go through `docker compose exec bot bot <command>`.

## Blocked (⛔): exactly what is needed

| Item | Needed to unblock |
|---|---|
| Contract suite against real sandboxes (Alpaca, IBKR, OANDA, Tradier, Binance testnet; Kite has none) | paper/sandbox credentials in the environment (`ALPACA_PAPER_KEY_ID` etc., listed by the skip reasons) and a running TWS/Gateway for IBKR |
| Kill switch < 5 s measured on real adapters | sandbox accounts for at least two brokers |
| Fresh install under 20 minutes; the Docker image build and first run | a clean Linux, macOS and Windows machine with Docker, and a broker account |
| 14-day soak | the seller runs `docs/soak.md` on release hardware (14 days) |
| Minimum-size live validation | the seller's own funded accounts, per broker: `docs/live-validation.md` |
| PostgreSQL migrations against a live server | a PostgreSQL server (the schema compiles for it in `tests/test_postgres_schema.py`) |
| Live e-mail/SMS delivery | an SMTP account and an SMS gateway |
| Signed release artifacts and the `v1.0.0` tag | the seller's offline signing key (`tools/seller/releasectl.py`) |
| Legal review, per-jurisdiction steps | a lawyer; `SELLING_CHECKLIST.md` |
| CI | the repository is not on GitHub: `.github/workflows/ci.yml` has never run (its local equivalents are all green) |

## Rule-pack inventory

India (NSE, BSE, MCX) and US (NYSE, Nasdaq, CME, CBOE) are complete. Task 7 (G-15) added, with sources in each file: Tokyo ticks, yen
daily limits, short-sale price restriction and hours (jpx.co.jp); the HKEX spread table after the 2025 and 2026 reductions; ASX, TSX
and SGX ticks; fee files for every equity pack. UK and EU tick sizes depend on each instrument's MiFID liquidity band and come from the
instrument master. Some session hours are still marked VERIFY in the files. **Data with an end date**: US fee rates end 31 Dec 2026
and the event calendar on the same day; both must be renewed by a release before then (the preflight fails and new orders stop
otherwise). Tokyo moves to liquidity-based ticks on 1 March 2027, and the US half-penny tick is deferred to November 2027.

## Things a future session should know

* **Before every release, verify from a clean checkout**: clone (or copy exactly `git ls-files`), `uv sync --frozen` into a new environment, then lint, types, tests and the security checks there. This is how the missing `bot/data/` package (BUG-031) was found; the working folder had hidden it.
* **Protection logic (`bot/oms/protection.py`) is delicate.** Every protective order is sized to the position *now*; `sync` is re-entrancy safe; a failed
  modify triggers a catch-up of fills before any replacement; at most one live stop and target per instrument; protection that outlives its position is
  cancelled at start-up and every cycle (DECISIONS 88). Change it only with `tests/oms/test_crash_chaos.py` (150 seeds) running.
* **Every adapter call goes through `AdapterHandle.call`**, which turns an unexpected exception into `AmbiguousError` (ask the broker; never guess).
* **Prices and quantities on the wire** go through `wire_number`; **broker times** through `utc_from`.
* **Logging is configured by `build_app`** (JSON, scrubbed, rotated, under `<data_dir>/logs`).
* `bot/runtime/app.py` is the least covered file (68 %): the report, learning and telemetry loops are exercised by the soak and short tests, not by unit tests.
* The paper simulator keeps a `calls` list for tests that grows without bound; the soak harness trims it so it cannot look like a leak.
* **Exits during outages (Task 7, DECISIONS 93):** a reduce-only exit passes the circuit breaker's cool-off and an "unreachable" reconciliation flag, and is not held
  by a silent market-data feed; it is still refused while the books really differ (a position mismatch) or the adapter is blocked for authentication.
* A backtest slightly overstates how often a strategy enters (the stop-distance rule at the real entry price): `docs/backtest-vs-paper.md`.
* Strategy reports in `docs/strategies/reports/` and the transparency pack use synthetic data only.

# Technical reference (still valid)

## OMS in one paragraph (details: `docs/oms.md`)

`OrderManager.submit(approved, adapter=...)` verifies the approval token and is the only way to an adapter; every send is
write-ahead; an ambiguous send is resolved by asking the broker; fills are idempotent and keep a native/synthetic stop
equal to the position; reconciliation halts an adapter on any mismatch; start-up recovery rebuilds everything before new
signals; `OmsKillSwitch` plugs into the Task 2 controller; `SessionWatcher` handles MIS, expiry, token expiry and broker
restarts. 82 tests in `tests/oms/` (a crash is injected at every persistence point; a 6-adapter kill switch is timed).
The strategy runner (`bot/runtime/runner.py`) supplies the `ExitGateway` and the `Repricer`, gives entries marketable limit prices (clamped to the exchange's
price band) and the feeds (`bot/runtime/feeds.py`) deliver `on_fill` / `on_quote` from the adapters' streams.


## What Task 3 added

| Area | Where | Notes |
|---|---|---|
| Adapter interface and error taxonomy | `bot/brokers/base.py` | `TransientError` (not sent) / `AmbiguousError` (maybe sent: query `order_status` first) / `OrderRejectedError` / `RateLimitError` / `AuthError` / `NotSupportedError` |
| Shared plumbing | `bot/brokers/{ratelimit,backoff,http,paper,registry}.py`, `_template/` | `PaperBroker` is the paper simulator (and Zerodha's PAPER mode); `default_registry().create_for_mode(name, mode, ...)` enforces mode safety |
| Adapters | `bot/brokers/{zerodha,alpaca,ibkr,oanda,ccxt}/` | docs in `docs/brokers/*.md`; **all tested only against fakes**; the real paper providers (Alpaca paper, IBKR paper, Binance testnet) run in the contract suite when credentials are present |
| Contract suite | `tests/contract/` | add a provider for each new adapter (`docs/adapter-sdk.md`) |
| TradingView receiver | `bot/webhooks/tradingview.py`, `docs/webhooks/tradingview.md` | signals only, HMAC or passphrase mode, replay protected |
| Backtester | `bot/backtest/` | `BacktestEngine`, `fills`, `portfolio`, `metrics`, `lookahead`, `walkforward`, `montecarlo`, `sensitivity`, `report` (HTML + PDF), `synthetic` |
| Strategies | `bot/strategies/`, `docs/strategies/` | 8 registered; `ready`: trend_following, mean_reversion, opening_range_breakout, cross_sectional_momentum, vol_targeted_core, pairs_stat_arb, ai_swing; `planned`: options_spreads (refuses to run enabled) |
| Reports | `docs/strategies/reports/` | walk-forward reports from **synthetic** data only, regenerate with `python tools/strategy_reports.py` |

### Adapter registry API

```python
from bot.brokers.registry import default_registry

reg = default_registry()  # all 17 adapters + paper: see `reg.names`
adapter = reg.create_for_mode(
    "alpaca", mode, key_id=..., secret=Secret(...)
)  # paper flag derived from mode
await adapter.connect()
await adapter.account_summary()
await adapter.place_order(req)
```

Every adapter: `client_ref(cid)`, `connect/disconnect/health`, `account_summary`, `positions`, `open_orders`,
`place_order` (returns `OrderAck`; **use the broker id in the ack**: Alpaca and CCXT replace/edit create a
new id), `modify_order`, `cancel_order`, `order_status(cid) -> BrokerOrder | None`, `stream_fills`,
`stream_quotes`, `history`, `instrument_master`. Extra: `executions_since(since)` (catch-up after a gap) on
Alpaca/CCXT/Kite.

**What the OMS must do with the taxonomy:** retry `TransientError` freely; on `AmbiguousError` call
`order_status` (by client id) *before* anything else and never resend until it answers; never retry an
`OrderRejectedError` unchanged; sleep `retry_after` on `RateLimitError`; block new orders and alert on
`AuthError`. `CcxtAdapter.order_status` raises `AmbiguousError` when it cannot know which market to search:
configure `symbols=[...]`. The adapter is the single owner of its connection but **the OMS owns reconnecting**
(streams raise `TransientError` when they drop; recover with `executions_since`).

### Backtest / strategy API

```python
from bot.backtest.engine import BacktestEngine, BacktestConfig
from bot.strategies.registry import factory

result = BacktestEngine.create(registry, specs, [factory("trend_following")], BacktestConfig()).run(
    {key: bars}
)
# walk-forward, Monte Carlo, sensitivity, look-ahead, report:
from bot.backtest.walkforward import walk_forward, WalkForwardConfig
from bot.backtest.lookahead import check_no_lookahead
from bot.backtest.report import ReportInput, write_html, write_pdf
```

The engine runs the real Risk Engine (`RiskSystem` + in-memory journal), verifies every approval token and
fills with a pessimistic bar model. Strategies receive a `StrategyContext` (completed bars only). The live
runner (Task 4/5) must provide the same context and call `Strategy.on_bar`, `update_stop`.


## Task 3 Part B: adapters (all done; see docs/brokers/)

Zerodha, Alpaca, IBKR, CCXT, OANDA, Tradier, Upstox, Angel One, Fyers, Dhan, ICICI Breeze, Kotak Neo, Tradovate, Saxo, Schwab,
cTrader, MetaTrader 5 (bridge; `tools/mt5_bridge.py` runs next to the Windows terminal). MT4 is not done (needs an MQL4 EA; ask the
owner). Every adapter has a stateful fake, tests, a contract-suite provider and a doc listing what is UNVERIFIED. Fyers, Saxo and
Schwab are drafts from unreadable docs; parts of cTrader/MT5/Breeze/Kotak/Angel One are from memory. Nothing was run against a live
broker. Kotak Neo and Schwab have no client order id: they use `bot/brokers/refstate.py` (write-ahead state file).


## Risk Engine public API (`bot/risk`)

Wire everything through **`bot.risk.system.RiskSystem`**:

```python
from bot.risk.system import RiskSystem
from bot.risk.keys import KeyringKeyProvider
from bot.risk.ceilings import SellerCeilings

system = RiskSystem.create(
    mode=config.mode, base_currency=config.base_currency,
    limits_path=Path("risk_limits.yaml"), ceilings=SellerCeilings.product_maximums(),   # Task 5: from the license
    limits_keys=KeyringKeyProvider("trading-bot-risk", "limits-hmac"),
    token_keys=KeyringKeyProvider("trading-bot-risk", "approval-hmac", create_if_missing=True),
    registry=rule_pack_registry, journal=journal,      # journal of the same mode
)
decision = system.engine.evaluate(signal, context)               # entries: all 14 checks (SPEC order)
decision = system.engine.evaluate_exit(request, context)         # reduce-only orders
decision = system.engine.evaluate_flatten(request, flatten_ctx)  # kill switch only
decision = system.engine.evaluate_spread(spread, long_ctx, short_ctx)   # option verticals
system.engine.record_trade_closed(strategy_id, pnl_base: Money, now, trading_day)   # consecutive-loss breaker
system.engine.marketable_limit(spec, market_state, side, quote) -> Decimal | None
```

`Decision` (`bot/risk/decision.py`): `approved`, `reason`, `rejected_by` (check name), `fault` (True =
something broken/missing, alert raised), `checks` (every check's `CheckResult`), `sizing`
(`SizingResult` with `breakdown`), `approved_orders: tuple[ApprovedOrder, ...]` (1, or 2 for spreads),
`approved_order` (first), `shadow_would_approve` (SHADOW mode: checks run, no order issued).

`RiskContext` (`bot/risk/context.py`) is built by the caller from cached state. **Task 3 must supply:**
`accounts` (reconciled `AccountSnapshot`s; snapshot age ≤ 120 s), `book` (`BookPosition` with spec, mark,
optional sector, strategy and stop), `pending` (working `PendingOrder`s), the instrument `spec`, the
`MarketState` (halt, circuit lock, dynamic band, SSR, best bid, prev close, broker), the latest `quote`
and `FreshnessGuard` verdict, the `FXService`, the `EventCalendar`, `product`, `atr`, `adv`,
`volatility_percentile`, `clock_check` + `clock_checked_at`, and optionally `correlations`,
`margin_estimator` (**required for margin products**), `cash_ledger`, `allocator_weight`, `kelly`,
`vol_target`, `brokerage_profile`, `options_opt_in`.

`ApprovedOrder` (`bot/risk/tokens.py`): `request` (the exact `OrderRequest` to send), `token`,
`decision_id`, `kind` (entry/exit/flatten/spread_leg), `issued_at`, `expires_at`, `stop_price`/`target_price`
(entries: **the OMS must place the protective stop**), `requires_slicing` + `freeze_quantity`,
`group_id` (spread legs), `risk_amount`.

## Approval-token verification (the OMS gate)

```python
approved = system.require_approval(approved_order, now)  # raises ApprovalError; consumes the nonce
# or, without raising:  system.verify_approval(approved_order, now) -> ApprovalVerification(ok, reason, decision_id)
```

Format: `v1.<base64url(JSON)>.<hex HMAC-SHA256>`. Bound fields: client order id, mode, instrument, side,
quantity, order type, limit/stop price, trail amount, TIF, product, reduce-only, strategy id + version,
parent id. It also carries the decision id, kind, group, key id, nonce, `iat`, `exp` (30 s). Nonces persist
in the journal's `approval_nonces` table, so a restart cannot replay a token. **Rules for Task 3:**
(1) call `require_approval` immediately before sending; (2) a sliced parent is verified once, then
children are derived from the verified request; (3) never construct an `ApprovedOrder` yourself;
(4) an `ApprovalError` is a rejection, not something to retry.

## Protective stops (`bot/risk/stops.py`)

```python
registry = ProtectiveStopRegistry(grace=timedelta(seconds=limits.stop_protection_grace_seconds))
registry.upsert(StopRecord(adapter, instrument_key, protects=Side.BUY, stop_price, quantity, StopKind.NATIVE|SYNTHETIC, order_id, updated_at))
registry.remove(adapter, instrument_key); registry.get(adapter, instrument_key)
registry.audit([(adapter, key, signed_qty), ...], now) -> list[StopAudit]   # action: OK | ALERT | FLATTEN | RESIZE
new_stop = trail_stop(SyntheticStop(...), price, StopPolicy(...), atr)       # never loosens
check_synthetic_stop(stop, price=..., now=..., policy=..., session_open_price=..., tick=...) -> ExitInstruction | None
```

The OMS must resize the stop on every fill (bug #9), run `audit` continuously, and flatten on
`StopAction.FLATTEN`. Exits it sends go through `evaluate_exit`.

## Breaker state API (`bot/risk/breakers.py`)

`system.breakers.observe_equity(equity_base, trading_day, now, limits)` is called by the engine on every
entry. The monitor loop can call it too. Also: `entry_block_reason(strategy, day)`, `state(day) -> BreakerState`,
`drawdown_halted`, `on_trade_closed(...)`, and `rearm_drawdown(user, code, authorizer, now, new_hwm)`, which
requires 2FA via `bot/risk/twofactor.TotpVerifier`. State persists in the journal (`kv_state`, key
`risk.breakers`). Margin: `bot/risk/margin.py` `margin_level(account, limits)` and
`reduce_actions(book, fx, base)` (largest risk first).

System guards: `system.heartbeats.register(name, max_silence=..., prolonged_after=..., auto_flatten=..., adapter=...)`
and `.beat(name, at)`. Every feed, adapter and the OMS must beat; a component that has never beaten blocks
orders. `system.reconciliation.flag(adapter, reason)` / `.clear(adapter)` blocks and unblocks an adapter
(persisted).

## Kill switch (`bot/risk/killswitch.py`)

```python
controller = system.kill_switch(oms, clock, budget=timedelta(seconds=5))
await controller.freeze(reason, source)    -> KillSwitchReport(state, cancelled, submitted, pending, errors, elapsed_ms)
await controller.flatten(reason, source)
controller.rearm(user, totp_code, authorizer) -> bool
controller.state / system.kill_holder.history
```

**OMS/adapter methods it expects** (`KillSwitchOMS` protocol, implemented by `bot/oms/killswitch.py`):

```python
def adapters(self) -> Sequence[str]
async def cancel_all_orders(self, adapter: str) -> int
async def flatten_targets(self, adapter: str) -> list[FlattenTarget]   # adapter, spec, signed qty, product, MarketState, quote
async def submit(self, approved: ApprovedOrder) -> None                  # must honour requires_slicing
```

State is persisted before side effects (`kv_state` key `risk.kill_switch`), triggering twice is safe, and adapters run concurrently. The < 5 s budget is
verified with simulated latency (6 adapters, `tests/oms/test_reconcile_killswitch_sessions.py`); a real measurement needs sandbox accounts. Entry points: dashboard,
CLI (`bot freeze`, `bot flatten`), Telegram (`/freeze`, `/kill`) and the local hotkey, all through `ControlPlane`.

## Read-only view (dashboard, AI, learning loop)

`system.read_only_view()` → `RiskReadOnlyView`: `limits()`, `breakers(day)`, `kill_switch()`,
`ramp_up(mode, strategy, version, day)`, `recent_decisions(n)`, `utilization(ctx)`, `strategy_risk(ctx)`.
`bot.ai` and `bot.learning` may import **only** `bot.risk.reporting`. An import-scan test and a runtime
stack guard enforce this.

## Journal changes

Migration **0002** adds `kv_state` (component state, every change also appended as a `STATE_CHANGE`
event) and `approval_nonces`. New event types: `BREAKER`, `STATE_CHANGE`, `ALERT`. Every risk decision is
a `RISK_DECISION` event with inputs, checks, sizing math, limits hash and outcome.


## Task 1 reference (still valid)

Core models `bot/core/*` (`Money`, `Instrument`/`InstrumentSpec`, `Signal`, `OrderRequest`, `Order`,
`Fill`, `Position`, `AccountSummary`, `Quote`, `Bar`, enums); config `load_config()` (live default,
per-mode DB, `BOT__` env); secrets `ChainSecrets`/`Secret`; journal `Journal`/`WriteAhead`
(`unresolved()` for crash recovery); market rules `build_registry()` → `RulePack.validate/normalize/
clamp_to_band/estimate_fees/session_state/settlement_date`; data layer `InstrumentMaster`,
`FreshnessGuard`, `FXService`, `CalendarService`, `BarCache`/`CachedHistory`, corporate actions, event
calendar. Details: `docs/architecture.md`.
