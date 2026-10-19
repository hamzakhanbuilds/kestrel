# TASK 8 — Premium UI, Easy Mode and the Built-in Guide

Recommended model: Claude Opus 5.5 for Phases 1, 3 and 5 (design direction, Easy Mode architecture, the explain layer). Sonnet 5.5 is fine for Phases 2, 4 and 6 (components, screens, polish). Run after Task 7 (the code is stable and checked against SPEC.md). It can run after Task 4 if you only want the visuals, but the Easy Mode screens depend on behavior that Tasks 6 and 7 finalize. Before starting: make sure `SPEC.md` is in the project folder. Read §1, §8, §12, §13 and §16. SPEC.md wins over this file where they disagree.

## How to start this task in Claude Code

Paste this:

```
Read TASK_8_PREMIUM_UI_EASY_MODE.md, HANDOFF.md and SPEC.md, then follow TASK_8 exactly, phase by phase.
Keep UI_AUDIT.md, DESIGN.md and HANDOFF.md updated as you go so work survives /clear.
```

To resume after `/clear`:

```
Continue TASK_8_PREMIUM_UI_EASY_MODE.md. Read HANDOFF.md, UI_AUDIT.md and DESIGN.md first and resume from the current phase.
```

## Your role

You are the design lead and front-end engineer for a trading platform that customers run with real money. The engine already exists. Your job is to make the interface feel premium, calm and a little delightful, and to add an Easy Mode that lets a first-time trader connect a broker, understand what the bot is doing, and learn as they go, with the built-in AI assistant helping explain things.

Two ideas hold the whole task together:

1. Friendly must never mean weaker. Easy Mode simplifies how things are shown. It never loosens a risk check, skips a confirmation, or hides a warning that matters.
2. Fun must never mean engagement bait. This is a product people trade real money with. Nothing may nudge anyone to trade more, check more, or feel good about luck.

The honesty rules from earlier tasks still apply: no fake completions, no skipped tests, report plainly what couldn't be done.

## Non-negotiable rules

### Safety

1. Every order still passes the Risk Engine. The UI never calls a broker adapter directly.
2. Easy Mode, Standard Mode and Pro Mode show different amounts of detail over the same limits, checks and seller ceilings. A mode can never raise a limit above the customer's signed limits or the license ceiling.
3. Anything that trades, changes settings, or connects a broker needs an explicit confirm step. The kill switch (Freeze and Flatten) is reachable from every screen in every mode in one tap, and re-arming still needs two-factor login.
4. LIVE is still the default mode (SPEC §1). Easy Mode makes PAPER easy to find and explains the difference, but doesn't force or hide either. The mode banner (red LIVE, blue PAPER) is always visible.
5. API keys are masked after entry, never shown in screenshots or logs, never sent to the AI. Key fields turn off autofill and clipboard history hints where the browser allows it. The UI never asks for a broker password.

### The AI guide

6. The AI explains, summarizes and teaches. It never places orders, changes settings, or recommends buying or selling anything. If asked "should I buy X?" it says it can't give investment advice and offers to explain what the bot is doing instead.
7. Every explanation must work with the AI turned off. Each event type has a deterministic plain-language template built from the structured data (see Phase 5). The AI only enriches these and answers follow-up questions. If there's no API key, the token budget is spent, or the call times out, Easy Mode shows the template and keeps working.
8. Text from outside the system (broker error messages, news, webhook payloads) is untrusted data in any AI prompt. It is delimited, labelled as data, and cannot change what the AI is allowed to do.
9. Never invent numbers. Any figure the AI quotes must come from the journal or account data passed in, and the UI shows where it came from.

### Behavioral safety (what "fun" may and may not mean)

10. No gamified P&L: no streaks, badges for profit, leaderboards, confetti on gains, "you're on fire" language, or red-alarm theatrics on losses. Gains and losses are shown in the same calm tone.
11. No engagement mechanics: no variable rewards, no notifications designed to pull people back, no countdown pressure. Notifications are for fills, breakers, broker problems and the daily summary, and the customer can turn each one off.
12. Celebration is allowed only for setup and learning milestones (broker connected, startup check passed, first lesson finished), never for trading results.
13. No promised returns, win rates, "guaranteed" or "risk-free" wording anywhere, including AI output. The copy check from earlier tasks runs over every UI string and every static explanation.

### Craft

14. No generic "AI trading dashboard" look: no neon glow, glowing brains or circuitry, rocket or money-rain imagery, decorative candlestick wallpaper, or fabricated profit counters. Illustrative data is always labelled as illustrative.

## Phase 0 — Inventory (no code changes)

