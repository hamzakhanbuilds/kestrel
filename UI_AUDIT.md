# UI audit (Task 8, Phase 0)

Inventory of the dashboard as of commit `a86d281` (the Kestrel re-skin), before any Task 8 work. No code was changed for this audit.

**Method.** The real bot ran in PAPER mode on the built-in market simulator (`~/Kestrel/demo.py`, the same `create_dashboard` the product uses).
Headless Chrome captured every screen at 390, 768 and 1440 px, in light and dark (`docs/ui-audit/screens/`, 13 images; in the full-page phone captures the fixed section bar appears mid-page, a capture artefact). A probe script measured
touch targets, accessible names, text contrast (WCAG formula on computed colours), horizontal overflow and headings on each capture. I also
reviewed every screenshot by eye. A full axe-core run and a real screen reader were **not** available in this session (see the end).

## 1. Screens and flows that exist

| Screen / flow | Where | Notes |
|---|---|---|
| Sign-in (user, password, authenticator code) | `index.html#login-card` | Mascot panel, product name, tagline. One flow; no "forgot password" (by design: `bot auth` on the machine). |
| Dashboard (single long page, 13 sections) | `index.html#app` | Overview tiles, kill switch, positions, breakers and ramp-up, risk-limit gauges, strategies, alerts, reconciliation, Ask, mode, promotion pipeline, backtest, compliance exports, journal. |
| Phone section bar | `#tabbar` (≤700 px) | Anchors to Home, Positions, Kill, Alerts, More. Not real screens: it scrolls one page. |
| Offline page | `offline.html` | Served by the service worker when the bot can't be reached. No last-known state, no timestamp. |
| Installable app | `manifest.webmanifest`, `sw.js` | Works only with a trusted certificate (Tailscale route); the self-signed LAN route can't install. |
| Confirmations | `window.confirm()` / `prompt()` / `alert()` | Freeze, flatten, close position, roll back, reject candidate, accept broker position. Native browser dialogs: unstyled, no plain-language summary, can't show amounts. |

There is **no** first-run or broker-connect flow in the UI (the set-up wizard is CLI-only: `bot setup`), no settings screen, no profile picker, no
reports screen, no learn/glossary content, no per-user preferences.

## 2. What SPEC §13 asks for that the dashboard lacks or only half shows

| §13 item | State |
|---|---|
| Mode banner | Present (badge in the header). **Gap:** in PAPER the badge fails contrast in dark mode (2.66:1). The banner is a small pill, not the "large, coloured mode banner" of §1.3. |
| Equity and P&L in base currency | Present (tiles). Base currency shown only in the equity label. |
| Positions **by broker / market** | Flat list; no grouping. |
| Risk-limit utilisation gauges | Present, but labelled with raw keys (`gross_exposure`, `largest_instrument`) and raw units (`x`, `count`). |
| Circuit-breaker status | Present as "ok" / "TRIPPED" text only. |
| Strategy allocation | **Missing.** `/api/allocation` exists but the UI never calls it; the "Size" column shows the multiplier or "–". |
| Journal browser | Present but empty until "Load" is pressed; shows raw JSON payloads cut at 300 characters. |
| Backtest runner | Present; result is a raw JSON dump. |
| Promotion pipeline approve/reject | Present; stage shown as raw enum (`awaiting_approval`). |
| Compliance exports | Present. **Bug:** after a fresh sign-in the export list is empty (it is only loaded when the page opens already signed in), so the select is blank. |
| Kill switch | Present and prominent. Re-arm needs a 2FA code. **Gap:** not reachable "in one tap from every screen" on desktop (it scrolls away); on phone the section bar's Kill link scrolls to it. |
| Reports (daily, weekly, monthly, PDF) | **Missing from the UI.** `/api/report/{period}` and `/pdf` exist. |
| Drawdown re-arm, risk-profile change, ramp-up acknowledgement, alert rules | **Missing from the UI.** Endpoints exist (`/api/rearm/drawdown`, `/api/limits`, `/api/ramp/acknowledge`, `/api/alert-rules`). CLI has parity; the dashboard doesn't. |

## 3. Accessibility gaps

* **Touch targets.** Phone layout passes except the brand link (30 px tall) and "Sign out" (29 px). At 768 and 1440 px, 23–25 controls are under 44 px (buttons are 2.7 rem ≈ 43 px; inputs and selects similar).
* **Contrast** (WCAG AA, measured): Freeze button text on amber 4.24:1 (needs 4.5); PAPER badge in dark 2.66:1. Everything else measured passes. Loss figures in red and gains in green rely on colour plus a minus sign; acceptable, but see §6 on tone.
* **Headings.** No `h1` once signed in; every section is an `h2`, and the overview has no heading at all.
* **Landmarks.** `header`, `main`, `nav` exist; the overview tiles and alerts have no region labels. The alerts list is not a live region, so new breaker trips aren't announced.
* **Focus.** Visible focus ring exists (`:focus-visible`). Native `confirm()` dialogs trap focus correctly but can't be styled or described.
* **Charts.** The equity sparkline has an `aria-label` but no text summary of what it shows.
* **Colour-only information.** Gauge state (green/amber/red bar) carries the warning; there's a number beside it but no word ("near the limit").
* **Motion.** Only `scroll-behavior` and small transitions; `prefers-reduced-motion` is respected.
* **Language.** `lang="en"` only. No i18n; every string is hard-coded in `index.html` and `app.js`. No RTL support (physical `left/right`, `margin-left` and so on).

