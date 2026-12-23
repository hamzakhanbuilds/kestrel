# Kestrel design system (Task 8)

The interface of a product people trade real money with. It should feel **calm, exact and warm**: a well-made instrument, not a
casino and not a cockpit. Boldness is spent in one place, **the Gate** (Phase 6); everything else is quiet.

> Owner decision (2026-10-19, DECISIONS 101): keep the Kestrel identity already used on the launch film, the guide, the app icon and the
> dashboard (ink, russet, ember, cream; the wing mark) and the fluffy kestrel-chick mascot. The Task 8 brief's navy/amber palette and
> amber-arch character are **not** used. The brief's "amber gate" device becomes the **ember gate**.

## 1. Principles

1. **Same tone for gains and losses.** Money figures use the normal text colour. Direction is a sign, a small arrow and a word
   ("up 12.40", "down 3.29"); never green/red numerals, never large red alarms. Colour is reserved for *system status*.
2. **Status is never colour alone.** Every status has an icon and a word (`● Running`, `❚❚ Paused`, `■ Stopped for today`).
3. **Plain words first, numbers second, jargon last.** Any unavoidable term is a `Term` that explains itself.
4. **The mode is always visible.** A full-width strip under the top bar: blue "PAPER · practice money" or red "LIVE · real money". In LIVE the
   whole top bar also turns red (§1.3 of SPEC: "large, coloured mode banner at all times").
5. **The kill switch is never more than one tap away**, in every mode and at every width.
6. **Quiet by default.** No scroll-in animations, no hover lifts on cards, no counters that tick up. Motion only answers an action.

## 2. Colour tokens

Defined once in `bot/interfaces/static/tokens.css`. No other file may contain a hex colour (a test enforces it). Light is the default;
dark is designed separately (warm ink surfaces, cream text, lifted accents), not inverted. `data-theme="light|dark"` on `<html>` overrides
the system setting; without it the system setting wins.

| Token | Light | Dark | Use |
|---|---|---|---|
| `--c-bg` | `#F4EFE7` warm paper | `#0D1922` deep ink | page |
| `--c-surface` | `#FFFFFF` | `#13232E` | cards |
| `--c-surface-2` | `#FAF6F0` | `#1A2E3B` | inputs, nested rows |
| `--c-line` | `#E2D8CA` | `#26394A` | hairlines |
| `--c-text` | `#14202A` | `#ECE5D9` | body text, all money figures |
| `--c-muted` | `#56636E` | `#9AABB8` | labels, secondary text |
| `--c-accent-text` | `#9A4A1C` russet | `#EFA772` | links, the guide's voice, focus |
| `--c-accent` | `#B85A2A` russet | `#D9824C` | primary button fill |
| `--c-on-accent` | `#FFFFFF` | `#10202B` | text on primary |
| `--c-ember` | `#DB8448` | `#DB8448` | the Gate, the logo's eye; decoration only, never text |
| `--c-ink` / `--c-ink-2` | `#10202B` / `#1B3242` | same | top bar, hero surfaces |
| `--c-on-ink` / `--c-on-ink-muted` | `#F4EDE3` / `#9DB1C1` | same | text on ink |
| `--c-paper` | `#285A88` | `#86B6E6` | PAPER mode strip and badge |
| `--c-on-paper` | `#FFFFFF` | `#10202B` | text on the PAPER strip |
| `--c-live` | `#B3261E` | `#C8372D` | LIVE strip, Flatten, danger fills |
| `--c-live-text` | `#B3261E` | `#F08A80` | danger text |
| `--c-ok` | `#1F7346` | `#6FCF97` | status "running / passed" (icon + word) |
| `--c-warn` | `#8A5300` | `#E7B062` | status "needs attention" text |
| `--c-freeze` | `#E9A35C` | `#E9A35C` | Freeze button fill (ink text) |

