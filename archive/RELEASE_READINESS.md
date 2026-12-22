# Release readiness (after Task 7)

## Verdict

**Ready to start the seller's 14-day soak and the live validation on the seller's own account; not ready to sell until those two,
the broker sandbox checks and the legal review listed under "Blocked" have been done.** Everything that can be built and proven without
a real broker account, a lawyer or two weeks of hardware is built and tested; what remains needs something outside this repository.

## What was checked, on a clean checkout (`git clone` of the final commit)

| Check | Result |
|---|---|
| `ruff check .` | passed (0 findings) |
| `ruff format --check .` | passed (551 files) |
| `mypy` on `bot` (265 source files; strict on `bot/core`, `bot/risk`, `bot/oms`, `bot/markets`) | passed |
| Full test suite with branch coverage | **2,487 passed, 60 skipped** (live broker contract tests without credentials), no failures; 92 % line and branch coverage (27,970 statements). Run on commit `05f2cd5`; the commits after it change only the soak harness (`tools/soak.py`), its tests (`tests/test_soak.py`, 23 passing, re-run) and documents. |
| Property tests (hypothesis): risk sizing 100,000 examples (marked slow, but run by default), a further 20,000 at 20-digit precision, a stateful order-life model | passed, part of the suite (`tests/risk/test_sizing.py`, `tests/oms/test_properties.py`) |
| Adversarial, chaos and crash-recovery suites | passed, part of the suite (`tests/risk/test_adversarial.py`, `test_chaos.py`; `tests/oms/test_crash.py`, `test_crash_chaos.py`) |
| Contract suite (`tests/contract`) | the fake-transport adapter tests pass for every adapter; the live contract tests are skipped for adapters with no sandbox credentials in this environment (60 skips, each naming the missing variables) |
| `bandit -r bot` | 0 medium or high findings; 70 low (asserts used for type narrowing, seeded simulation RNG, three fail-safe `except: pass`, constant names that look like passwords), each triaged as a false positive |
| `pip-audit` on the locked, non-development set | clean except one advisory with no upgrade path (BUG-049), mitigated and listed explicitly |
| Copy check (no promised returns anywhere) | passed |
| No-float lint on money packages | passed |
| Secrets scan | 0 findings |
| 2-hour soak of the whole bot in real time (4 paper adapters, 23 injected connection drops) | **Soak 1: PASSED its own evaluation** (7,202 s, 1,428 samples): memory flat (+2.9 MB projected over the run, allowed 26 MB), 12 file handles, 2 threads and 24 tasks constant, 0 unprotected positions, longest unreconciled stretch 40 s against a 120 s grace, 0 position mismatches at the end, 0 crashes. **But it traded for only about 9 minutes (7 closed trades):** the consecutive-loss breaker, correctly, paused its only strategy after 4 straight losses and the rest of the run was idle (BUG-052, fixed). So soak 1 proves the feeds, reconciliation, watchdog and recovery from drops hold for two hours, not trading under load. **Soak 2 (the same run with the harness fixed): PASSED** (7,201 s, 1,428 samples): **137 closed trades**, up to 5 positions open at once, 23 injected connection drops survived; memory flat (+4.1 MB projected over the run, allowed 26 MB), 12 file handles, 2 threads and 24 tasks constant, 0 unprotected positions, longest unreconciled stretch 40 s against a 120 s grace, 0 position mismatches at the end, 0 crashes or restarts, database growth 4.6 KB per event. It ran in real time on one laptop against simulated brokers, so it says nothing about real brokers and does not replace the 14-day run |

## SPEC gap totals

209 requirement rows in `SPEC_GAPS.md`, every one checked against code and tests (the evidence cited in each row was also looked up mechanically):

| Status | Rows |
|---|---|
| ✅ done | 188 |
| ✅ code complete, one outside dependency still ⛔ (sandbox, account, server, lawyer, data) | 19 |
| ⛔ blocked, nothing buildable left (the two 14-day soak rows) | 2 |
| 🟡 partial or ❌ missing | 0 |

At the start of Task 7 the same table read 155 ✅, 10 ✅ with a live check, 36 🟡, 6 ❌ and 2 ⛔.

## Bugs, Tasks 6 and 7

