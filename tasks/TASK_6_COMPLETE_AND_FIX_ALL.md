# TASK 6 — Finish Every Incomplete Task, Then Audit Against SPEC.md and Fix Every Bug

**Recommended model:** Claude Opus 5.5 for Phases 0, 3 and 5 (audit, bug hunt, final verification). Sonnet 5.5 is fine for Phase 1 (finishing routine incomplete work) and Phase 4 (fixing simple, well-described bugs).
**Run this in the existing project folder.** Do not start a new repo.

---

## How to start this task in Claude Code
Paste this:

```
Read TASK_6_COMPLETE_AND_FIX_ALL.md and follow it exactly, phase by phase.
Do NOT read SPEC.md until Phase 2 tells you to.
Keep AUDIT.md, BUGS.md and HANDOFF.md updated as you go so work survives /clear.
```

If the session runs out of room, run `/clear` and paste:
```
Continue TASK_6_COMPLETE_AND_FIX_ALL.md. Read HANDOFF.md, AUDIT.md and BUGS.md first and resume from the current phase.
```

---

## Your role
You are a principal engineer taking over a commercial trading system that customers will run with **real capital** (LIVE is the default mode; PAPER exists for testing). Earlier sessions worked through task files `TASK_1` to `TASK_5`, but parts of several tasks are incomplete, and nobody has checked the whole codebase against the master spec yet.

Your job, in this order:
1. Find out exactly what is finished, partial, missing or broken.
2. Finish every incomplete part of Tasks 1–5.
3. Only then load `SPEC.md` and compare the codebase against it.
4. Hunt for bugs systematically and fix every one, with a test proving each fix.
5. Verify everything and report honestly.

**Honesty rules (non-negotiable):**
- Never mark something done without a passing test or a reproducible check that proves it.
- Never delete, skip, weaken or `xfail` a test to make it pass. If a test is wrong, explain why in `BUGS.md`, fix the test, and keep the original intent.
- Never stub a function with `pass`, `TODO`, `NotImplementedError` or fake return values and call it complete.
- If something can't be finished (for example, a broker adapter needing credentials you don't have), say so plainly in `HANDOFF.md` with exactly what's needed. Don't hide it.
- Safety over speed: when a fix touches the Risk Engine, OMS, order submission, stops or the kill switch, use the most conservative behavior (fail closed).

---

## Phase 0 — Inventory and baseline (do not change code yet)
1. Read `HANDOFF.md`, `DECISIONS.md`, `docs/bug-matrix.md` (if present), and every `TASK_*.md` file **except** `SPEC.md`.
2. Map the repo: list every package and module, and what each one actually contains.
3. Run the full baseline and record the raw results in `AUDIT.md`:
   - `ruff check .`
   - `mypy` on the strict packages (`bot/core`, `bot/risk`, `bot/oms`, `bot/markets`)
   - `pytest -q` with coverage (`--cov=bot --cov-branch`)
   - `pip-audit`
   - the float-ban lint check
   - a scan for unfinished code: `grep -rnE "TODO|FIXME|XXX|HACK|NotImplementedError|^\s*pass\s*$|\.\.\.\s*$" bot/`
   - a scan for skipped/xfailed tests: `grep -rnE "skip|xfail" tests/`
4. Build a **completion matrix** in `AUDIT.md`: for each task file (1–5), go through every bullet in its *Scope* and *Done when* sections and mark it:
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
2. Implement it fully, following the conventions already in the codebase (`Decimal` for money, UTC timestamps, pydantic models, write-ahead journaling, every order through the Risk Engine approval token).
3. Write tests that prove it, including failure paths.
4. Run the affected test suite plus the whole suite (to catch regressions).
5. Update the completion matrix in `AUDIT.md` to ✅ with the test name.
6. Commit with a clear message, e.g., `feat(oms): crash recovery rebuilds synthetic stops before accepting signals`.

Rules for this phase:
- Finish the safety-critical items (Risk Engine, OMS, stops, kill switch, reconciliation, preflight) before anything cosmetic.
- When a task file is ambiguous, choose the safer option and record it in `DECISIONS.md`.
- Do not add features that aren't in the task files yet. That comes in Phase 2.
- For broker adapters you can't test without credentials: implement against the official current docs, write contract tests that skip cleanly without credentials, mark them ⛔ with what's needed to run them, and continue.

