# TASK 5 — Compliance, Commercial Packaging, Hardening and Release

**Recommended model:** Claude Sonnet 5.5 for Parts A–C. Switch to Claude Opus 5.5 for Part D (final release review).
**Depends on:** Tasks 1–4 (the complete working system).
**Source of truth:** `SPEC.md` §11, §14, §15, §16, §17 (milestones 12–14), §18, §19. If this file and SPEC.md disagree, SPEC.md wins.

---

## Your role
You are turning a working system into a product that can be sold for a premium price and trusted with customers' real capital: compliant, installable, licensed, documented, and proven stable. Nothing ships until every acceptance criterion in SPEC §18 passes.

Before starting: read `SPEC.md`, `HANDOFF.md`, and `docs/bug-matrix.md`.

---

## Part A — Compliance module (`bot/compliance`) — Sonnet 5.5
Hooks and tooling, not legal advice. Config: `jurisdiction` (customer) and `seller_jurisdictions` (license).

- **India (SEBI retail algo framework):** verify every order from Indian adapters carries the broker-provided Algo-ID / strategy ID; static-IP enforcement plus `docs/india-static-ip.md` (VPS options with static IPs); OPS limiter configured below the self-registration threshold by default; 5-year audit retention; white-box strategy documentation export (logic, parameters, risk controls per strategy); broker-side algo registration workflow in `docs/india-compliance.md`.
- **US:** pattern-day-trader checks (or whatever rule currently replaces it — verify) for small margin accounts; short-sale restriction and limit-up/limit-down halt awareness; wash-sale tagging in tax exports.
- **EU/UK:** retail product-eligibility flags from broker rejects plus a configurable blocklist.
- **Restricted markets** (e.g., China Stock Connect): rule packs mark no day trading and daily price limits.
- **All:** exportable audit trail (orders, modifications, cancels, risk decisions, AI verdicts, parameter versions) as CSV and JSON; tax-lot CSV export; data-retention settings.

---

## Part B — Licensing (`bot/licensing`) — Sonnet 5.5
- Signed license keys (Ed25519): customer ID, tier, expiry, allowed adapters, **seller ceilings** (feeds Task 2's `SellerCeilings`), seller jurisdictions.
- Machine binding with a transfer allowance; offline grace period; clear messages on expiry (trading stops safely: freeze new entries, keep stops and exits working, never abandon open positions).
- Tiers:
  - *Standard:* 1 broker, core strategies, dashboard, Telegram
  - *Pro:* all adapters, full strategy library, learning loop, AI layer
  - *Enterprise / white-label:* branding, multi-account, priority support
- Seller-side CLI tool to issue, revoke and renew keys (kept out of the customer package).

---

## Part C — Packaging, docs and legal — Sonnet 5.5
- **Installer:** one-command Docker Compose for Linux, macOS and Windows; VPS guide (including static-IP providers for India); small-PC / Mac mini guide.
- **Updates:** signed releases with changelog; never auto-apply while LIVE positions are open; rollback supported.
- **Reports:** daily and weekly PDF/Telegram reports, monthly performance statement, tax-lot export.
- **Docs site** (MkDocs Material or similar): quick-start per broker (every Indian broker included), risk guide, strategy guides, compliance guides, troubleshooting, FAQ, video-script outlines.
- **Transparency pack:** reproducible walk-forward reports with out-of-sample periods labelled; template for a dated track record from the seller's own account.
- **Legal files (templates for a lawyer to review):** commercial `LICENSE` (EULA), `DISCLAIMER.md` (no investment advice, no guaranteed returns, past performance does not predict future results, customer responsible for their trades, account and compliance), privacy notice, opt-in-only telemetry.
- **`SELLING_CHECKLIST.md`:** per-jurisdiction steps the seller completes before selling — for India: exchange empanelment through a broker, strategy registration and Algo-IDs, and SEBI Research Analyst registration if selling black-box strategies; plus company registration, payments, tax, support process, and a lawyer's review of EULA and disclaimer.
- **Copy check:** a CI script that scans code, UI strings, docs and marketing text for promised returns, win-rate promises, "guaranteed", "risk-free" and similar phrases, and fails the build if found.

---

## Part D — Hardening and release — Opus 5.5 for the review

### D.1 Bug matrix
Go through all 30 rows of `docs/bug-matrix.md`. Every row must be `done` with a named passing test. Fix anything open.

### D.2 Soak test
Harness for a 14-day continuous run in PAPER across ≥ 4 adapters (e.g., Kite, IBKR, Alpaca, CCXT): resource monitoring (memory, CPU, file handles, DB size), reconciliation log, crash counter. Pass = no memory growth trend, zero unreconciled state, zero unprotected positions (bug classes #26, #27). Document how to run it; the seller runs the full 14 days.

### D.3 Small-size live validation
Checklist and scripts for the seller to run the bot LIVE on their own account at minimum size before first sale, comparing live fills and slippage with backtest and paper.

### D.4 Security review
Secrets scan, canary-secret test, dependency audit, dashboard auth tests, webhook signature and replay tests, file-permission checks on keys and limits.

### D.5 Release review (Opus 5.5)
Review the whole codebase against SPEC §18 acceptance criteria, one by one:
- [ ] Fresh install → live preflight passing in under 20 minutes with the quick-start
- [ ] Every adapter passes the contract suite
- [ ] Every row in the bug matrix has a passing test
- [ ] Risk Engine adversarial and chaos suites 100% pass; fails closed
- [ ] Computed risk never exceeds limits (property tests, 100k cases)
- [ ] Kill switch flattens across all adapters in < 5 s
- [ ] Crash at any point in the order lifecycle → zero duplicates, every position protected
- [ ] Backtest vs paper within documented tolerance
- [ ] Learning loop and AI cannot modify risk limits or ceilings
- [ ] Injection fixtures cause zero orders or config changes
- [ ] No secrets in logs or prompts
- [ ] 14-day soak harness ready and a short soak passes
- [ ] Zero return guarantees in any text (copy check passes)

Write `RELEASE_REPORT.md`: each criterion with pass/fail and evidence (test names, logs), remaining risks, and anything the seller must do manually before selling.

---

## Done when
- [ ] Parts A–C complete and documented.
- [ ] Bug matrix 30/30 done.
- [ ] `RELEASE_REPORT.md` shows every acceptance criterion passing, or lists precisely what blocks release.
- [ ] Release artifacts built and signed; version tagged `v1.0.0` (only if everything passes; otherwise `v1.0.0-rc`).
- [ ] `HANDOFF.md` final: how to build, release, support and update the product.
