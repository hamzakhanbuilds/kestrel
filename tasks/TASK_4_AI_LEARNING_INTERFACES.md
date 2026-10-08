# TASK 4 — Live Startup, AI Layer, Self-Learning Loop and Control Surfaces

**Recommended model:** Claude Sonnet 5.5 for Parts A, B and D. Switch to Claude Opus 5.5 for Part C (the learning loop).
**Depends on:** Tasks 1–3 (foundation, Risk Engine, OMS, adapters, backtester, strategies).
**Source of truth:** `SPEC.md` §1, §2, §7, §12, §13, §14. If this file and SPEC.md disagree, SPEC.md wins.

---

## Your role
You are turning the engine into a product customers operate: a safe LIVE startup, an AI assistant that advises but never trades directly, a self-learning loop that improves strategies without touching risk limits, and the dashboard, Telegram and CLI people use every day.

Before starting: read `SPEC.md`, `HANDOFF.md`, and the public APIs of the Risk Engine and OMS.

---

## Part A — Modes, Live Preflight, wizard, ramp-up — Sonnet 5.5

### A.1 Modes
- `mode: live` is the shipped default; `mode: paper` via config or dashboard toggle; `SHADOW` used by the learning loop; `BACKTEST` via CLI/dashboard.
- Switching mode requires stopping trading, flattening or confirming open positions, and dashboard 2FA. Separate DBs and ID namespaces per mode (already built in Task 1 — verify).

### A.2 Live Preflight (runs at every LIVE startup; any failure blocks trading and tells the customer exactly what to fix)
Broker connection and account ID match; market data subscriptions for every traded instrument; NTP drift < 500 ms; reconciliation clean; risk limits file present, valid and signed; static IP matches the whitelisted IP where required (India); today's instrument master loaded; kill switch reachable from dashboard and Telegram; disk space and DB/journal writable; broker session token valid for the day; crypto keys have withdrawals disabled where checkable.

### A.3 First-run wizard
Connect live broker → verify account type, permissions and base currency → run preflight → show risk disclosure and require a typed acknowledgment (store with timestamp and license ID) → choose risk profile (default Balanced) → choose strategies → go live, or switch to paper.

### A.4 Live ramp-up
Wire the Task 2 ramp-up multiplier: first 10 live trading days and 10 days after any strategy version change at 50% risk. Turning it off requires an acknowledgment.

---