**Measured contrast** (WCAG 2.2, `tests/interfaces/test_design_tokens.py` re-measures every pair on each run):
text on bg 14.5 / 14.2; muted on bg 5.4 / 7.5; accent text on bg 5.4 / 8.9; status colours on surfaces ≥ 5.1 light, ≥ 5.9 dark;
white on live 6.5 / 5.2; ink on freeze 7.8; white on paper 7.2, ink on dark paper 7.8; on-ink text 14.3, on-ink muted 7.5.
Everything clears AA (4.5:1 for text). The one failure found while choosing (red text on dark bg, 3.4:1) is why `--c-live-text` exists.

## 3. Type

System faces for now: `--font-display` and `--font-text` are Avenir Next where it exists (macOS, iOS), then the platform UI face
(`system-ui`, Segoe UI, Roboto). `--font-voice` (Georgia italic) is used only for the tagline and the guide's first line.
`--font-mono` for code and IDs. **Bundling a font** (the brief asks for local, subset files) needs a download the owner hasn't
approved yet; the tokens make it a one-line change (DESIGN §9).

| Token | Size | Line | Use |
|---|---|---|---|
| `--t-xs` | 0.75 rem | 1.4 | captions, table headers (uppercase, tracked) |
| `--t-s` | 0.875 rem | 1.45 | secondary text, buttons' sub-labels |
| `--t-m` | 1 rem (16 px) | 1.5 | body |
| `--t-l` | 1.25 rem | 1.35 | card titles in Easy mode |
| `--t-xl` | 1.75 rem | 1.2 | key figures |
| `--t-2xl` | 2.5 rem | 1.1 | the one hero figure (account value) |

Weights: 400 text, 600 labels and buttons, 700 figures and the wordmark. Figures use `font-variant-numeric: tabular-nums`.

## 4. Space, radius, elevation, touch

* Spacing on a 4 px grid: `--s-1` 4, `--s-2` 8, `--s-3` 12, `--s-4` 16, `--s-5` 24, `--s-6` 32, `--s-7` 48, `--s-8` 64 px.
* Radius: `--r-s` 8 (inputs, chips), `--r-m` 12 (buttons, rows), `--r-l` 18 (cards), `--r-pill`.
* Elevation: `--e-1` (cards: a hairline plus a soft 8 px shadow), `--e-2` (sheets, toasts), `--e-3` (the kill-switch sheet). Dark mode uses
  deeper, tighter shadows plus a lighter border instead of a glow.
* `--target`: 44 px minimum for every control.

## 5. Motion

| Token | Value | Use |
|---|---|---|
| `--m-fast` | 120 ms | press feedback, toggles |
| `--m-base` | 200 ms | sheets, tabs, number changes |
| `--m-slow` | 320 ms | page-level transitions |
| `--m-gate` | 900 ms | an order travelling through the Gate |
| `--ease-out` | `cubic-bezier(.2,.7,.2,1)` | most things |
| `--ease-settle` | `cubic-bezier(.3,1.35,.5,1)` | toggles settling, the guide's small reactions |

`prefers-reduced-motion: reduce` sets every duration to 0 and replaces the Gate animation with a static before/after picture.

## 6. Iconography

Line icons on a 24 px grid, 1.75 px stroke, round caps and joins, `currentColor`, drawn inline in the page (no icon font, no external
files). One meaning per icon, used everywhere: ● running, ❚❚ paused, ■ stopped, ▲/▼ direction, ⚠ needs attention, ⏻ kill switch,
? Term. No decorative icons, no candlesticks, brains, rockets or circuitry.

## 7. Layout concept per mode

**Easy** — for a first-time trader. One column (max 640 px, centred on desktop), four screens and an Ask button:
**Home, Activity, Glossary, Safety**. Phone: bottom bar with the four screens; the kill switch is a pull-up sheet from a handle that's
always on screen. Desktop: the same column with a slim left rail, kill switch in the top bar.

**Standard** — today's dashboard, re-skinned: a 2-column grid of cards, sections in a left rail on desktop and in the bottom bar on
phones. Every Easy screen's "See the details" link lands on the matching Standard section.

**Pro** — dense: 12-column grid, compact table rows (36 px rows, 44 px hit areas kept via padding on the row action), the full journal,
parameters, backtests and the promotion pipeline. Loaded only when Pro is chosen.