| | Found | Fixed | Mitigated | Open | Won't fix |
|---|---|---|---|---|---|
| Task 6 | 33 (5 critical, 12 high, 13 medium, 3 low) | 33 | 0 | 0 | 0 |
| Task 7 | 19 (1 critical, 7 high, 7 medium, 4 low) | 18 | 1 (BUG-049, a dependency advisory) | 0 | 0 |
| **Total** | **52** (6 critical, 19 high, 20 medium, 7 low) | **51** | **1** | **0** | **0** |

Every critical and high bug has a regression test (`BUGS.md` names it).

**The one critical bug of Task 7 (BUG-051) was not new code.** The stop watchdog's heartbeat has a 10-second limit but was beaten only once per 45-second OMS cycle, so with default settings the Risk Engine saw "missing heartbeat" about three quarters of the time and rejected new entries *and exits* (a synthetic stop firing included; broker-side stops were unaffected). It was invisible because every test and the earlier soak ran with a 1-2 second cycle. It surfaced only when the Phase E soak, run in real time, placed no orders; a probe on the real clock reproduced it, and the same probe on the pre-Task-7 baseline showed it was already there. The fix is a dedicated watchdog loop that ticks every 2.5 seconds, verified on the real clock with a genuine 45-second cycle (160 seconds, no lapse). The soak harness itself had two defects of its own (BUG-050: virtual time could start outside the window the bot reads, which would also have made the seller's 14-day run deliver nothing; and an OMS cycle slower than production's), both fixed.
 The three high-severity bugs found in this task's own new
code (BUG-046, 047, 048) were all failures of the *safe-close* rule: an option spread being unwound by the order-system cycle while it
was being opened, a position that could not be closed when its instrument had left the daily files, and a margin close that could sell
one leg of a spread. They were found by reviewing each automatic closer against the new spread rule, not by a failing test, which is
why the fix for each started with a test that reproduced it.

## SPEC §18 acceptance criteria

| # | Criterion | Result | Evidence |
|---|---|---|---|
| 1 | Fresh install reaches a passing live preflight in under 20 minutes with the quick-start | ⛔ not measured | needs a timed trial by a person on a clean machine; the quick-starts, wizard and preflight are tested (`tests/interfaces/test_wizard.py`, `test_preflight.py`, `tests/test_docs.py`) |
| 2 | Every adapter passes the contract suite | ✅ offline / ⛔ live | all adapters pass their fake-transport suites; the live contract suite needs each broker's sandbox credentials (list under "Blocked") |
| 3 | Every row in §15 has a passing test | ✅ | `docs/bug-matrix.md`, guarded by `tests/test_bug_matrix.py` (30 rows, every named test exists) |
| 4 | Risk Engine adversarial and chaos suites: 100 % pass, fails closed | ✅ | `tests/risk/test_adversarial.py`, `tests/risk/test_chaos.py` |
| 5 | Computed risk never exceeds limits (property tests, 100k cases) | ✅ | `tests/risk/test_sizing.py` (`max_examples=100_000`) |
| 6 | Kill switch flattens across all adapters in under 5 s | ✅ | `tests/risk/test_killswitch.py::test_flatten_all_adapters_within_five_seconds`; `tests/oms/test_reconcile_killswitch_sessions.py` (elapsed < 5 s). Spread legs are flattened short first. |
| 7 | Crash at any point in the order lifecycle: restart recovers with zero duplicate orders and every open position protected | ✅ | `tests/oms/test_crash.py` (every persistence point, restart twice), `tests/oms/test_crash_chaos.py` (seeded random crashes), `tests/oms/test_spreads.py::test_an_interrupted_open_is_unwound_on_the_next_cycle` |
| 8 | Backtest vs paper for the same period within the documented tolerance | ✅ | `tests/backtest/test_paper_parity.py` |
| 9 | The learning loop and the AI cannot modify risk limits or ceilings | ✅ | `tests/risk/test_isolation.py`, `tests/ai/test_safety_and_injection.py` |
| 10 | Injection fixtures cause zero orders or configuration changes | ✅ | `tests/ai/test_safety_and_injection.py`, `tests/interfaces/test_telegram_notify.py`, `tests/webhooks/` |
| 11 | No secrets in logs or prompts (canary test) | ✅ | `tests/security/test_system_canary.py` (now also covers the backup passphrase) |
| 12 | 14-day soak: no memory growth trend, no unreconciled state | ⛔ | the harness and a 2-hour run are done (row above); the 14 days need the seller's hardware: `python tools/soak.py run --hours 336 --out soak-14d` |
| 13 | No outcome promises anywhere in the product's text | ✅ | `tools/copy_check.py`, `tests/test_copy_check.py` |

