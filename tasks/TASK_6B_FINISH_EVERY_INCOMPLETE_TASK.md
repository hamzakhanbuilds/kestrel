# TASK 6 — Finish Every Incomplete Task (1–5), Then Find and Fix Every Bug

**Recommended model:** Claude Opus 5.5 for Phase 0 (audit), Phase 2 (bug hunt) and Phase 4 (verification). Sonnet 5.5 is fine for Phase 1 (finishing routine incomplete work) and for simple, well-described fixes in Phase 3.
**Run this in the existing project folder.** Do not start a new repo.
**This task is self-contained.** Everything you need is in this file and the `TASK_1` to `TASK_5` files. There is no master spec yet; one will be provided in a later task. Do not search for or ask for it.

---

## How to start this task in Claude Code
Paste this:

```
Read TASK_6_COMPLETE_AND_FIX_ALL.md and follow it exactly, phase by phase.
Keep AUDIT.md, BUGS.md and HANDOFF.md updated as you go so work survives /clear.
```

If the session runs out of room, run `/clear` and paste:
```
Continue TASK_6_COMPLETE_AND_FIX_ALL.md. Read HANDOFF.md, AUDIT.md and BUGS.md first and resume from the current phase.
```

---

## Your role
You are a principal engineer taking over a commercial trading system that customers will run with **real capital** (LIVE is the default mode; PAPER exists for testing). Earlier sessions worked through task files `TASK_1` to `TASK_5`, but parts of several tasks are incomplete and the codebase has not been audited for bugs.

Your job, in this order:
1. Find out exactly what is finished, partial, missing or broken.
2. Finish every incomplete part of Tasks 1–5.
3. Hunt for bugs systematically and log every one.
4. Fix every bug, with a test proving each fix.
5. Verify everything, report honestly, and stop.

**Honesty rules (non-negotiable):**
- Never mark something done without a passing test or a reproducible check that proves it.
- Never delete, skip, weaken or `xfail` a test to make it pass. If a test is wrong, explain why in `BUGS.md`, fix the test, and keep the original intent.
- Never stub a function with `pass`, `TODO`, `NotImplementedError` or fake return values and call it complete.
- If something can't be finished (for example, a broker adapter needing credentials you don't have), say so plainly in `HANDOFF.md` with exactly what's needed. Don't hide it.
- Safety over speed: when a fix touches the Risk Engine, OMS, order submission, stops or the kill switch, use the most conservative behavior (fail closed).

---

## Core rules the whole codebase must follow
Use these to judge what counts as a bug:
1. **LIVE is the shipped default mode**; PAPER is one setting or toggle away. LIVE and PAPER use separate databases, journals and order-ID namespaces.
2. **Every order passes the Risk Engine.** The OMS accepts only orders with a valid, unexpired, unused Risk Engine approval token. Nothing else may call an adapter's `place_order`, `modify_order` or `cancel_order`.
3. **Fail closed.** Any exception, missing or stale data, unknown state or broken config means reject and alert, never approve.
4. **`Decimal` for all money, prices and quantities.** No `float` in core, risk, OMS or market-rules code.
5. **UTC internally.** Convert to exchange-local time only in market rule packs.
6. **Quantity rounds down; risk never rounds up.** If sizing rounds to zero lots, reject.
7. **Every open position has a protective stop** covering its full filled quantity.
8. **Write-ahead.** Persist each state change before performing its side effect.
9. **The AI and the learning loop are advisory.** They can never change risk limits, read the signing key, or place orders.
10. **No promised returns, win rates, "guaranteed" or "risk-free" wording** anywhere in code, UI or docs.

---

## The 30 known bug classes
Every class needs code that prevents it and a test that proves it. Track status in `docs/bug-matrix.md`; create the file if it doesn't exist.