## Part B — AI layer (`bot/ai`) — Sonnet 5.5
Claude is **advisory only** and never in the order path. Every AI output is validated against the instrument master and passes the Risk Engine before anything happens (bug class #29).

### B.1 Roles
1. **Trade reviewer** (opt-in per strategy): input = candidate signal + summarized features (not raw bars) + portfolio exposure + top 5–10 relevant lessons. Output = strict JSON `{decision: approve|reject|reduce, confidence, thesis, invalidation}`. Timeout (default 10 s) or two malformed outputs → skip the trade. "Reduce" can only lower size.
2. **Reflection writer**: after each closed trade and at end of day, store a structured lesson tagged by strategy, market and regime.
3. **Research assistant**: portfolio and journal Q&A.
4. **Natural-language control**: map text to typed, whitelisted commands (`PauseStrategy`, `ResumeStrategy`, `ClosePosition`, `SetAlert`, `ShowRisk`…). Any command that trades or changes settings requires a confirm button. The AI can never call adapters, the OMS or the risk signer.

### B.2 Model routing (config-driven; customer supplies their own Anthropic API key)
- Command parsing, headline tagging, daily summaries → Claude Haiku 4.5
- Trade reviews, reflections → Claude Sonnet 5.5
- Monthly lesson distillation → Claude Opus 5.5
Model names live in config so they can be changed without code edits. Check Anthropic's current docs for model IDs and SDK usage before coding.

### B.3 Token efficiency
AI only on rule-filtered candidates, never per bar; prompt caching for static system prompts; Batch API for nightly and monthly jobs; top-k lesson retrieval; short JSON outputs; per-day token budget with graceful degradation (skip AI review, never block trading or stops). Track tokens and cost per day in the journal.

### B.4 Memory
Reflection store with retrieval (SQLite FTS5 by default; optional small vector index).

### B.5 Prompt-injection defense (bug class #30)
News, webhook payloads, Telegram text and any external content are untrusted data: delimited, labelled as data, never able to change settings or cause orders. Secrets never appear in prompts (canary-secret test).

### B.6 Tests
Malformed output, timeout, hallucinated ticker, oversized quantity, injection fixtures in headlines and Telegram messages → zero orders and zero config changes.

---

## Part C — Self-learning loop (`bot/learning`) — Opus 5.5
The Bot improves only through **measured, gated, reversible** changes. It tunes strategy parameters and allocation; it can **never** modify risk limits, profiles or seller ceilings (tested).

### C.1 Journal analytics
Nightly per strategy × market × regime: expectancy, win rate, payoff ratio, profit factor, Sharpe, Sortino, MAR, max drawdown, slippage drift, cost drag. Measured costs and slippage feed the backtester's cost model.

### C.2 Regime detection
Explainable daily label per market: trend strength (ADX/slope) × volatility percentile; optional 2–4 state HMM. Stored on every bar and trade.

### C.3 Allocation
Thompson-sampling bandit (or similar) over strategies, conditioned on regime, using after-cost risk-adjusted returns. Constraints: per-strategy cap, minimum floor, max change per week, correlation penalty. Output = allocation weights the Risk Engine uses as a size multiplier (≤ 1.0 — can only reduce).

### C.4 Walk-forward re-optimization (weekly)
Minimum trade count; score parameter neighborhoods (plateaus), not single best points; Deflated Sharpe Ratio and Probability of Backtest Overfitting with rejection thresholds; out-of-sample ≥ 30% of the window; measured costs. Objective from SPEC §2 (out-of-sample MAR subject to drawdown limit and positive expectancy).

### C.5 AI lesson distillation (monthly, Opus via Batch API)
Claude proposes candidate rule changes (plain language + code diff + expected effect). Candidates only enter the pipeline; never deployed directly.

### C.6 Promotion pipeline
`candidate → walk-forward backtest → SHADOW alongside LIVE (≥ N signals or ≥ M weeks) → customer approval in dashboard → LIVE at ramp size → full size`
- Advance only if it beats the incumbent on out-of-sample MAR without worse max drawdown.
- Every version immutable and tagged; one-click rollback.
- Auto-demotion: live drawdown > 1.5× backtested max, or negative expectancy over the last N trades → revert to last good version, alert.

### C.7 Tests
Learning code cannot write limits or read the signing key; rollback restores exact prior parameters; demotion triggers at thresholds; an overfit candidate (sharp peak, high PBO) is rejected.

---

## Part D — Control surfaces (`bot/interfaces`) — Sonnet 5.5
Read the `frontend-design` guidance if available before building the dashboard UI.

- **Dashboard (FastAPI + React or HTMX, responsive for phones):** large mode banner (red LIVE / blue PAPER); equity and P&L in base currency; positions by broker and market; risk-limit utilization gauges; breaker states; ramp-up status; strategy allocation; journal browser; backtest runner; promotion pipeline with approve/reject; reconciliation resolution screen; compliance exports; kill switch (Freeze and Flatten); 2FA re-arm. Auth: password + TOTP, HTTPS, session timeout, optional IP allowlist.
- **Telegram:** whitelisted user IDs; `/status /pnl /positions /risk /pause /resume /freeze /kill /login /ask`; trade and settings commands need inline confirm with 60 s expiry; push alerts for fills, breaker trips, reconciliation issues, token expiry, preflight failures; daily and weekly reports. `/login` sends the customer the broker's own login link for the daily Indian token flow.
- **CLI:** full parity with the dashboard.
- **Local hotkey** for the kill switch.
- **Notifications:** email and Telegram; optional SMS via a customer-provided provider.

---

## Done when
- [ ] LIVE startup blocked by each failing preflight check (one test per check).
- [ ] Wizard completes end-to-end against a paper account and a live-mode dry run.
- [ ] AI tests and injection fixtures pass; token budget degrades gracefully.
- [ ] Learning loop tests pass; promotion, rollback and demotion work end-to-end in SHADOW.
- [ ] Dashboard, Telegram and CLI can do everything in the lists above; kill switch works from all four entry points.
- [ ] Bug-matrix rows #29 and #30 done; any rows touched updated.
- [ ] `HANDOFF.md` updated for Task 5: how to run the full system, config reference, open issues.

**Next task:** `TASK_5_COMPLIANCE_PACKAGING_HARDENING.md`.
