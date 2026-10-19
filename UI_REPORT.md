# UI_REPORT: Task 8 (Premium UI, Easy Mode and the built-in guide)

## What was built
* **Design system**: tokens (colour, type, space, motion), 20 components, a `/design` gallery, light/dark/system themes, logical CSS properties (so right-to-left works). Brand kept: ink, russet, ember, cream, wing mark; the kestrel-chick mascot. See `DESIGN.md`, `DECISIONS.md` 101-104.
* **Shell and modes**: Easy / Standard / Pro (display only; changing the mode never changes a limit), one `/api/overview` poll, the kill switch reachable from every screen, an offline state, and an empty marked slot for the Task 9 account switcher.
* **Easy Mode**: Home (status sentence, figures, Getting-started checklist, guide note, feed), Activity (plain-words feed over a deterministic event catalogue, `explain.py`), Learn (10 lessons, 35-term glossary), Safety (profile picker with preview, pause/resume, start-up check, settings), Connect a broker (17 brokers, test then confirm, keys only in the keychain/secrets file), Watch the gate, Ask Kestrel (the guide).
* **The guide**: refuses advice and commands before any AI call; glossary/FAQ/event answers need no AI; open questions and the recap use the new GUIDE and RECAP roles with validated replies; works fully with AI off.
* **Languages**: English complete; Arabic and Hindi are drafts. Locale-aware numbers and money, RTL layout for Arabic.

## Test results (this commit, 630c772)
* Interfaces + security + AI + architecture + docs + copy-check: **762 passed**. Remaining failures, all environmental and not caused by the UI: `test_modes::test_live_is_the_shipped_default...` (reads the owner's local `config.yaml`, set to paper for the demo) and `test_system_canary` (port 8443 already used by the running demo). One performance test is timing-sensitive when the machine is loaded; it passes on its own.
* ruff clean, mypy clean on `bot` (269 files).
* Accessibility: axe-core zero violations on every Easy screen, Standard, Pro, sign-in, gallery, kill sheet and Ask panel, light and dark, 390 and 1440 px. Keyboard-only pass done.
* Performance (throttled phone profile, `UI_AUDIT.md` §10): cold 26.9 KB, repeat 10.6 KB, CLS 0.033, LCP 0.84 s.
* Screenshots: `docs/ui-audit/screens/`.

## Needs your decision / not finished
1. **Arabic and Hindi need a native speaker's review.** They are machine drafts, marked on screen. Safety and risk wording (kill/confirm sheets, profile changes, broker save) deliberately exists only in English until reviewed.
2. **Translation coverage is partial.** Translated so far: sign-in, offline messages, the Gate, the language picker and the catalogue entries for Home/Activity/Safety/Ask (`msg-*.json`, 172 English messages). Most Easy-screen JavaScript still has English strings that are not yet wired to the catalogue; Standard/Pro and the lessons, glossary, broker help and explanation templates are English only. The wiring is mechanical (`t("key")`) but not done.
3. **Fonts**: system fonts are used. Bundling a typeface needs your approval to download one.
4. **Guide character and final brand name**: confirm the chick mascot and "Kestrel".
5. **Not tested**: a real screen reader, a real phone, a real broker connection, the 14-day soak (stopped at your request). Browser tests use installed Chrome over CDP, not Playwright.
6. The AI reply validator is a regex backstop; the real protection is that the guide has no way to act. Notification muting applies only when every dashboard user has switched a kind off. Critical alerts are never muted.