**Phase 1 exit gate:** every item in the completion matrix is ✅ or ⛔ (with a reason). The full test suite passes. No new `TODO` or `NotImplementedError` in `bot/`. Update `HANDOFF.md` and commit `chore: tasks 1-5 complete`.

---

## Phase 2 — Inject SPEC.md and run a gap analysis
Only now: read `SPEC.md` in full. It is the master specification and wins over any task file where they disagree.

Compare the codebase against **every** section of SPEC.md. Create `SPEC_GAPS.md` with one row per requirement:

| SPEC § | Requirement | Status (✅/🟡/❌/⛔) | Evidence (file / test) | Action |
|---|---|---|---|---|

Pay special attention to:
- §1 Operating modes: LIVE is the shipped default, Live Preflight blocks trading on any failure, 10-day ramp-up, PAPER and LIVE fully isolated
- §2 Objective function: optimization targets out-of-sample MAR, not win rate
- §4 Every listed broker adapter and every listed market rule pack; India specifics in §4.3
- §8 Risk Engine: every pre-trade check, in-trade control, breaker, kill switch behavior and test requirement
- §9 OMS: write-ahead state machine, idempotency, slicing, reconciliation, crash recovery
- §12 AI layer: advisory only, model routing, token budget, injection defense
- §15 All 30 known bug classes
- §18 Acceptance criteria

Then implement every 🟡 and ❌ gap, in the same safety-first order, with tests, updating `SPEC_GAPS.md` as you go. Commit per gap or per small group of gaps.

**Phase 2 exit gate:** every SPEC requirement is ✅ or ⛔ with a reason. Full suite passes.

---

## Phase 3 — Systematic bug hunt (find everything before fixing)
Create `BUGS.md`. Every bug gets an entry:

```
### BUG-### — short title
- Severity: CRITICAL / HIGH / MEDIUM / LOW
- Area: risk / oms / brokers / markets / data / backtest / learning / ai / interfaces / compliance / licensing / packaging
- Found by: (method below)
- Reproduction: exact steps or a failing test
- Expected vs actual:
- Root cause:
- Fix: (filled in Phase 4)
- Regression test: (name)
- Status: open / fixed / wontfix (with reason)
```

**Severity guide:**
- **CRITICAL:** could lose customer money or bypass risk. Examples: an order skips the Risk Engine, a duplicate order, an unprotected position, a breaker failing to trip, the kill switch failing, LIVE/PAPER leakage, a risk limit being exceeded, secrets leaking.
- **HIGH:** wrong P&L, sizing, fees or exposure; a crash in a live path; reconciliation missing a mismatch; wrong session or holiday handling.
- **MEDIUM:** incorrect behavior in non-trading paths (reports, UI, backtest accuracy).
- **LOW:** cosmetic issues, docs, minor UX.

**Run every one of these hunts and log what each finds:**

1. **Bug-class sweep:** for each of the 30 bug classes in SPEC §15, find the code that prevents it and the test that proves it. Write a *new adversarial test* for any class that lacks one. A missing or weak test counts as a bug.
2. **Order-path trace:** trace every code path that can lead to `place_order`, `modify_order` or `cancel_order` on any adapter. Any path that doesn't go through Risk Engine approval and the OMS is CRITICAL.
3. **Fail-closed audit:** in `bot/risk` and `bot/oms`, find every `try/except`, default value, `or` fallback, `.get(..., default)` and early return. Any one that could result in *approving* or *sending* an order when something is missing or broken is CRITICAL.
4. **Money math audit:** search for `float(`, `round(`, `/` and `*` on prices, quantities and money. Check rounding direction (quantity always down, risk never up), currency handling and FX conversion.
5. **Time audit:** naive datetimes, `datetime.now()` without a timezone, local-time assumptions, DST edges, session boundaries, holiday handling, expiry dates.
6. **Concurrency audit:** shared mutable state across asyncio tasks, missing locks around per-instrument state, unawaited coroutines, tasks created without error handling, blocking calls inside the event loop.
7. **Crash/restart chaos run:** inject a crash at every OMS state transition and at random points during fills; restart; verify zero duplicates, every position protected, and breakers and kill-switch state preserved.
8. **Property-based fuzzing:** `hypothesis` on sizing, tick and lot rounding, fee models, exposure calculations and the order state machine (stateful testing). Target 100k+ examples for the risk sizing properties.
9. **Market-rule edge cases:** India freeze-quantity slicing, circuit-locked stocks, F&O price bands, MIS square-off timing, expiry-day handling, T+1 settlement; US half-days and SSR; 24/7 crypto rollovers.
10. **Adapter conformance:** run the contract suite on every adapter that has sandbox credentials. For the rest, check request and response mapping against the current official docs, especially error codes, rate limits, partial fills and order-status lookups.
11. **Backtest integrity:** run the leaky-strategy test, check survivorship warnings, and compare backtest vs paper on the same data within the documented tolerance.
12. **AI and injection:** run the injection fixtures through news, Telegram and webhooks; malformed JSON; timeouts; hallucinated tickers and quantities; token-budget exhaustion. Nothing may cause an order or a config change.
13. **Security:** secrets in logs, prompts, the DB or error messages (canary test); dashboard auth and 2FA; webhook HMAC and replay protection; file permissions on the keys and the limits signature.
14. **Static analysis:** `ruff` (all rules the project enables), `mypy --strict` on the critical packages, `bandit -r bot`, `pip-audit`, `vulture` for dead code. Triage every finding: either log it as a bug or note why it's a false positive.
15. **Resource/soak smoke:** run the system in PAPER for at least 2 hours with the simulator at an accelerated clock; watch memory, file handles, DB growth and the task count. Any upward trend is a bug.
16. **Copy check:** run the marketing-claims scanner over code, UI strings and docs. Any promised return, win rate, "guaranteed" or "risk-free" wording is a bug.