1. Read `HANDOFF.md`, `DECISIONS.md` and the existing `bot/interfaces/dashboard` code. Run the dashboard and screenshot every screen at 390, 768 and 1440 px wide, in light and dark if both exist.
2. Write `UI_AUDIT.md`: every screen and flow that exists, what's missing from SPEC §13, accessibility gaps, inconsistent components, hard-coded colors and spacing, screens that break on mobile, and every place the UI shows raw jargon.
3. List the API endpoints the UI uses, and note any that Easy Mode will need and don't exist yet.

Commit `docs: ui audit`.

## Phase 1 — Design direction and tokens

Use the `frontend-design` skill if it's available, and the `dataviz` skill for every chart.

1. Brand starting point (from the brochure): deep navy `#0E2A47`, amber `#E8A317`, soft paper `#EEF1F4`, with success `#2F8F6B` and stop `#C2412D` used only for status. Fonts: Archivo (wide, for headlines) and Inter (for text), both bundled locally, no external font calls. The recurring "amber gate" bar is the brand device. The product name comes from `brand.name` in config (white-label ready), with "Kestrel" as the placeholder default.
2. Write the design plan first in `DESIGN.md`: color tokens (light and dark, tested for contrast), a type scale, spacing and radius scales, elevation, motion tokens (durations and easings), iconography rules, and a layout concept for each of the three modes. Include simple ASCII wireframes for Easy Mode's Home screen and the Activity screen.
3. Review the plan against this brief before building. Ask whether any part reads like the default for any trading app. If it does, change it and say what changed in `DESIGN.md`. Spend boldness in one place (see "signature moment" in Phase 6) and keep everything else quiet and disciplined.
4. Implement tokens as CSS variables (or the stack's equivalent) with light, dark and system themes. Dark mode must be designed, not inverted.

Commit `feat(ui): design tokens and direction`.

## Phase 2 — Component library

Build one small, consistent library in the existing stack, documented on an internal `/design` page that shows every component in every state.

Required components: Button (primary, quiet, danger), Card and Panel, StatusCard (calm, paused, needs attention), Gauge and Meter (risk limits used), Toggle and ModeBanner, StepCard (for wizards), Term (a tooltip or bottom sheet that defines any jargon on hover or tap), Toast, ConfirmSheet (trade and settings confirmations with a plain-language summary of what will happen), Skeleton loaders, EmptyState (tells you what to do next), ErrorState (says what went wrong and how to fix it, never vague), Tabs, DataTable (sortable, readable on mobile), EquityChart and sparkline (following the dataviz rules), GateView (the animated order-path component from Phase 6), GuideBubble (the AI guide's message component), and PrivacyMask (blurs balances).

Every component: keyboard operable with visible focus, correct ARIA roles, 44 px minimum touch targets, works at 390 px wide, respects `prefers-reduced-motion`, and has loading, empty and error states.

Commit `feat(ui): component library`.

## Phase 3 — App shell and the three modes

1. Mode switcher: Easy, Standard, Pro. New users start in Easy. The choice is saved per user, switchable from the top bar at any time, and never changes any trading setting by itself.
2. App shell: a top bar with the mode banner (LIVE or PAPER), the brokers' connection state, a Privacy button, the Ask button, and the always-visible kill switch. On mobile, a bottom navigation bar and a pull-up sheet for the kill switch.
3. Easy shows few screens and plain words. Standard is today's dashboard, re-skinned with the new system. Pro adds dense tables, full journal and parameter views, backtests and the promotion pipeline.
4. Every Easy screen has a "See the details" link that opens the Standard view of the same thing, so nobody is stuck.

Commit `feat(ui): app shell and modes`.

## Phase 4 — Easy Mode screens

### 4.1 Home

* One StatusCard in plain words: "Everything is running normally", "Paused by you", "Stopped for today: daily loss limit reached", or "Needs your attention: your broker login expired", each with one clear action button.
* At most three numbers, each with a one-line meaning and a Term tooltip: account value, today's change, open positions. A PrivacyMask toggle blurs them.
* The "What I've been doing" feed (Phase 5) with the latest five events.
* A calm safety strip: the current risk profile in words ("Balanced: I risk about half a percent of your account on each trade"), the daily-loss limit used so far as a meter, and the kill switch.
* A setup checklist until every item is done: connect a broker, run the startup check, pick a risk profile, try paper mode, finish the first lesson. Setup milestones may be celebrated (Phase 6).

### 4.2 Connect a broker — a guided flow

* Start with "Where do you trade?" Show broker cards grouped by region (India, US, global, forex, crypto), with search. Only brokers that actually exist in the code are shown, and each card says honestly if it needs something special (a daily login in India, a running MetaTrader terminal, a static IP).
* Each broker has a step-by-step card flow written for a beginner: where to find the API settings on the broker's site, what permissions to turn on (trading only), what to leave off (withdrawals), and what the key and secret look like. Use plain words and a short "why this matters" line for each step. The content lives in data files per broker (`docs/brokers/` plus a UI copy file) so the seller can edit it.
* Key entry: masked fields, a paste button, instant format validation, and a Test connection button that checks the connection, reads the account, confirms the account number and base currency, and where the broker exposes it, confirms withdrawals are off. Every failure maps to a specific, plain-language fix ("The broker says this key can't read orders. Open the key's permissions and turn on 'Read orders'.").
* India: show the static-IP step and the daily-login step with the customer's own IP address, and explain Algo-ID in one sentence.
* Finish with the Live Preflight shown as a friendly checklist, not a log. Failures link straight to the fix.
* Offer "Practice with fake money first" next to "Go live", with one honest line on the difference. Going live still needs the typed acknowledgment from SPEC §1.1.

### 4.3 Activity: "What happened"

A chronological feed that turns every journal event into one plain sentence plus an optional "Why?" expansion. See Phase 5.

### 4.4 Ask

A chat panel (also reachable from any screen via the Ask button, pre-filled with the context of what you were looking at). Suggested questions change by screen ("Why was this order rejected?", "What does 'drawdown' mean?", "What happens if my internet drops?").

### 4.5 Learn

* Short lessons (about two minutes each) on: what the bot does, risk per trade, stop-losses, position size, drawdown, margin, paper versus live, what a risk profile changes, what the kill switch does, why orders get rejected.
* Each lesson has a small interactive demo that uses the customer's own settings, for example a slider that shows what "0.5% risk per trade" means in their own currency for their own account value, or a picture of a stop-loss on a sample trade clearly labelled "Example, not a prediction."
* A glossary page, searchable, and the same definitions power the Term tooltips everywhere.
* Lessons are data files, so the seller can add or edit them. Lesson text is reviewed against the copy check.

### 4.6 Safety and settings-lite

* Risk profile picker (Conservative, Balanced, Aggressive) with each profile explained in plain language and a before-you-choose preview ("On your account, Balanced risks about X per trade and pauses for the day after losing about Y"), clearly marked as limits and not predictions.
* Pause, Resume, Freeze, Flatten, each with a ConfirmSheet that says exactly what will happen.
* Notification preferences, theme, language, and the Privacy default.
* Anything not exposed in Easy Mode is reachable by switching to Standard.

Commit after each screen.

## Phase 5 — The explain layer (event catalog and AI guide)

### 5.1 Deterministic explainers first

* Build an event catalog: every journal event type (signal, risk approval, each of the 14 rejection reasons, order submitted, partial fill, fill, stop hit, breaker tripped, reconciliation mismatch, token expired, kill switch used, ramp-up active, mode switched, strategy version changed, and so on) maps to a template with: a one-sentence summary, a "why this happened" paragraph, and a "what you can do" line.
* Templates are filled from structured fields only (amounts in the customer's currency, the limit that fired, the instrument name), never by string-guessing. A missing field shows a safe fallback, never a blank or a wrong number.
* Unit-test every template with real sample events. A test fails if any event type in the journal schema has no template.

### 5.2 The AI guide

* Model routing from SPEC §12: Haiku for explanations and chat, Sonnet for longer "walk me through today" summaries. Model names come from config; the customer's own API key is used.
* The AI receives: the event's structured data, the matching template, the relevant glossary entries and the customer's current profile, and nothing else. No keys, no passwords, no full account numbers.
* It can: rephrase an explanation at the level the customer asks for ("explain like I'm new"), answer follow-ups about their own activity, give the daily and weekly recap, and point to the lesson that covers a topic.
* It can't: place or change anything, predict markets, recommend trades, or quote a number that wasn't provided.
* Every AI reply shows a small "based on:" line linking to the events or settings it used, and a "This is an explanation, not investment advice" footer on first use per session.
* A per-day token budget with graceful fallback (the template alone), and a visible "AI is off, showing the standard explanation" note, not an error.

### 5.3 Tests

* AI off, no key, timeout, malformed output: Easy Mode still fully works.
* Injection fixtures inside broker error strings and instrument names cause no action and don't change the AI's behavior.
* A "hallucinated number" test: if the AI reply contains a figure not in the input data, the UI replaces the reply with the template.
* "Should I buy X?" gets the refusal-and-redirect, in every supported language.
* Secrets canary: nothing secret reaches a prompt.

Commit `feat(ai): explain layer`.

## Phase 6 — Delight, used sparingly

1. One signature moment: the Gate. A live "Watch the gate" view (the order path from the brochure) animates each real order decision: signals approach the amber gate, approved orders pass through with a soft chime-free glide, rejected orders stop with their reason attached in plain words. It's the same data as the Activity feed, shown as a picture, and it is both the most educational and the most beautiful screen. Everything else stays quiet.
2. The guide character. A small original mascot (an arch-shaped amber body with a navy visor face, simple limbs, expressive eyes; make it original and keep it consistent) delivers GuideBubble messages in Easy Mode: setup tips, lesson intros, "here's what just happened". It blinks and reacts, but never blocks the screen, never speaks over a warning, and can be hidden in settings. In Standard and Pro it's gone by default.
3. Setup milestones get a short, tasteful acknowledgment (a small animation and a friendly line). Never trading results.
4. Micro-interactions that answer an action: buttons that confirm, toggles that settle, sheets that slide, numbers that update with a gentle change. No scroll-triggered fade-ins on every section, no hover animations on every card.
5. Optional sound is off by default, with one setting to turn on two or three quiet effects (connection made, order filled, warning).
6. All motion respects `prefers-reduced-motion` and has a static equivalent.

Commit `feat(ui): the gate and delight`.

## Phase 7 — Languages, accessibility and performance

1. i18n: extract every UI string into message files. English is complete. Build for right-to-left layouts from the start (logical CSS properties) and ship Arabic and Hindi as drafts marked "needs native review". Never present machine-translated risk or legal text as final. Numbers, currencies and dates use the customer's locale, and base-currency display works for AED, INR, USD and others.
2. Accessibility: WCAG 2.2 AA contrast in both themes, full keyboard use, screen-reader labels for every control and chart (charts get a text summary), focus management in sheets, no information carried by color alone (status also has an icon and a word).
3. Performance: target a fast first load on a mid-range laptop and a mid-range phone; lazy-load the Pro screens; no layout shift; fonts bundled and subset. Record the numbers in `UI_AUDIT.md`.
4. Offline and failure states: if the connection to the bot drops, the UI says so plainly and shows the last known state with a timestamp, never stale numbers presented as live.

Commit `feat(ui): i18n, a11y, performance`.

## Phase 8 — Verify, report, stop

1. Automated tests (Playwright and an accessibility checker):
   * The full Easy Mode flow with a mocked broker: pick broker → enter key → test connection → preflight → choose profile → paper trade → read the Activity feed → ask a question.
   * Every broker's connect flow renders and validates, with at least one failure case each.
   * Kill switch reachable and working from every screen in all three modes, at 390 px and 1440 px.
   * A mode switch never changes a limit.
   * AI-off test of the whole Easy Mode.
   * Reduced-motion run, keyboard-only run, and screen-reader label checks.
   * Visual snapshots at 390, 768 and 1440 px, light and dark, LTR and RTL.
   * The copy check over every UI string, lesson and static explanation.
2. Review screenshots yourself. Open every screen at phone and desktop width and fix anything cramped, clipped, low-contrast, misaligned or inconsistent before reporting. Say honestly which checks you could run and which you couldn't (for example, real screen-reader testing, real devices, and real broker keys).
3. Write `UI_REPORT.md`: what was built, screenshots of the key screens, test results, performance and accessibility numbers, what's marked "needs native review" or blocked, and remaining risks.
4. Update `HANDOFF.md` and commit `chore: task 8 complete`.
5. Stop. Tell the user what's done in a few lines and name anything that needs their decision (language review, the guide character, the final brand name).

## Done when

* [ ] Design tokens, component library and `/design` gallery exist and every component has all its states
* [ ] Easy, Standard and Pro modes work; a mode switch never changes a limit; the kill switch is one tap from every screen
* [ ] The guided broker-connect flow exists for every broker in the code, with plain-language fixes for each failure
* [ ] Every journal event type has a tested plain-language explanation, and Easy Mode works fully with the AI off
* [ ] The AI guide can't act, advise or invent numbers, and the injection, hallucination and secrets tests pass
* [ ] Learn lessons with live-settings demos, a glossary and Term tooltips are in place
* [ ] No gamified P&L, engagement mechanics or return claims anywhere (copy check passes)
* [ ] Accessibility, RTL, reduced-motion and performance checks pass or are honestly reported
* [ ] `UI_REPORT.md` and `HANDOFF.md` are written, including what still needs a human