## 4. Inconsistent components, hard-coded colours and spacing

* **No scale.** `style.css` uses 18 different font sizes, 41 different rem spacing values and 6 corner radii (5, 10, 12, 16, 24 px and pill).
* **Hard-coded colours outside the token block:** about 20 (`#fff` ×5, `#9DB1C1` ×3, `#F4EDE3` ×2, `#FFA79F`, `#FF9D95`, `#FBF7F1`, `#B3261E`, `#7BE0A4`, `#7A1712`, `#586B7B`, `#243846`) plus 7 `rgba()` literals for shadows and overlays.
* **Two button systems:** solid coloured (warn, danger, primary) versus outlined defaults versus text links ("Roll back", "Sign out") with no rule for which is which.
* **Tables:** four tables, two styles (stack-on-phone for positions/strategies/candidates, horizontal scroll for the journal).
* **Messages:** results appear in four different ways: `.note` text, `pre` JSON, `alert()`, and inline row text.
* **Empty states:** "No open positions.", "No candidates.", "No alerts." are plain text with no next step; the journal and backtest show nothing at all until used.

## 5. Screens that break or strain on mobile

* **One very long page.** At 390 px the signed-in page is 4,252 px tall (about 5 phone screens). The section bar helps but every "screen" is a scroll position.
* **Header wrap.** At 768 px "Sign out" drops to its own line; at 390 px the user name is hidden.
* **Alerts flood.** Repeated identical alerts (for example, the same refused exit every five seconds) render as a long list of bold red lines; no grouping, no count.
* **Mode card.** Select, code field, two checkboxes and five buttons wrap into a stack with no hierarchy; "Switch" sits next to unrelated checkboxes.
* **Kill-switch pull-up sheet:** doesn't exist; the phone has a "Kill" anchor that scrolls instead.
* Nothing overflows horizontally at 390, 768 or 1440 px (measured).

## 6. Raw jargon and tone problems shown to customers

* Risk gauges: `gross_exposure`, `net_exposure`, `leverage`, `open_positions`, `largest_instrument`, `daily_loss`, `weekly_loss`, `drawdown`, units `x` and `count`.
* Breakers: "Breakers and ramp-up", "Daily halt: ok / TRIPPED", "Ramp-up demo_strategy: no ramp-up in paper mode".
* Positions: stop kind "(native)" / "(synthetic)"; instrument keys like `CRYPTO:BTC-USDT`, `XNAS:AAPL`; "Avg", "Mark".
* Strategies: raw ids (`cross_sectional_momentum`), "paused by breaker", "Size" (allocation multiplier), "Roll back".
* Alerts: raw messages from the engine, e.g. "the Risk Engine refused the exit of CRYPTO:SOL-USDT (soak cycle exit)".
* Mode card: "Run live preflight", "flatten first", "leave positions open", "2FA code".
* Promotion pipeline: stage enums (`awaiting_approval`, `live_ramp`); "Reconciliation" and "Accept broker's position".
* Journal: event types (`risk_decision`, `order_transition`) and JSON payloads.
* Equity tile: "(incomplete)" without saying why.
* Server errors are shown verbatim ("internal error", "request failed (500)").
* **Tone (Task 8 rule 10):** the current re-skin shows losses in large red numerals and gains in green on the summary tiles, and critical alerts in bold red. Task 8 asks for gains and losses in the same calm tone; this must change in Phase 1.

## 7. API endpoints

**Used by the UI today (28):** `POST /api/login`, `/api/logout`; `GET /api/session`, `/api/status`, `/api/pnl`, `/api/positions`, `/api/risk`,
`/api/candidates`, `/api/alerts`, `/api/journal`, `/api/exports`; `POST /api/pause`, `/api/resume`, `/api/freeze`, `/api/flatten`,
`/api/rearm/kill-switch`, `/api/mode`, `/api/start`, `/api/stop`, `/api/preflight`, `/api/close-position`,
`/api/candidates/{id}/approve`, `/api/candidates/{id}/reject`, `/api/strategies/{id}/rollback`, `/api/reconciliation/resolve`,
`/api/backtest`, `/api/export`, `/api/ask`, `/api/command`, `/api/command/confirm`.

**Exist but unused by the UI (10):** `GET /api/strategies`, `/api/allocation`, `/api/reconciliation`, `/api/alert-rules`, `/api/report/{period}`,
`/api/report/{period}/pdf`; `POST /api/rearm/drawdown`, `/api/limits`, `/api/ramp/acknowledge`, `/api/alert-rules`.