Don't fix anything in this phase except trivial typos. Find first, so you can see the full picture and the patterns. Commit `docs: task 6 bug inventory` with `BUGS.md` complete.

---

## Phase 4 — Fix every bug, in severity order
Fix **all** CRITICAL bugs, then HIGH, then MEDIUM, then LOW. For each bug:
1. Write a failing regression test that reproduces it.
2. Fix the root cause, not the symptom.
3. Run the regression test, then the full suite.
4. Look for the same bug pattern elsewhere in the codebase (fix every instance, log each as a linked bug).
5. Update the `BUGS.md` entry: fix, test name, status `fixed`.
6. Commit: `fix(area): BUG-### short description`.

Rules:
- A bug may only be `wontfix` if it's LOW severity and has a written reason. CRITICAL and HIGH bugs can never be `wontfix`.
- If a fix changes behavior a customer would notice, note it in `CHANGELOG.md`.
- If fixing one bug reveals others, add them to `BUGS.md` and keep going.
- Re-run hunts 2, 3 and 7 (order-path trace, fail-closed audit, chaos run) after all CRITICAL fixes, because fixes often introduce new paths.

---

## Phase 5 — Final verification and report
1. Run everything from scratch on a clean checkout: lint, types, full tests with coverage, property tests (100k), adversarial and chaos suites, contract suite (where credentials exist), bandit, pip-audit, copy check, the 2-hour accelerated soak.
2. Coverage targets: `bot/risk` ≥ 95% lines and branches, `bot/oms` ≥ 90%, overall ≥ 80%. Raise coverage where it's below the targets, testing real behavior and not padding.
3. Go through SPEC.md §18 acceptance criteria one by one and record pass/fail with evidence.
4. Write `RELEASE_READINESS.md`:
   - Summary: ready / not ready, in one sentence
   - Completion matrix totals (Tasks 1–5) and SPEC gap totals
   - Bug totals by severity: found / fixed / open / wontfix
   - §18 acceptance criteria table with evidence
   - Everything ⛔ blocked and exactly what's needed to unblock it (credentials, accounts, data subscriptions, the 14-day soak, the live validation on the seller's account)
   - Remaining risks, in plain language
5. Update `HANDOFF.md` with how to run, test and release the system, and the exact next steps.
6. Commit `chore: task 6 complete — release readiness report`.

---

## Done when
- [ ] Every item from Tasks 1–5 is ✅ or ⛔ with a written reason
- [ ] Every SPEC.md requirement is ✅ or ⛔ with a written reason
- [ ] `BUGS.md` lists every bug found by all 16 hunts; every CRITICAL and HIGH bug is fixed with a regression test
- [ ] No skipped, weakened or deleted tests used to get a pass
- [ ] Full suite, property tests, adversarial, chaos and copy checks pass on a clean checkout
- [ ] Coverage targets met
- [ ] `RELEASE_READINESS.md` written honestly, including what's blocked