Every mode: the top bar holds the wordmark, the mode strip, broker connection pills, Privacy, Ask and the kill switch.

### Easy Home (phone, 390 px)

```
┌──────────────────────────────────────┐
│ ⟟ KESTREL          ◐  ?Ask   ⏻ Stop  │  top bar (ink)
│ PAPER · practice money               │  mode strip (blue) / LIVE · real money (red)
├──────────────────────────────────────┤
│ ● Everything is running normally     │  StatusCard
│   Checked 12 s ago        [Pause]    │
├──────────────────────────────────────┤
│ Account value        ◉ hide          │  PrivacyMask toggle
│ 24,992.17 USDT                       │
│ Today   down 3.29  ?    Open  3  ?   │  ≤ 3 numbers, each a Term
├──────────────────────────────────────┤
│ What I've been doing                 │
│ · 10:41 Bought 0.05 BTC. Stop set at │
│   61,610.                    Why? ›  │
│ · 10:39 Didn't buy ETH: the price    │
│   moved too far from the plan. Why? ›│
│ · …                    See all ›     │
├──────────────────────────────────────┤
│ Safety                               │
│ Balanced: about 0.5% of your account │
│ at risk on each trade.               │
│ Today's loss limit  ▓▓░░░░░ 32%      │
├──────────────────────────────────────┤
│ Set-up  ✓ broker ✓ check ○ practice  │  until all done
├──────────────────────────────────────┤
│ (kestrel)  "Here's what just         │  GuideBubble (hideable)
│            happened…"                │
├──────────────────────────────────────┤
│  ⌂ Home   ≡ Activity   ✎ Glossary ⛨ Safety │ bottom bar
│              ─── ⏻ pull up ───       │  kill-switch handle
└──────────────────────────────────────┘
```

### Easy Activity

```
┌──────────────────────────────────────┐
│ What happened            Today ▾     │
│ [All] [Trades] [Safety] [System]     │  Tabs (filters, not new screens)
├──────────────────────────────────────┤
│ 10:41  ● Bought 0.05 BTC at 64,189.  │
│        A protective stop is at       │
│        61,610.                       │
│        Why? ▾                        │
│        ┌──────────────────────────┐  │
│        │ The trend strategy saw…  │  │  template, AI-enriched if on
│        │ What you can do: nothing │  │
│        │ is needed.               │  │
│        │ based on: event #4812    │  │
│        └──────────────────────────┘  │
│ 10:39  ■ Didn't buy ETH.             │
│        The order was stopped at the  │
│        gate: price moved too far     │
│        from the plan (fat-finger).   │
│        Why? ›                        │
│ 09:30  ⚠ Broker login expires today  │
│        [Log in again]                │
├──────────────────────────────────────┤
│ ⟟ Watch the gate ›                   │  the signature view
└──────────────────────────────────────┘
```

## 8. Review against the brief: does anything read like every trading app?

| Looked default | Changed to |
|---|---|
| Dark navy page with green/red P&L numerals (the current re-skin) | Warm paper light theme as the default; money in the text colour with "up/down" words; colour only for status |
| Bold red alert list | Grouped alerts ("refused 12 times since 10:40") in the normal text colour with a status icon; red only for things that stop trading |
| Mode shown as a small pill | Full-width mode strip, plus a red top bar in LIVE |
| A big equity line chart as the hero | The hero is a sentence (the StatusCard); the chart lives in Standard, labelled, with a text summary |
| Gauges for everything | One meter in Easy (today's loss limit used); the rest in Standard |
| Generic "AI assistant" sparkle icon | The guide speaks as the kestrel chick, in plain text, with "based on:" sources; no sparkles or glowing brain |

Boldness is spent once: the **Gate**, an ember bar that every order meets, animated from real decisions. Nothing else moves unless
the customer did something.

## 9. Open items for the owner

* **Fonts:** approve downloading an open-licence face (for example Inter, with a wide display cut such as Archivo, both SIL OFL) to
  bundle and subset locally. Until then: system faces.
* **Native-language review** for Arabic and Hindi drafts (Phase 7).