**Easy Mode will need (don't exist yet):**

| Need | Why | Notes |
|---|---|---|
| `GET/PUT /api/me/preferences` | UI mode (Easy/Standard/Pro), theme, language, privacy default, guide visible, sound, setup-checklist progress | Per user, stored next to the auth store. Must never touch trading settings. |
| Broker connection state in `/api/status` | Top-bar connection pills; "Needs your attention: broker login expired" | Circuit state, session expiry and reconciliation are known inside the app but not exposed per adapter. |
| `GET /api/brokers/catalog` | "Where do you trade?" cards | From the adapter registry plus per-broker UI copy files: region, special needs (static IP, daily login, MT5 terminal), credential fields and their formats. |
| `POST /api/brokers/test` and `POST /api/brokers/connect` | Guided connect with a Test button | The wizard logic (`bot/runtime/setup.py`) is CLI-only today. Connecting must require a confirm step and 2FA, never echo a secret, and write to the OS keychain / `secrets/` exactly as the CLI does. Biggest security-sensitive addition. |
| `GET /api/preflight` (structured) | Friendly checklist with "fix" links | `POST /api/preflight` returns text only; the checks are structured internally. |
| `GET /api/activity` (+ `GET /api/explain/{seq}`) | "What happened" feed, Gate view | Journal events turned into plain sentences by the event catalog (Phase 5). |
| `GET /api/profiles/preview` | "On your account, Balanced risks about X" | Computed from equity and each profile's limits; `POST /api/limits` already saves a profile. |
| `POST /api/guide/ask` (or extend `/api/ask`) | Ask with page context, "based on:" links, budget state, refusal of advice | Plus `GET /api/ai/status` (key present, budget left). |
| `GET /api/equity/history` | EquityChart | No equity series is exposed; the current sparkline only remembers readings since the page opened. |
| `GET /api/public-ip` | India static-IP step showing the customer's own IP | The preflight already has a `public_ip` hook; expose its result, don't add a new third-party call. |
| `GET/PUT /api/notifications/preferences` | Turn each notification type on or off | Today this lives in `config.yaml` only. |
| Lessons and glossary | Learn screen, Term tooltips | Can be static JSON files served under `/static/` (no endpoint needed). |

## 8. Other findings

* **Rate limit vs the page itself.** The dashboard polls six endpoints every 5 s (72 requests a minute), above the default limit of 60 per minute per address. A single open tab can trip the limit; a phone and a laptop together certainly will. The audit run hit it. Phase 3 should batch the poll into one endpoint (or exempt the read-only status poll) instead of raising the limit.
* **Exports bug** (§2) and **journal empty until loaded** (§2).
* **No last-known state offline** (§1).
* **Brand conflict.** The current identity (ink `#10202B`, russet, ember, cream; fluffy kestrel-chick mascot; wing mark) was chosen by the owner in this project. The Task 8 brief starts from a different palette (navy `#0E2A47`, amber `#E8A317`, paper `#EEF1F4`; Archivo and Inter) and a different mascot (an amber arch with a navy visor face). This needs the owner's decision before Phase 1.
* **Skills.** The `frontend-design` skill named in the brief is not installed in this environment; the `dataviz` skill is.
* **Front-end stack.** DECISIONS 91: dependency-free JavaScript, strict CSP (no inline script or style), no build step. Task 8 should stay inside that rule (it is cheaper to audit), which rules out React component libraries and Playwright component tests; Playwright end-to-end tests against the running dashboard are still possible if Playwright can be installed.

## 9. What this audit could not check

* A real screen reader (VoiceOver, TalkBack), real phones, and an axe-core run (not installed; the probe covers contrast, names, targets, overflow and headings only).
* Performance numbers (to be recorded in Phase 7).
* Live-broker screens (no live account was connected).

## 10. Performance (measured in Task 8, Phase 7.3)

Profile: signed-in first visit to Easy Home, a 390 px window, CPU 4x slower than the test machine, about 1.6 Mbps with 150 ms latency
(`tests/interfaces/test_ui_performance.py`, budgets enforced on every run). Fonts: the system faces are used, so there is nothing to bundle or subset.

| | Before | After |
|---|---|---|
| Transferred, cold cache | 168,521 bytes (26 requests) | **26,935 bytes** (25 requests) |
| Transferred, repeat visit | 152,211 bytes | **10,625 bytes** (conditional requests, mostly 304) |
| Layout shift (CLS) | **0.290** (the top bar grew a row once its tools arrived) | **0.033** |
| First contentful paint | 80 ms | 60 ms |
| Largest contentful paint | 948 ms | 844 ms |
| DOMContentLoaded / load | 338 ms / 1,101 ms | 279 ms / 284 ms |

What changed: static files are gzip-compressed once at start-up and carry an `ETag` (API answers are never compressed, to avoid BREACH-style
guessing); the 141 KB sign-in picture loads only when the sign-in card is shown; Connect, the Gate and the Ask panel load the first time they
are opened; the top bar's height is reserved from the first paint (a local, secret-free "was signed in" hint) so the page no longer jumps.
Budgets asserted: cold ≤ 45,000 bytes, repeat ≤ 20,000, ≤ 30 requests, CLS ≤ 0.1, LCP ≤ 4 s on this profile.

Not measured: a real mid-range phone and a real network; the numbers above are an emulation on one laptop.