## Blocked (⛔): exactly what is needed

* **14-day soak** (§18.12, §17.14): a machine that stays on for two weeks, and the seller's own broker *paper* accounts if the run should use real adapters.
* **Live validation on the seller's own account** (§17.14): a funded account, small size, `tools/live_validation.py`.
* **Broker sandboxes / paper accounts** for the live contract suite and to verify drafts written from partly unreadable documentation: Fyers, Saxo, Schwab (UNVERIFIED lists in `docs/brokers/`), plus IBKR (`IBKR_PAPER_PORT`), OANDA, Tradier, Binance testnet and the rest named in the skipped tests.
* **TrueData** (G-17): its API documentation is not public; an account and the documentation are needed before it can be implemented. FMP's documentation could not be fetched (HTTP 403); its daily-history path is unverified and intraday is refused.
* **Option spreads, live check**: only Alpaca lists option contracts so far; real-time prices need Alpaca's `opra` feed (the free `indicative` feed is delayed and the Risk Engine's freshness check refuses delayed legs). A paper-account trial is needed before any live use.
* **PostgreSQL**: a server to run the migrations live (`tests/test_postgres_schema.py` checks the schema only), and `pg_dump` for backups (the built-in encrypted backup covers SQLite).
* **SMTP and SMS accounts** for live delivery; **the seller's offline signing key** for signed releases; **a lawyer** for the EULA, disclaimer and privacy notice; **India exchange empanelment** and registration (`SELLING_CHECKLIST.md`).
* **Real-data strategy reports and the transparency pack**: the reports are on synthetic data until the seller supplies a dated track record.

## Remaining risks, in plain language

1. **Nothing here has traded real money.** Every order path is proven against simulators and fake transports. The first live week should be at the smallest size, watched, with the kill switch tested the same day.
2. **Broker behaviour differs from the fakes.** The fakes encode what each broker's documentation says; the documents for three brokers could not be fully read. Expect small mapping fixes when the sandboxes are connected.
3. **Option spreads are the newest and least-proven part.** They are off by default, live only, Aggressive profile only, Alpaca only, and cannot be backtested. A spread is opened as two orders (long first), so there is always a short window with only the long leg held; that state is safe by design (a lone long option risks only its premium) but it is a real two-step process at a real broker. Try it on a paper account first.
4. **Data quality is outside our control.** Stale prices are refused (the freshness guard), and vendor timestamps are never replaced by our own, but a wrong price from a data vendor can still reach a decision.
5. **A dependency advisory remains** (multidict, BUG-049): not reachable by this product and mitigated, but it should be removed from the exceptions list when `ccxt` allows a newer multidict.
6. **The learning loop and the AI are advisory by construction**, but they are only as good as the history they see; their first weeks should be watched.
7. **Rule-pack numbers (fees, tick tables, limits) are dated.** They carry sources and `valid_until`; the bot warns when fee data or the event calendar is about to end (US fee data ends 2026-12-31; the bundled event calendar ends 2026-12-31).
8. **Breeze quote freshness.** Breeze quotes are polled every 10 seconds while the default freshness limit is 5 seconds, so entries on ICICI Breeze are refused as stale about half the time (fail-closed, never a wrong trade). Before using it, set `market_data.stale_quote_overrides` for XNSE/XBOM or lower `poll_seconds`, within the broker's rate limit (not verifiable without an account).
9. **Long-run timing is the least-tested dimension.** BUG-051 hid for the whole project because tests use fixed clocks and short cycles. The soak (2 hours here, 14 days for the seller) is the only check that exercises real cadences; treat a clean 14-day run as a release condition, not a formality.
10. **Disk and iCloud.** The development copy of this repository lives on a synced desktop; a full disk damaged its git database during Task 7 (repaired by a fresh clone). Keep production installs and the seller's repository outside synced folders.
