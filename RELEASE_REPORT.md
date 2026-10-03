# Release report: version 1.0.0rc1 (release candidate)

**Verdict: release candidate, not a release.** Every acceptance criterion that code and tests can establish passes. Six things only the
seller can do are still open (listed at the end), and until they are done this stays a candidate. No `v1.0.0` tag exists and no release
artifact was signed: signing needs the seller's private key, which never enters this repository.

Prepared during Task 6. Test counts are from the local run described in `TASK6_REPORT.md`; every name below can be run with `pytest <name>`.

## Acceptance criteria

| # | Criterion | Result | Evidence |
|---|---|---|---|
| 1 | Fresh install to a passing live pre-flight in under 20 minutes with the quick-start | **Not measured** (⛔ seller) | The path is built and tested piecewise: `deploy/install.sh` / `install.ps1` (`tests/test_packaging.py`), the wizard (`tests/interfaces/test_wizard.py::test_live_dry_run_walks_the_whole_path_and_saves_nothing_final`), `bot setup` (`tests/runtime/test_cli_entrypoints.py`), the pre-flight (17 failing-check cases in `tests/interfaces/test_preflight.py`), a quick-start for every adapter (`tests/test_docs.py`). Nothing here could run Docker or a real broker, so the 20 minutes have to be timed on a clean machine. |
| 2 | Every adapter passes the contract suite | **Pass against the simulations; real sandboxes not run** (⛔) | `tests/contract/` (every adapter's stateful fake): all pass; 62 provider cases skip because they need sandbox or paper credentials (Alpaca, IBKR, OANDA, Tradier, Binance testnet). Fyers, Schwab and Saxo were written from partly unreadable documentation (their `docs/brokers/*.md` list what is UNVERIFIED). |
| 3 | Every row in the bug matrix has a passing test | **Pass** | `docs/bug-matrix.md` (30 of 30 `done`); `tests/test_bug_matrix.py` fails if a row is not done or names a test that does not exist; the named tests are in the full suite. |
| 4 | Risk Engine adversarial and chaos suites 100 % pass; fails closed | **Pass** | `tests/risk/test_adversarial.py`, `test_chaos.py`, `test_edge_paths.py`; a crash inside any check is a rejection (`test_chaos.py`). |
| 5 | Computed risk never exceeds limits (property tests, 100k cases) | **Pass** | `tests/risk/test_sizing.py::test_property_*` (100,000 examples and a 20,000-example high-precision run, `derandomize=True`); `tests/risk/test_exits.py` (an approved exit can never increase or reverse a position). |
| 6 | Kill switch flattens across all adapters in under 5 seconds | **Pass with simulated latency; real adapters not measured** (⛔) | `tests/risk/test_killswitch.py` (6 adapters × 3 positions, 0.3 s per call), `tests/oms/test_reconcile_killswitch_sessions.py::test_kill_switch_finishes_inside_five_seconds_across_six_adapters`; one broken cancel no longer stops the others (BUG-017, `::test_one_broken_cancel_never_stops_the_others_from_being_cancelled`). A real measurement needs sandbox accounts. |
| 7 | Crash at any point in the order lifecycle: zero duplicates, every position protected | **Pass** | `tests/oms/test_crash.py` (a crash at every persistence point, twice-restart idempotence), and `tests/oms/test_crash_chaos.py`: 150 seeds of random crashes, fragmented fills, stop and target hits, broker-side cancels, outages, the kill switch and the periodic cycle, with six invariants checked after every step. This chaos run found three CRITICAL defects (BUG-021, 022, 023), all fixed with deterministic regression tests that fail on the old code. |
| 8 | Backtest versus paper within the documented tolerance | **Pass** | `tests/backtest/test_paper_parity.py`; tolerances and the one systematic difference are in `docs/backtest-vs-paper.md`. It also found BUG-016 (every recorded trade carried the exit price as its entry price). |
| 9 | The learning loop and the AI cannot modify risk limits or ceilings | **Pass** | `tests/risk/test_isolation.py` (import scan and the runtime caller guard), `tests/learning/test_loop.py::test_the_loop_never_calls_approve_and_the_package_never_writes_limits_or_touches_keys`, `tests/ai/test_safety_and_injection.py::test_commands_have_no_way_to_change_limits_modes_or_keys`. |
| 10 | Injection fixtures cause zero orders or configuration changes | **Pass** | `tests/ai/test_safety_and_injection.py` (headlines, Telegram text, webhook payloads, lessons; an obedient model still produces a review, never an order). |
| 11 | No secrets in logs or prompts | **Pass** (after three fixes) | `tests/security/test_system_canary.py` runs the whole bot with canary secrets and searches logs, console, messages, prompts and every file on disk; it found BUG-025 (alerts), BUG-026 (logging was never configured at run time) and BUG-027 (Telegram text). Also `tests/test_config_secrets.py`, `tests/ai/test_safety_and_injection.py::test_a_canary_secret_never_reaches_the_model`, `tests/webhooks/test_tradingview.py::test_secrets_never_reach_the_logs`. |
| 12 | 14-day soak harness ready and a short soak passes | **Pass** (the 14-day run is the seller's) | `tools/soak.py`, `docs/soak.md`; `tests/test_soak.py` (statistics, verdict rules, and a short soak of the whole bot across four adapters with an injected connection drop). The 2-hour accelerated soak: **PASSED** (7,203 s, 1,428 samples, 120 closed trades, up to 5 positions open at once, 23 injected connection drops; memory flat at 115 to 185 MB with a projected growth of 0.5 MB over the run, file handles 12, threads 2 and tasks 20 constant, 0 unprotected positions, 0 crashes, 0 restarts, longest unreconciled stretch 30 s against a 75 s grace, 0 book mismatches at the end). It ran on an accelerated paper clock on a laptop, so it says nothing about real brokers and does not replace the 14-day run |
| 13 | Zero return guarantees in any text | **Pass** | `python tools/copy_check.py` (code, docs, UI strings, templates); `tests/test_copy_check.py`, `tests/test_docs.py::test_the_customer_documentation_passes_the_copy_check`. |

## Hardening results (Task 5 D.4)

| Check | Result |
|---|---|
| Secrets scan over code, tests, configuration and deployment files | clean (`tools/security_check.py secrets`; deliberate fake credentials carry a reviewed `secret-scan: allow` marker) |
| Dependency audit of the locked, non-development set | `pip-audit`: no known vulnerabilities (run through `tools/security_check.py dependencies`; re-run before shipping) |
| bandit at medium severity and above | clean after two verified false positives were annotated; the 51 `assert` findings are all `is not None` type narrowing in code that already fails closed |
| `ruff`, `mypy --strict` on core, risk, OMS and markets, the float ban | clean |
| Dashboard authentication, CSRF, headers, lock-out, sessions | `tests/interfaces/test_auth.py`, `test_dashboard.py`, and a real HTTPS server started by the running app (`tests/runtime/test_feeds_app.py::test_the_dashboard_really_serves_over_https_from_the_running_app`) |
| Webhook signature, replay, allow-lists | `tests/webhooks/test_tradingview.py` |
| Key, limits and secret file permissions | `tools/security_check.py permissions`; creation modes tested (`tests/runtime/test_stores.py`, `tests/security/test_security_check.py`) |

Full mapping: `docs/security-review.md`.

## What was found and fixed on the way

33 defects were found in Task 6: 5 CRITICAL, 12 HIGH, 13 MEDIUM, 3 LOW (`BUGS.md`). All are fixed with regression tests. The CRITICAL ones: an unexpected adapter exception left an order stuck (BUG-001); a protective target hit in
fragments drove the book short (BUG-021); protection survived a crash against a position that no longer existed (BUG-022); a crash
after a stop was replaced left two live stops (BUG-023); and the data-layer package had never been committed, so a fresh clone could not run (BUG-031, found by the clean-checkout verification).

## Remaining risks, in plain language

1. **Nothing has traded real money.** Every broker adapter was tested against a simulation of its documented API, not the live service.
   Several were written from partly unreadable documentation. The minimum-size live validation (`docs/live-validation.md`) is the
   only way to find out how each really behaves, and it must be done for every broker you sell support for.
2. **Brokers differ on partial fills and modifies.** The protection logic now sizes every protective order to the position as it is
   *now* and cancels duplicates and orphans, but it was exercised against the paper broker's idea of fragmented fills. A real
   broker's cancel/replace race may differ: watch the first live days by hand.
3. **Indian brokers daily-login and static IP rules change.** The compliance defaults follow the framework as read on 2026-10-02
   (`docs/india-compliance.md` lists the sources); confirm the current circulars with a lawyer before selling.
4. **The Docker image was not built here** (no Docker on the build machine). The Dockerfile, compose file and installers are tested for
   their hardening rules and syntax; the first real build and first-run on Linux, macOS and Windows is the seller's.
5. **Legal templates are templates.** `LICENSE`, `DISCLAIMER.md` and `PRIVACY.md` need a lawyer's review per country.
6. **Entries are slightly stricter live than in a backtest**: the real entry price can put a stop outside five ATRs when the market
   gaps. A backtest therefore overstates how often a strategy enters (`docs/backtest-vs-paper.md`).

## What the seller must do before selling

1. Run the **14-day soak** on release hardware: `docs/soak.md`.
2. Run the **minimum-size live validation** per broker, on your own account, and keep the reports: `docs/live-validation.md`.
3. **Build and sign the release** (`docker build`, then `python -m tools.seller.releasectl sign ...`), tag it, and rehearse an update and a rollback on a clean install: `docs/guides/updates.md`.
4. **Time a fresh install** with the quick-start on a clean machine for each platform you ship to (criterion 1).
5. Have a **lawyer review** the EULA, disclaimer, privacy notice and your marketing against `SELLING_CHECKLIST.md`.
6. Work through **`SELLING_CHECKLIST.md`** for every jurisdiction you sell in (India: empanelment, strategy registration and Algo-IDs, and whether Research Analyst registration applies to you).