| # | Bug class | Required protection |
|---|---|---|
| 1 | Float rounding in prices/money | `Decimal` everywhere; tick rounding via rule pack; lint rule bans `float` in core packages |
| 2 | Duplicate orders after timeout/retry | Persisted client_order_id; query order status before any retry |
| 3 | Look-ahead bias in backtests | Next-bar execution; a deliberately leaky test strategy must be caught |
| 4 | Survivorship bias | Point-in-time universes where available; warning in reports when not |
| 5 | Timezone and DST errors | UTC internally; DST transition tests for US, EU, AU |
| 6 | Wrong lot/tick/expiry after exchange revisions | Daily instrument master refresh; no hardcoded values; startup check |
| 7 | Orders outside price bands / circuit limits | Rule-pack validation plus an OMS clamp |
| 8 | Freeze-quantity rejections | Auto-slicing with parent/child tracking |
| 9 | Partial fills leaving unprotected quantity | Stop quantity always tracks filled quantity |
| 10 | Orphan orders after crash | Startup reconciliation adopts or cancels them |
| 11 | Lost synthetic stops after restart | Stops rebuilt before new signals; watchdog |
| 12 | Trading on stale data | Freshness guard marks instruments untradeable |
| 13 | Rate-limit bans | Token bucket per adapter per endpoint |
| 14 | Reconnect storms | Backoff with jitter; one reconnect owner per adapter |
| 15 | Token/session expiry mid-day | Expiry tracking, early alert, block new orders, keep broker-native stops |
| 16 | IBKR daily restart / pacing violations | Scheduled reconnect; historical-data pacing queue |
| 17 | India MIS auto square-off penalties | Configurable early exit before the broker cutoff |
| 18 | Trading on unsettled funds | Settlement-aware cash ledger (T+1) |
| 19 | Currency mix-ups | Money type carries currency; FX only via the FX service |
| 20 | Corporate actions breaking positions/stops | Detect splits and bonuses; adjust stops and history; alert |
| 21 | Expiry-day surprises | Close or roll N days before expiry; India stock F&O physical settlement handled |
| 22 | Holiday/half-day errors | Calendar plus rule pack; startup check of today's session |
| 23 | Negative or zero prices | Negatives allowed only where the instrument supports them; zero rejected |
| 24 | Race conditions on one instrument | Per-instrument lock in the OMS |
| 25 | Clock drift | NTP check at startup and hourly |
| 26 | Memory/CPU leaks in long runs | Soak test with resource monitoring |
| 27 | Logs/DB filling the disk | Rotation, retention, disk-space check |
| 28 | Paper/live state leakage | Separate DBs and ID namespaces; test |
| 29 | AI hallucinated tickers/quantities | AI output validated against the instrument master and the Risk Engine |
| 30 | Prompt injection via external text | Injection guard plus test fixtures |

---

## Phase 0 — Inventory and baseline (do not change code yet)
1. Read `HANDOFF.md`, `DECISIONS.md`, `docs/bug-matrix.md` (if present), and `TASK_1` to `TASK_5`.
2. Map the repo: list every package and module, and what each one actually contains.
3. Run the full baseline and record the raw results in `AUDIT.md`:
   - `ruff check .`
   - `mypy` on the strict packages (`bot/core`, `bot/risk`, `bot/oms`, `bot/markets`)
   - `pytest -q` with coverage (`--cov=bot --cov-branch`)
   - `pip-audit`
   - the float-ban lint check
   - a scan for unfinished code: `grep -rnE "TODO|FIXME|XXX|HACK|NotImplementedError|^\s*pass\s*$|\.\.\.\s*$" bot/`
   - a scan for skipped/xfailed tests: `grep -rnE "skip|xfail" tests/`
