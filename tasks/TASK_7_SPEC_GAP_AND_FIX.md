# TASK 7 — Inject SPEC.md, Close Every Gap, Fix Every Bug

**Recommended model:** Claude Opus 5.5 for the gap analysis and the final review; Sonnet 5.5 is fine for implementing routine gaps.
**Run only after Task 6 is finished** (`HANDOFF.md` says "Task 6 complete. Ready to receive SPEC.md").
**Before starting:** copy `SPEC.md` into the project folder.

---

## How to start this task in Claude Code
Paste this:

```
Read TASK_7_SPEC_GAP_AND_FIX.md, HANDOFF.md, TASK6_REPORT.md and SPEC.md, then follow TASK_7 exactly.
Keep SPEC_GAPS.md, BUGS.md and HANDOFF.md updated as you go so work survives /clear.
```

To resume after `/clear`:
```
Continue TASK_7_SPEC_GAP_AND_FIX.md. Read HANDOFF.md, SPEC_GAPS.md and BUGS.md first and resume from the current phase.
```

---

## Your role
Task 6 finished Tasks 1–5 and fixed the bugs it found. `SPEC.md` is now the **master specification**, and it wins over every task file where they disagree. Your job: compare the codebase against every requirement in SPEC.md, build what's missing, find and fix every bug the new work or the spec exposes, and produce an honest release-readiness report.

The honesty rules from Task 6 still apply: no fake completions, no weakened or skipped tests, fail closed on anything touching money, and plainly report what's blocked.

---

## Phase A — Gap analysis (no code changes yet)
Create `SPEC_GAPS.md` with one row per requirement in **every** section of SPEC.md:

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
- §16 Commercial packaging
- §18 Acceptance criteria

List any place where SPEC.md contradicts what Tasks 1–6 built. Follow SPEC.md and record the change in `DECISIONS.md`.

Commit `docs: spec gap analysis`.

---

## Phase B — Close every gap
Implement every 🟡 and ❌ row in safety-first order: Risk Engine → OMS / stops / kill switch / reconciliation → market rules → adapters → backtester → preflight and modes → learning loop → AI → interfaces → compliance → licensing → packaging and docs. For each one, write tests, run the full suite, update `SPEC_GAPS.md` with evidence, and commit.

**Exit gate:** every SPEC requirement is ✅ or ⛔ with a reason. The full suite passes.

---

## Phase C — Bug hunt round 2
Re-run all 17 hunts from Task 6 Phase 2 across the **whole** codebase, focusing on code added or changed in Phase B. Add every new finding to `BUGS.md` (continue the numbering). Also check:
- Every item in SPEC §8.5 (risk tests) and §18 (acceptance criteria) has a test that would fail if it broke.
- New code follows every SPEC rule: Decimal, UTC, write-ahead, approval tokens, fail closed.

---

## Phase D — Fix every bug
Same rules as Task 6 Phase 3: severity order, a failing regression test first, fix the root cause, sweep for the same pattern elsewhere, full suite after each fix, never `wontfix` CRITICAL or HIGH. Re-run the order-path trace, fail-closed audit and chaos run after all CRITICAL fixes.

---

## Phase E — Release readiness
1. Run everything on a clean checkout: lint, types, full tests with coverage, property tests (100k), adversarial and chaos suites, contract suite (where credentials exist), bandit, pip-audit, copy check, the 2-hour accelerated soak.
2. Go through SPEC.md §18 acceptance criteria one by one and record pass/fail with evidence.
3. Write `RELEASE_READINESS.md`:
   - Ready / not ready, in one sentence
   - SPEC gap totals
   - Bug totals by severity, across Tasks 6 and 7: found / fixed / open / wontfix
   - §18 acceptance criteria table with evidence
   - Everything ⛔ blocked and exactly what's needed (credentials, accounts, data subscriptions, the 14-day soak, the live validation on the seller's own account, India exchange empanelment)
   - Remaining risks, in plain language
4. Update `HANDOFF.md` and commit `chore: task 7 complete — release readiness`.
5. Stop and summarize the result for the user.
