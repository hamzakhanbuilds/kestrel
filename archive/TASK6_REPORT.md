# Task 6 report

## In one sentence

The codebase is stable and complete against Tasks 1 to 5 as far as code and tests can show: every item is done, or blocked only on something outside the
repository (broker sandboxes, a Docker host, the seller's own accounts, keys and lawyer), and 33 defects found along the way, five of them
CRITICAL, are fixed with regression tests; it has never traded real money, and that is the first thing the seller has to change.

## Completion matrix (Tasks 1 to 5, `AUDIT.md`)

| | Rows | Done | Done, live check blocked | Blocked | Partial or missing |
|---|---|---|---|---|---|
| Task 1 Foundation | 28 | 26 | 1 | 1 | 0 |
| Task 2 Risk Engine | 14 | 14 | 0 | 0 | 0 |
| Task 3 OMS, adapters, backtester | 23 | 20 | 2 | 1 | 0 |
| Task 4 AI, learning, interfaces | 18 | 18 | 0 | 0 | 0 |
| Task 5 Compliance, packaging, hardening | 14 | 9 | 5 | 0 | 0 |
| **Total** | **97** | **87** | **8** | **2** | **0** |

At the start of Task 6, Task 4 and most of Task 5 did not exist (`AUDIT.md` baseline). "Done, live check blocked" means the code and its tests are
complete and only a check against the real service (or, for D.5, the seller's signing key) remains.

## Bugs (`BUGS.md`)

| Severity | Found | Fixed | Open | Won't fix |
|---|---|---|---|---|
| CRITICAL | 5 | 5 | 0 | 0 |
| HIGH | 12 | 12 | 0 | 0 |
| MEDIUM | 13 | 13 | 0 | 0 |
| LOW | 3 | 3 | 0 | 0 |
| **Total** | **33** | **33** | **0** | **0** |

Every CRITICAL and HIGH bug has a regression test; the five CRITICAL ones (BUG-001, 021, 022, 023, 031) have regression tests (the four order-system ones were run against the old code to prove they fail without the fix). The most important findings, by hunt:

* **Clean-checkout verification (Phase 4)**: the whole data-layer package `bot/data/` had never been committed (`.gitignore` had an unanchored `data/` rule): a fresh clone could not import the bot (BUG-031).
* **Crash/restart chaos (hunt 8)**: three CRITICAL defects in how stops and targets are kept sized to a position: fragments of a target's fill re-armed
  new targets on a stale position and drove the book *short* (BUG-021); a crash while closing a position left a live stop and target against a position
  that no longer existed (BUG-022); a crash after a stop was replaced left two live stops (BUG-023).
* **Fail-closed audit (hunt 4)**: an unexpected exception from an adapter left an order stuck (BUG-001) and could abort a kill-switch freeze
  (BUG-017); the same pattern in `reconnect` (BUG-030). Every adapter call now turns "unexpected" into "maybe sent: ask the broker".
* **Canary secrets (hunt 14)**: the redacting, rotating logger had never been switched on in the running bot (BUG-026); alerts and Telegram
  messages were not scrubbed where they leave (BUG-025, 027).
* **Backtest versus paper (hunt 12)**: every trade the OMS recorded carried its exit price as its entry price, and no trade had an expected price
  (BUG-016), which broke the tax-lot export, the learning analytics and slippage measurement.
* **Install path end to end**: a customer could not obtain the machine fingerprint a license is bound to, and the Docker file mount of the host's
  identity does not work on macOS or Windows (BUG-028).

## The 17 hunts

| # | Hunt | What was done | Result |
|---|---|---|---|
| 1 | Bug-class sweep | `tests/test_bug_matrix.py` (all 30 rows done, every named test exists); weak rows closed with real tests | rows 6, 7, 13, 22, 25, 26, 27 completed; BUG-015 (the band clamp had no caller) |
| 2 | Core-rules sweep | `tests/test_core_rules.py` (LIVE default, no naive clock reads, no wall clock in risk/oms/learning/compliance) plus the audits below | BUG-026 |
| 3 | Order-path trace | `tests/test_order_path.py`: only `bot/oms` references an adapter's order methods; `place_order` has one caller, behind a verified approval | no violation |
| 4 | Fail-closed audit | every swallowing `except`, `.get` default and `or` fallback in `bot/risk` and `bot/oms` read and judged; the kill-switch state loader hardened | BUG-001, 017, 029, 030 |
| 5 | Money-math audit | every `float(` and `round(` outside the lint-banned packages | BUG-018 |
| 6 | Time audit | every naive or local clock read and every `astimezone` on a broker value; `tests/test_core_rules.py` guards it | BUG-019 |
| 7 | Concurrency audit | tasks, locks, threads and the whole suite with unawaited-coroutine and unhandled-thread warnings as errors | BUG-020, 024 (and the re-entrancy inside BUG-021) |
| 8 | Crash/restart chaos | `tests/oms/test_crash_chaos.py`: 150 seeds, random crashes at the seven persistence points, fragmented fills, stop and target hits, broker cancels, outages, passive entries, the kill switch, the periodic cycle | BUG-021, 022, 023 |
| 9 | Property-based fuzzing | sizing 100,000 examples (existing); new: a stateful order-state-machine test, position arithmetic that must balance to the last decimal, fee monotonicity (`tests/oms/test_properties.py`) | no defect; one test-side assumption corrected (the average price is a quotient) |
| 10 | Market-rule edge cases | freeze-quantity slicing, circuits and bands, MIS square-off, expiry, T+1, half-days, short-sale restriction, 24/7 venues reviewed against existing tests | BUG-015 |
| 11 | Adapter conformance | contract suite against every adapter's fake (all pass); sandbox providers skipped for want of credentials; mapping checks done in Phase 1 against documentation read on 2026-10-01 and 2026-10-02; not repeated against live documentation in this task | BUG-018, 019 (⛔ sandboxes) |
| 12 | Backtest integrity | leaky-strategy and survivorship tests (existing); new backtest-versus-paper parity test and `docs/backtest-vs-paper.md` | BUG-016 |
| 13 | AI and injection | the injection fixtures, malformed JSON, budget and canary tests all pass; the AI/learning isolation scan passes | no defect |
| 14 | Security | `tools/security_check.py`, whole-bot canary test, dashboard on a real HTTPS server, permissions, webhooks | BUG-025, 026, 027 |
| 15 | Static analysis | `ruff`, `mypy --strict` (core, risk, OMS, markets), bandit, `pip-audit`, vulture (see below) | two annotated false positives; no defect |
| 16 | Resource soak | 2-hour accelerated soak of the whole bot: **PASSED** (7,203 s, 1,428 samples, 120 closed trades, up to 5 positions open at once, 23 injected connection drops; memory flat at 115 to 185 MB with a projected growth of 0.5 MB over the run, file handles 12, threads 2 and tasks 20 constant, 0 unprotected positions, 0 crashes, 0 restarts, longest unreconciled stretch 30 s against a 75 s grace, 0 book mismatches at the end). It ran on an accelerated paper clock on a laptop, so it says nothing about real brokers and does not replace the 14-day run | (the harness bring-up found BUG-014) |
| 17 | Copy check | `tools/copy_check.py` over code, docs and templates; `tests/test_docs.py` | two wordings changed earlier; clean |

## Bug-matrix status (SPEC §15, `docs/bug-matrix.md`): 30 of 30 done

1 floats · 2 duplicate orders · 3 look-ahead · 4 survivorship · 5 time zones · 6 lot/tick/expiry revisions · 7 price bands · 8 freeze quantity · 9 partial fills ·
10 orphan orders · 11 lost synthetic stops · 12 stale data · 13 rate limits · 14 reconnect storms · 15 session expiry · 16 IBKR restart and pacing · 17 MIS square-off ·
18 unsettled funds · 19 currency mix-ups · 20 corporate actions · 21 expiry-day surprises · 22 holidays · 23 negative/zero prices · 24 races between strategies ·
25 clock drift · 26 long-run leaks · 27 log and database growth · 28 paper/live leakage · 29 AI hallucinations · 30 prompt injection: each has prevention code
and a named passing test. Two rest partly on the seller: row 13 (several brokers' limits are UNVERIFIED until live) and row 26 (the full 14-day run).

## Tests, coverage and static analysis

* **Tests**: 2300+ passed and 62 skipped (provider cases that need sandbox credentials) in the non-slow suite (about 2.7 minutes on a local disk); the one
  slow test (100,000 sizing examples plus the high-precision run) passes separately. The suite also passes with `RuntimeWarning` and unraisable-exception
  warnings turned into errors. No test was skipped, weakened, deleted or marked expected-to-fail to get a pass. Existing tests changed only where the code under test legitimately changed: the layering table gained three entries (`compliance` may import `strategies` for the strategy documents; `runtime` may import the top-level `telemetry` and `updates` modules), and the authenticator tests now patch the secret store the code actually uses (BUG-013); one regression test written earlier in this task (for BUG-001) was reworked after BUG-030 changed the path an unexpected adapter exception takes: it still asserts that nothing is sent blind and that the order ends closed.
* **Coverage** (lines and branches together): overall **92 %** (target 80 %); `bot/risk` **98 %** (target 95 %); `bot/oms` **91 %** (target 90 %).
  Lowest files that matter: `bot/runtime/app.py` 68 % (the report, learning and telemetry loops are exercised by the soak, not unit tests),
  `bot/runtime/setup.py` 81 %, `bot/licensing/machine.py` (now every platform branch is tested).
* **Static analysis**: `ruff` clean; `mypy --strict` on core, risk, OMS and markets clean (and `mypy bot`, 252 files); the float ban clean;
  `bandit -ll` clean (51 `assert` findings are all `is not None` type narrowing, each in code that already fails closed; two `urlopen`/`yaml` findings are
  annotated false positives; the lows are jitter randomness and a fixed-argument subprocess for the machine id); `pip-audit` of the locked non-development set: no
  known vulnerabilities; `vulture`: five findings, all protocol parameters or the adapter template; `tools/copy_check.py`: clean.
* **Chaos, adversarial and property suites**: pass (150 chaos seeds; Risk Engine adversarial, chaos and edge-path suites; stateful and arithmetic properties).

## Blocked (⛔) and what unblocks each

Listed in full in `HANDOFF.md` ("Blocked") and `RELEASE_REPORT.md`. In short: sandbox credentials for the contract suite and a real kill-switch timing;
a Docker host on each platform for the image build and a timed fresh install; the seller's own funded accounts for the minimum-size live validation;
14 days of hardware for the soak; a PostgreSQL server; SMTP and SMS accounts; the seller's offline key for signing and tagging; a lawyer; a GitHub repository
for CI.

## Remaining risks, in plain language

1. **No real money has moved through any broker adapter.** They agree with simulations of the documented APIs; real brokers will differ in small ways
   (fragmented fills, edit rules, error codes). The live validation is the only cure and it must be done per broker.
2. **The protection logic is the most delicate code in the product.** It was repaired three times by chaos testing; it is now exercised by 150 seeds, but
   a real broker's cancel-and-replace race is not the paper broker's. Watch the first live days by hand.
3. **Some broker adapters rest on partly unreadable documentation** (Fyers, Schwab, Saxo; parts of cTrader, MT5, Breeze, Kotak, Angel One).
   Each quick-start says how well that adapter has been verified.
4. **Indian regulation moves.** The compliance defaults follow the framework as read on 2026-10-02; the seller must confirm the current circulars.
5. **The Docker image has not been built.** The files are tested for their hardening rules, but their first real build and run is open.
6. **Backtests overstate entries slightly** (a gap can put the stop outside five ATRs at the real entry price); say so in any published result.
7. **Rule packs for UK, EU, JP, HK, AU, CA, SG, China, crypto and forex are partial** (no price-band or short-sale data); they are for paper and for markets where those rules
   do not bind until their data is reviewed.
