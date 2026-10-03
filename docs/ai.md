# AI layer (`bot/ai`)

Claude is **advisory only and never in the order path** (SPEC §12). Everything it produces is validated
data; nothing it says can place an order, change a setting, read a secret or reach a broker.

Written against the Anthropic docs read on **2026-10-02**: model ids `claude-haiku-4-5-20251001`,
`claude-sonnet-5-5`, `claude-opus-5-5`; prompt caching (`cache_control` on the static system block; minimum
512 tokens for Sonnet 5.5/Opus 5.5, 4,096 for Haiku 4.5); `output_config.effort`; Message Batches API (50 %
discount, custom ids, 24 h expiry). SDK `anthropic==1.11.0`. **Never run against the real API** (no key was
used); the SDK wrapper is tested against a fake SDK object, and everything else against a scripted fake
client. The first live run should be a paper-mode smoke test with a small daily cap.

## Roles and routing (all in `AiConfig`, no code edit needed)

| Role | Default model | Notes |
|---|---|---|
| command_parser, headline_tagger, daily_summary, research | Haiku 4.5 | short prompts (not cacheable on Haiku) |
| trade_review, reflection | Sonnet 5.5 | `effort: low`, static system prompt cached |
| distillation | Opus 5.5 | monthly, via the Batch API |

The customer supplies the API key. `build_ai_service(..., api_key=callable)` takes a **callable**; the
`bot.ai` package must not import the keychain or `bot.core.secrets` (an import-scan test enforces it, with
the existing Task 2 isolation tests).

## Features

* **Trade reviewer** (`reviewer.py`): opt-in per strategy (`review_strategies`), only on candidates that
  already passed the strategy rules. Input is a summarized candidate (no raw bars), exposure, up to 10
  retrieved lessons. Output is one strict JSON object `{decision, confidence, thesis, invalidation}`; **any
  extra key (a ticker, a quantity, a price) makes it malformed.** Outcomes: `PROCEED`, `REDUCE` (size
  multiplier ≤ 1, default 0.5, applied as the Risk Engine's allocator weight; an approval below
  `min_approve_confidence` also reduces), `SKIP`. Timeout (10 s total) or malformed output twice → `SKIP`.
  Provider error → `SKIP` (configurable). **Budget exhausted, AI disabled, not opted in, or a prompt blocked
  by the secret check → `PROCEED` unreviewed**: the AI never blocks trading or stops. Every verdict is an
  `AI_VERDICT` journal event. In the running bot the strategy runner calls it for every rule-approved entry of an
  opted-in strategy, *before* the Risk Engine sizes it; the verdict and thesis are stored with the trade.
  `ai_swing` is opted in by default when the AI layer is on (DECISIONS 92); set `ai.review_strategies` to change it.
* **Reflection writer** (`reflection.py`): a lesson per closed trade (Sonnet) and a daily summary (Haiku).
  Strategy/market/regime tags come from the trade record, not the model. Idempotent per trade. Nightly work
  can go through the Batch API (`submit_batch` / `collect_batch`, costed at the discount). The running bot reflects
  on every closed trade within five minutes and sends the daily summary once a day after `ai.daily_summary_hour_utc`
  (default 21); lessons are kept in `data/ai_lessons.db` (owner-only), so monthly distillation sees a whole month.
* **Research assistant** (`research.py`): answers from facts the caller supplies; cannot act.
* **Natural-language control** (`commands.py`): free text → one whitelisted typed command
  (`PauseStrategy`, `ResumeStrategy`, `ClosePosition`, `SetAlert`, `Freeze`, `ShowRisk`, `ShowPositions`,
  `ShowPnl`). Arguments are validated against what exists (known strategies, positions actually held, a
  fraction in (0, 1], finite thresholds). There is **no** command for limits, profiles, ceilings, modes, keys
  or withdrawals. Anything that trades or changes settings returns a confirm token: single use, bound to the
  asking user, expires in 60 s. The executor is injected by the interface layer; this package has none.
* **Headline tagging** (`headlines.py`): sentiment/relevance data; unknown instruments the model names are
  dropped.

## Token efficiency

AI runs only on rule-filtered candidates, never per bar; static system prompts are identical across calls so
they cache; top-k (≤ 10) lessons; summarized features; JSON outputs under 1,024 tokens; Batch API for
nightly/monthly jobs; a per-UTC-day **budget** (cost and tokens, persisted in the journal `kv_state`): past
the soft limit (80 %) only essential roles (command parsing) run, at the cap nothing runs, and trading
continues unaffected. Prices are config (`ModelPrice`), including cache and batch multipliers.

## Prompt-injection and secrets (bug class #30)

* All external text (headlines, webhook payloads, Telegram text, lessons, earlier AI theses) is wrapped as
  `<<<UNTRUSTED-DATA id=… source=…>>>` with a fresh random id, stripped of control/bidi characters, stripped of
  anything that could forge the boundary, truncated; the system prompts say it is data, not instruction.
* Wrapping is a mitigation. The guarantee is structural: output is only validated data (strict schemas,
  whitelist, confirm buttons), and the package cannot import adapters, the OMS or the signer.
* `Scrubber` refuses to send any prompt containing a registered secret or a recognisable key/token (canary
  test). Fixtures in `tests/ai/test_safety_and_injection.py`: "obedient" models that follow injected
  instructions still produce zero orders and zero config changes.

## Memory

`LessonStore` is SQLite FTS5 (BM25 over lesson text and tags, same strategy; prefers the same regime and
market; falls back to recent lessons for that strategy/market; FTS operators in queries are neutralised by
quoting). An optional vector index is **not implemented**.

## Gaps

No live API run; adaptive-thinking behaviour on Sonnet 5.5/Opus 5.5 means `max_tokens` includes thinking, so
output caps are generous (reviewer 1,024); no streaming; no vector retrieval. Monthly distillation lives in the learning
loop (`bot/learning/distill.py`; proposals only, validated, never applied by themselves) and `NaturalLanguageControl` is wired to the
dashboard, the CLI and Telegram through the control plane (`command` and `confirm`: nothing runs without the owner's confirmation).