4. Build a **completion matrix** in `AUDIT.md`: for each task file (1–5), go through every bullet in its *Scope*, *Tests required* and *Done when* sections and mark it:
   - ✅ **Done**: implemented and covered by a passing test (name the test)
   - 🟡 **Partial**: exists but incomplete, untested or failing (say what's missing)
   - ❌ **Missing**: not implemented
   - ⛔ **Blocked**: needs something outside the repo (credentials, paid data, broker account), and say what
5. Order the remaining work by safety impact: Risk Engine → OMS / order submission / stops / kill switch / reconciliation → market rules and instrument master → broker adapters → backtester → live preflight and modes → learning loop → AI layer → interfaces → compliance → licensing → packaging and docs.

Commit: `chore: task 6 baseline audit`.

---

## Phase 1 — Finish every incomplete task item
Work through the completion matrix in the priority order from Phase 0. For each 🟡 or ❌ item:
1. Re-read the relevant section of its task file.
2. Implement it fully, following the core rules above and the conventions already in the codebase.
3. Write tests that prove it, including failure paths.
4. Run the affected test suite plus the whole suite (to catch regressions).
5. Update the completion matrix in `AUDIT.md` to ✅ with the test name.
6. Commit with a clear message, e.g., `feat(oms): crash recovery rebuilds synthetic stops before accepting signals`.

Rules for this phase:
- Finish the safety-critical items (Risk Engine, OMS, stops, kill switch, reconciliation, preflight) before anything cosmetic.
- When a task file is ambiguous, choose the safer option and record it in `DECISIONS.md`.
- Only build what the task files ask for. Don't add new features.
- For broker adapters you can't test without credentials: implement against the broker's current official docs, write contract tests that skip cleanly without credentials, mark them ⛔ with what's needed to run them, and continue.

**Phase 1 exit gate:** every item in the completion matrix is ✅ or ⛔ (with a reason). The full test suite passes. No new `TODO` or `NotImplementedError` in `bot/`. Update `HANDOFF.md` and commit `chore: tasks 1-5 complete`.

---

## Phase 2 — Systematic bug hunt (find everything before fixing)
Create `BUGS.md`. Every bug gets an entry:

```
### BUG-### — short title
- Severity: CRITICAL / HIGH / MEDIUM / LOW
- Area: risk / oms / brokers / markets / data / backtest / learning / ai / interfaces / compliance / licensing / packaging
- Found by: (hunt number below)
- Reproduction: exact steps or a failing test
- Expected vs actual:
- Root cause:
- Fix: (filled in Phase 3)
- Regression test: (name)
- Status: open / fixed / wontfix (with reason)
```

**Severity guide:**
- **CRITICAL:** could lose customer money or bypass risk. Examples: an order skips the Risk Engine, a duplicate order, an unprotected position, a breaker failing to trip, the kill switch failing, LIVE/PAPER leakage, a risk limit being exceeded, secrets leaking.
- **HIGH:** wrong P&L, sizing, fees or exposure; a crash in a live path; reconciliation missing a mismatch; wrong session or holiday handling.
- **MEDIUM:** incorrect behavior in non-trading paths (reports, UI, backtest accuracy).
- **LOW:** cosmetic issues, docs, minor UX.

**Run every one of these hunts and log what each finds:**

1. **Bug-class sweep:** for each of the 30 bug classes above, find the code that prevents it and the test that proves it. Write a *new adversarial test* for any class that lacks one. A missing or weak test counts as a bug.
2. **Core-rules sweep:** check the codebase against each of the 10 core rules above. Every violation is a bug.
3. **Order-path trace:** trace every code path that can lead to `place_order`, `modify_order` or `cancel_order` on any adapter. Any path that doesn't go through Risk Engine approval and the OMS is CRITICAL.
4. **Fail-closed audit:** in `bot/risk` and `bot/oms`, find every `try/except`, default value, `or` fallback, `.get(..., default)` and early return. Any one that could result in *approving* or *sending* an order when something is missing or broken is CRITICAL.
5. **Money math audit:** search for `float(`, `round(`, `/` and `*` on prices, quantities and money. Check rounding direction, currency handling and FX conversion.
6. **Time audit:** naive datetimes, `datetime.now()` without a timezone, local-time assumptions, DST edges, session boundaries, holiday handling, expiry dates.
7. **Concurrency audit:** shared mutable state across asyncio tasks, missing locks around per-instrument state, unawaited coroutines, tasks created without error handling, blocking calls inside the event loop.
8. **Crash/restart chaos run:** inject a crash at every OMS state transition and at random points during fills; restart; verify zero duplicates, every position protected, and breakers and kill-switch state preserved.
9. **Property-based fuzzing:** `hypothesis` on sizing, tick and lot rounding, fee models, exposure calculations and the order state machine (stateful testing). Target 100k+ examples for the risk sizing properties.
10. **Market-rule edge cases:** India freeze-quantity slicing, circuit-locked stocks, F&O price bands, MIS square-off timing, expiry-day handling, T+1 settlement; US half-days and short-sale restriction; 24/7 crypto rollovers.
11. **Adapter conformance:** run the contract suite on every adapter that has sandbox credentials. For the rest, check request and response mapping against the broker's current official docs, especially error codes, rate limits, partial fills and order-status lookups.
12. **Backtest integrity:** run the leaky-strategy test, check survivorship warnings, and compare backtest vs paper on the same data within the documented tolerance.
13. **AI and injection:** run the injection fixtures through news, Telegram and webhooks; malformed JSON; timeouts; hallucinated tickers and quantities; token-budget exhaustion. Nothing may cause an order or a config change.
14. **Security:** secrets in logs, prompts, the DB or error messages (canary test); dashboard auth and 2FA; webhook HMAC and replay protection; file permissions on the keys and the limits signature.
15. **Static analysis:** `ruff` (all rules the project enables), `mypy --strict` on the critical packages, `bandit -r bot`, `pip-audit`, `vulture` for dead code. Triage every finding: either log it as a bug or note why it's a false positive.
16. **Resource/soak smoke:** run the system in PAPER for at least 2 hours with the simulator at an accelerated clock; watch memory, file handles, DB growth and the task count. Any upward trend is a bug.
17. **Copy check:** scan code, UI strings and docs for promised returns, win rates, "guaranteed", "risk-free" and similar. Any hit is a bug.

Don't fix anything in this phase except trivial typos. Find first, so you can see the full picture and the patterns. Commit `docs: task 6 bug inventory` with `BUGS.md` complete.

---

## Phase 3 — Fix every bug, in severity order
Fix **all** CRITICAL bugs, then HIGH, then MEDIUM, then LOW. For each bug:
1. Write a failing regression test that reproduces it.
2. Fix the root cause, not the symptom.
3. Run the regression test, then the full suite.
4. Look for the same bug pattern elsewhere in the codebase (fix every instance, log each as a linked bug).
5. Update the `BUGS.md` entry: fix, test name, status `fixed`.
6. Update the matching row in `docs/bug-matrix.md`.
7. Commit: `fix(area): BUG-### short description`.

Rules:
- A bug may only be `wontfix` if it's LOW severity and has a written reason. CRITICAL and HIGH bugs can never be `wontfix`.
- If a fix changes behavior a customer would notice, note it in `CHANGELOG.md`.
- If fixing one bug reveals others, add them to `BUGS.md` and keep going.
- Re-run hunts 3, 4 and 8 (order-path trace, fail-closed audit, chaos run) after all CRITICAL fixes, because fixes often introduce new paths.

---

## Phase 4 — Final verification, report and stop
1. Run everything from scratch on a clean checkout: lint, types, full tests with coverage, property tests (100k), adversarial and chaos suites, contract suite (where credentials exist), bandit, pip-audit, copy check, the 2-hour accelerated soak.
2. Coverage targets: `bot/risk` ≥ 95% lines and branches, `bot/oms` ≥ 90%, overall ≥ 80%. Raise coverage where it's below the targets, testing real behavior and not padding.
3. Write `TASK6_REPORT.md`:
   - Summary in one sentence: is the codebase stable and complete against Tasks 1–5?
   - Completion matrix totals (Tasks 1–5): done / blocked
   - Bug totals by severity: found / fixed / open / wontfix
   - Bug-matrix status for all 30 classes
   - Test, coverage and static-analysis results
   - Everything ⛔ blocked and exactly what's needed to unblock it
   - Remaining risks, in plain language
4. Update `HANDOFF.md` with the current state, how to run and test everything, and this line at the top: **"Task 6 complete. Ready to receive SPEC.md for gap analysis (Task 7)."**
5. Commit `chore: task 6 complete`.
6. **Stop.** Do not start new feature work. Tell the user Task 6 is finished, summarize the report in a few lines, and say the codebase is ready for SPEC.md.

---

## Done when
- [ ] Every item from Tasks 1–5 is ✅ or ⛔ with a written reason
- [ ] `BUGS.md` lists every bug found by all 17 hunts; every CRITICAL and HIGH bug is fixed with a regression test
- [ ] All 30 bug classes have prevention code and a passing test (or ⛔ with a reason)
- [ ] No skipped, weakened or deleted tests used to get a pass
- [ ] Full suite, property tests, adversarial, chaos and copy checks pass on a clean checkout
- [ ] Coverage targets met
- [ ] `TASK6_REPORT.md` and `HANDOFF.md` written honestly, including what's blocked
