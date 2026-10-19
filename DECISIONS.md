# Decisions

Reversible defaults chosen while building. Newest last within each task. Format: decision, why, and
how to reverse it.

## Task 1 - Foundation (2026-10-01)

1. **Python 3.12 via `uv`.** The machine only had 3.9 and a 3.11 *alpha*. `uv` (installed to
   `~/.local/bin`, shell profile untouched) provisions CPython 3.12.14 in the project's `.venv`.
   Dependencies are exact-pinned (`==`) in `pyproject.toml` and hashed in `uv.lock`; CI uses
   `uv sync --frozen`.
2. **`float` is banned, enforced three ways.** Models reject floats at the boundary
   (`to_decimal`), an AST check (`tools/check_no_float.py`) bans them in core/risk/oms/markets, and
   YAML/JSON are loaded with `Decimal`. The only escape hatch is a `# nofloat: allow (...)` pragma,
   permitted in `bot/core/decimals.py` alone (the guard that *rejects* floats), enforced by a test.
3. **YAML loader is not stock PyYAML.** `09:15` would be read as the integer 555 and `NO` as `False`
   by YAML 1.1. `bot/core/dataio.py` keeps those as strings and turns floats into `Decimal`.
4. **`Quote`/`Bar` carry `instrument_key` (a string), not an `Instrument` object**, because
   backtests create millions of them. `Instrument.key` (`EXCHANGE:SYMBOL`) is globally unique.
5. **Order-ID namespace:** `L-`/`P-`/`B-`/`S-` + 26-char ULID (28 chars total, fits every broker
   reference field). `OrderRequest` refuses an ID whose prefix does not match its mode.
6. **`Money` equality is structural** (USD 1 != EUR 1); ordering and arithmetic across currencies
   raise `CurrencyMismatchError`. Conversion only via `FXService`, at full precision.
7. **Safe rounding direction:** BUY prices round down, SELL prices round up; the same rule is used
   for stop triggers (a stop then fires earlier, never later). Quantity always rounds down.
8. **`RulePack.normalize` takes the `InstrumentSpec` too** (SPEC's sketch has only the request):
   tick/lot data lives on the spec, so it cannot be computed from the request alone.
9. **"Short sale" is inferred from `reduce_only`.** A SELL with `reduce_only=False` opens/increases
   a short; the OMS/Risk Engine must set `reduce_only=True` on exits. India's delivery (CNC) sell
   without `reduce_only` is therefore rejected (no overnight cash shorts).
10. **Journal.** SQLAlchemy 2 ORM + Alembic. SQLite in WAL mode with `synchronous=FULL` and
    `BEGIN IMMEDIATE` writers; PostgreSQL supported in code (advisory lock for the hash chain) but
    **not exercised here** (no server available). Decimals are stored as exact text on every
    backend. `events` is append-only (DB triggers) and hash-chained; event payload decimals are
    stored as strings. The API is synchronous; `WriteAhead.arun` runs journal writes in a worker thread.
11. **Write-ahead phases:** `intent` -> `done` | `failed` | `unknown`. Only `done`/`failed` close an
    intent; an *ambiguous* failure (timeout) leaves it unresolved so recovery queries the broker.
12. **Each database is pinned to its mode** (`meta.mode`). Opening `paper.db` as LIVE raises
    `ModeMismatchError`.
13. **Config:** `defaults -> config.yaml -> BOT__SECTION__KEY env`. Unknown keys are errors (a typo
    cannot silently leave a safety setting at its default). Secret-looking keys in `config.yaml`
    are rejected. `mode` defaults to `live`; `base_currency` defaults to `USD` (the wizard sets it).
14. **Secrets:** `Secret` masks itself everywhere and is unpicklable. Every value a provider hands
    out is registered with the redactor so logs are scrubbed even when it appears inside a larger
    string. Values shorter than 6 characters are not registered (they would mask ordinary words).
15. **Rule packs are data.** One dated YAML per pack/exchange; fees are a list of dated versions.
    No fee version for a date is an error. Files flagged `reference_baseline: true` were compiled
    from secondary sources and must be verified before sale (see `docs/rules-data-updates.md`).
16. **Exchange codes are MICs** (`XNSE`, `XBOM`, `XMCX`, `XNYS`, `XNAS`, `XCME`, `XCBO`, ...); crypto
    and forex use pseudo-venues `CRYPTO` and `FOREX`.
17. **Calendar fail-closed.** Unknown date -> `UNKNOWN` -> order rejected. `exchange_calendars` has
    no NSE or MCX calendar: NSE uses its own 2026 list; other years fall back to the BSE calendar and are
    reported *approximate*. MCX currently mirrors BSE (approximation, flagged).
18. **Early closes are handled conservatively:** sessions starting after the early close (for
    example US after-hours) are dropped rather than guessed.
19. **AMO (after-market orders) are not supported in v1**; orders outside a session are rejected.
20. **Pence quoting** (LSE) is modelled with `InstrumentSpec.price_divisor` (100), applied in
    `notional()` and fee turnover, so GBX/GBP is never confused.
21. **US regulatory fees** (SEC Section 31, FINRA TAF) are dated data. FINRA's TAF is paused
    1 Oct - 31 Dec 2026; there is deliberately no version after 2026-12-31, so fee estimates then fail
    until the file is updated.
22. **CI** runs ruff, `check_no_float`, `mypy` (strict in protected packages), pytest with an 85%
    coverage floor, and `pip-audit`. Test files have a relaxed ruff profile.

## Task 2 - Risk Engine (2026-10-01)

23. **Single chokepoint via HMAC approval tokens.** `ApprovedOrder.token` binds every order field that
    matters plus a random nonce, issue time and 30 s expiry; the key is in the OS keychain. Nonces are
    consumed atomically and persisted in the journal (`approval_nonces`, migration 0002), so a replay
    fails even after a restart. Random identifiers (client order id, decision id, nonce) are not part
    of the *decision*; decisions are deterministic given the inputs and persisted state.
24. **Limits are re-verified on every decision.** `SignedLimitsSource` re-reads the limits file and its
    signature each time; if either changed it re-checks signature, schema and ceilings. A failure never
    falls back to the previous good copy. A signed file above a seller ceiling is *invalid* (not
    silently clamped); effective limits are still `min(customer, ceiling)`.
25. **Runtime isolation guard.** Besides the import rule (AI/learning may only import
    `bot.risk.reporting`), key access and limit writes inspect the call stack and raise
    `ForbiddenCallerError` if any frame belongs to `bot.ai` or `bot.learning`.
26. **Market rules run twice inside the engine**: a provisional one-lot order before sizing (fast
    failure on tick/band/session/short rules), then the sized order. `FREEZE_QUANTITY` is not a
    rejection; the approval carries `requires_slicing` and the OMS slices. The engine does **not**
    normalise prices: signals must arrive on the tick grid (SPEC §4.2: normalisation happens before
    the Risk Engine), otherwise they are rejected.
27. **Entries only in the continuous session**, outside the first/last 5 minutes. Auctions, pre-open and
    extended hours are exit-only (conservative default).
28. **Unknown data is treated conservatively, not optimistically**: unknown volatility percentile
    applies the volatility breaker (×0.5); unknown correlation counts as correlated; an unknown sector
    makes the instrument its own cluster (the per-instrument cap then binds); no ATR, ADV, quote,
    freshness verdict, clock check or event calendar → reject. A market without fee data uses a 1 %
    fee buffer in the cash check.
29. **Leverage vs gross exposure.** Gross = Σ|notional| / equity over the whole book; leverage = the same
    sum over margin-financed exposure only (non-cash products, futures/CFD/FX and *short* options; a
    bought option paid in full is cash). With the SPEC defaults gross < leverage, so the gross check
    binds first; the leverage check matters when a customer raises gross above leverage.
30. **Exits** skip breaker halts and entry-only checks but not the kill switch (FROZEN blocks everything
    except kill-switch flatten orders), reconciliation flags or broker heartbeats. A limit exit needs a
    fresh reference price; a market exit does not.
31. **Kill-switch flatten bypasses the limits file**: broken or tampered limits must never prevent
    closing positions. Flatten orders are only approved while the switch is FLATTENING and still pass
    market-rule validation and the "never increases exposure" check. Where the session refuses market
    orders, the fallback is a limit at the band edge (else ±2 % through the reference price).
32. **Ramp-up counts days with at least one approved LIVE order** (account-wide and per strategy
    version). Disabling needs `ramp_up_enabled: false` *and* a recorded acknowledgment; a license can
    forbid it.
33. **Breaker day/week boundaries** use the context's `trading_day` (the customer's trading date) and
    ISO weeks. Thresholds trip at `loss >= limit`. The drawdown re-arm resets the high-water mark to
    current equity so the same drawdown does not immediately re-trip.
34. **Sizing arithmetic** runs at 60 digits with explicit rounding directions (loss per unit up, budget
    down, verification product up). This was tightened after a test found that a distance computed at
    the default 28 digits could round the loss down and add one unit of risk.
35. **Vertical spreads only** for options (`evaluate_spread`); naked short options are always rejected.
    Spreads are sized by maximum loss; exposure/correlation checks are not applied to spreads (their
    loss is bounded by the risk-per-trade budget).

## Task 3 (execution, brokers, backtest, strategies)

36. **Adapter deviations from the SPEC interface.** `order_status` returns a `BrokerOrder` (the broker's
    view, including `client_ref`, raw status and reject reason) rather than the internal `Order`; the OMS
    maps it. `history` returns `list[Bar]`. Every adapter exposes `client_ref(client_order_id)` because
    brokers limit the tag length (Kite: 20 characters); the OMS stores the mapping in the journal.
37. **Error taxonomy decides retry safety.** `TransientError` = nothing was sent (safe to retry);
    `AmbiguousError` = the broker may have processed it (query `order_status` first, never blind-retry);
    `OrderRejectedError`, `RateLimitError`, `AuthError`, `NotSupportedError`. Any timeout or 5xx on a
    mutating call is Ambiguous.
38. **Kite has no sandbox**; its PAPER mode is the in-process `PaperBroker`. Kite does not de-duplicate
    orders, so the adapter asks `order_status` (by tag) before it POSTs.
39. **Brokers are tested against stateful fakes** of their APIs plus a shared contract suite; the real
    paper/sandbox providers (Alpaca paper, IBKR paper) are in the same suite and skip without credentials.
    No adapter has been run against a live broker; this is stated in each `docs/brokers/*.md`.
40. **Backtest execution model**: signal at a bar's close, execution at the *next* bar's open; stops and
    targets live as OCO orders sized to the filled quantity; gaps through a stop fill at the open;
    fills are rounded to the tick against the trader; slippage is measured against the bar open (the
    trigger for stops); volume participation is capped and partial fills continue on later bars.
    Exit/stop/target orders are reduce-only: if another order already closed the position they are
    cancelled, never allowed to open the opposite side (a bug the strategy tests found).
41. **Fees in the past.** Rule-pack fee schedules are point-in-time and only cover the current date.
    For earlier dates the backtester charges a flat `fallback_fee_bps` (1 bp) and lists the count of
    approximated fills in the result and report.
42. **Strategies must work inside the Risk Engine's limits.** With Balanced limits (0.5 % risk, 15 %
    per-instrument cap) any stop tighter than about 3.4 % of price is *rejected*, not size-capped,
    and stops wider than 5 x ATR are rejected. Strategies therefore use `bounded_stop_distance`
    (percentage floor, 4.8 x ATR ceiling) and skip instruments too quiet to satisfy both. **Open
    question for the owner:** should the sizer clamp quantity to the per-instrument cap instead of
    rejecting? That would make tight-stop strategies (opening-range breakout) usable, but it changes a
    Task 2 behaviour and its tests, so it was not done unasked.
43. **Strategy plugin rules**: signals only, always with a stop; no bar counters from `len(ctx.bars(k, n))`
    (capped at n; use `bars_since`); universes/pairs fixed at construction; the AI advisor interface is
    the only place a model plugs in and it cannot influence stops or size; an advisor failure means no
    trade. `options_spreads` is registered as `planned` and refuses to run enabled.
44. **Reports are labelled.** Every backtest report carries the data label and the no-promise disclaimer;
    the shipped strategy reports use synthetic data only, and say so. Undefined metrics print "n/a".
45. **TradingView webhook**: TradingView offers no custom headers or request signing, so two modes exist:
    HMAC (relay-signed `X-Signature` over `timestamp.body`) and passphrase-in-body (weaker; mitigated by
    timestamp, unique id, IP allowlist). Alerts become `Signal`s (stop mandatory), only for allowlisted
    symbols/strategies; they never reach a broker directly. Replays are refused by timestamp window, an
    id cache and a start-time floor.

## Task 4 Part B (AI layer)

46. **The AI never blocks trading.** Budget exhausted, AI disabled, strategy not opted in, or a prompt
    blocked by the secret check all mean "proceed unreviewed". Only an actual review that rejects, times
    out (10 s), fails at the provider (configurable), or is malformed twice skips a trade.
47. **Model output is data, validated twice.** Strict `extra=forbid` schemas (a ticker/quantity field =
    malformed), then argument validation against real state (held positions, known strategies, instrument
    master). "Reduce" is a fixed config factor (default 0.5, must be in (0, 1]) applied as the Risk
    Engine's allocator weight; the model cannot choose a size.
48. **The AI package has no key access**: the API key is an injected callable; `bot.ai` cannot import
    `bot.core.secrets`, `keyring`, brokers, the OMS or any risk module except `bot.risk.reporting`.
49. **Natural-language commands**: a fixed whitelist, no command for limits/profiles/modes/keys; confirm
    tokens are single-use, user-bound, 60 s. The executor is supplied by the interface layer.
50. **Cost model in config**: prices, cache multipliers and the batch discount are `ModelPrice` entries so
    they can change without a release; usage per UTC day is stored in the journal (`kv_state`).

## Task 3 Part A (OMS)

51. **Freeze keeps protective stops.** The kill switch's Freeze cancels every open order except reduce-only stops and
    targets (`cancel_protective_on_freeze` flips it): cancelling them would leave a frozen account with naked positions.
    Flatten cancels the stops it supersedes. SPEC §8.4 says "cancel all open orders"; this is the safer reading.
52. **Market orders only for exits and the kill switch** (SPEC §9.3): `market_entries: reject` is the default, so the live
    strategy runner must give entries a marketable limit price (`RiskEngine.marketable_limit`). The backtester still fills
    market entries (strategies emit them); parity needs the runner to convert.
53. **`KillSwitchOMS.submit` takes the adapter** (`submit(approved, adapter)`): the same instrument can be held at two
    brokers, so the adapter cannot be guessed from the order. Task 2 mocks were updated.
54. **A resend is allowed only after the broker confirmed twice that it never received the order**; an unresolvable status
    leaves the order `UNKNOWN` with the write-ahead intent open. After a crash an unsent order is rejected, not resent.
55. **OMS state lives in the journal DB** (migration 0003: `oms_orders`, `oms_positions`, `oms_protection`), written in the
    same transaction as the fill/order it belongs to. Journal calls are synchronous (SQLite); move to a worker thread for PostgreSQL.
56. **Exits can be refused by the Risk Engine during a reconciliation mismatch or a missing heartbeat** (Task 2 #30). The OMS
    alerts CRITICAL; native stops at the broker still work; the stop-manager watchdog beats its own heartbeat before it
    flattens. Revisit whether protective exits should bypass those two checks.
57. **Sessions**: MIS exit buffer 10 min before the broker square-off; expiry close 1 day (index) / 2 days (India stock F&O,
    physical settlement) before expiry; session expiry alerts at 1 h and 15 min then blocks entries (not exits/stops); a
    scheduled broker restart pauses entries and is not a reconciliation mismatch.

## Task 5 Part B (licensing)
58. **Offline-signed licenses, no license server.** Ed25519 keys, claims verified before parsing; machine binding by hashed OS id;
    transfers and revocations are seller-issued signed artifacts (a server can be added later without changing the format).
59. **Expiry never abandons positions.** Expired/invalid/revoked/wrong-machine/clock-rollback freeze *new entries only* (OMS
    `entry_gate`); stops, exits and flatten keep working. Grace period after expiry defaults to 14 days.
60. **PAPER needs no license, LIVE does** (evaluation without a key; a build with no embedded public key trusts nothing in LIVE).

## Task 3 Part B (broker adapters, second batch)
61. **Account selection never guesses.** Schwab, Saxo and Tradovate refuse to connect when several accounts are linked and none is
    named; cTrader and MT5 refuse hedging accounts (a closing order would open an opposite position) unless netting is confirmed.
62. **No client order id => write-ahead state file** (Kotak Neo, Schwab): record before send; match the broker's order list on
    instrument/side/quantity/type/price/time; exactly one match only; anything else is AMBIGUOUS and leaves the order UNKNOWN.
63. **Marketable limits on MT5** become a market deal whose `deviation` stops at the limit price (MT5 rejects non-passive limits).
64. **Breeze** has no market orders and 5,000 calls/day: reads stop 300 calls early, order actions keep a reserve.
65. **Drafts are labelled.** Adapters written from unreadable docs (Fyers, Saxo, Schwab) say so in code and docs; verify with tiny live orders.

## Task 4 (modes, wizard, learning loop, interfaces, runtime) — written in Task 6
66. **LIVE is the default; PAPER is chosen, persisted in `<data_dir>/mode.json`.** An unreadable or tampered file stops everything (no silent
    fall-back to either mode). Only LIVE and PAPER are operating modes; SHADOW and BACKTEST run beside them. Switching needs stopped
    trading, flattened or confirmed positions, a single-use 2FA code, and is journaled *before* it is saved.
67. **The wizard's preflight runs before the risk profile is chosen**, yet the preflight verifies signed limits, so `bot setup` first saves
    the signed Balanced limits and replaces them when the customer chooses. Set-up cannot probe the dashboard/Telegram kill-switch channels
    (nothing is running yet): they are mandatory at every real LIVE start, where `TradingApp.preflight_inputs` supplies them.
68. **LIVE start needs the dashboard and Telegram enabled** (the kill switch must be reachable from both, Task 4 A.2); a LIVE install without
    them fails the preflight by design.
69. **Learning loop authority.** It reads the journal and writes only under `learning.*`; it proposes candidates and advances them at most to
    `awaiting_approval`; it never calls `PromotionPipeline.approve` (a test scans for it) and its only output the Risk Engine consumes is a
    size multiplier in (0, 1]. Its single autonomous action on a live strategy is *demotion* to the last good version (risk-reducing,
    alerted, reversible).
70. **Selection never looks at the held-out window.** The optimiser scores parameter *neighbourhoods* in-sample, gates the winner with the Deflated
    Sharpe Ratio and PBO (CSCV), and only then spends the out-of-sample window once on the winner and the incumbent. Out-of-sample share >= 30 %.
71. **Distillation proposals are validated, not trusted**: only existing parameters inside their declared range; anything that touches risk
    limits, stops, ceilings, the kill switch or approvals (by parameter name *or* by text) is discarded.
72. **One control plane, four doors.** The dashboard, the CLI (through a private Unix socket), Telegram and the hotkey all call
    `ControlPlane`; `PARITY` lists every operation with its dashboard route and CLI command and a test fails if one is missing. Loosening
    operations need a fresh single-use TOTP code in the request; freeze and flatten never do (they only make the account safer).
73. **The hotkey freezes, it does not flatten** (opt-in only); the control socket accepts only the same OS user and only the sources `cli` / `hotkey`.
74. **Entries are marketable limit orders.** The OMS refuses market entries; the runner prices a market signal at the touch plus a small buffer
    (default 10 bp) on the tick grid in the aggressive direction, and rejects (fail closed) when there is no quote.
75. **Repricing excludes the order being replaced** from the pending book, otherwise the Risk Engine counts it as a duplicate. The chase delay
    (20 s) is longer than the duplicate-order window (10 s) by design.
76. **Supervised tasks.** Every background loop crashes loudly (CRITICAL alert), restarts with backoff, and is given up on after repeated crashes,
    which silences its heartbeat and blocks new orders (fail closed). Shutdown never closes positions.
77. **Compliance blocks entries, never exits** (Task 5 A): a missing Algo-ID, an order-rate breach or a restricted market refuses a new position; closing
    one is always allowed. The India order-rate cap is written into the *signed* limits so the Risk Engine enforces it, and the gate counts again.
78. **Secrets live in the keychain on a desktop and in owner-only files in a container** (`secrets.backends`, `bot/runtime/stores.py`). A key file that others can
    read is refused; nothing secret is ever in `config.yaml`, an environment variable or an image layer.
79. **Releases are signed text with their own domain tag** (`BRL1`): the same seller key as licenses, but a release signature can never pass as a license or the reverse.
    The signature is checked before the payload is parsed; staging verifies size and hash; an update never goes backwards; a rollback is consumed once and
    marks the bad version; nothing applies while LIVE positions are open unless a person confirms (and never automatically).
80. **Telemetry is opt-in and allow-listed** (`bot/telemetry.py`): off unless `telemetry.enabled` *and* an https endpoint are set; the payload has a fixed list of fields
    (version, platform, adapter names, alert *codes* with counts, crash signature hashes) whose values must match strict patterns; `bot telemetry preview` shows it.
81. **PDF and monthly reports read the journal only** and state no percentage return: the account's balance at the start of a month is not recorded, and a guessed
    denominator would be a made-up number.
82. **The seller's track record** is built from closed trades in the seller's own journal after the hash chain verifies; every trade is in `trades.csv` with a digest;
    there is no win-rate or annualised headline.
83. **The soak harness runs the real composition root in-process** with four paper adapters on 24-hour instruments and judges the run by a robust trend test
    (Theil-Sen plus Mann-Kendall, after a warm-up), zero unprotected positions, zero unreconciled state beyond a grace period, and a final book-versus-broker check;
    a run with no trades cannot pass. The full 14 days is the seller's to run.
84. **Order numbers on the wire are exact or refused** (`bot/brokers/wire.py`): a Decimal that a float cannot hold is a definite rejection before anything is sent.
85. **Broker timestamps must carry a zone** (`bot/brokers/timeparse.py`): a naive time is refused rather than read as the machine's local time.
86. **A trade's expected entry price is the touch** (ask for a buy, bid for a sell) when the order goes out, stored with the order and the position (migration 0004);
    slippage is measured against it. An entry with no quote has no expected price rather than a guess.
87. **The price-band clamp belongs where the price is made** (`StrategyRunner._priced`), before the Risk Engine decides and only toward a less aggressive price; the
    order system never edits an approved order, because that would invalidate the signed approval.
88. **Protection is re-entrancy safe and always sized to the position now.** `sync` runs one pass per instrument at a time (a nested request marks it dirty and the running
    pass goes round again); a failed modify triggers a catch-up of fills before any replacement; at most one live stop and one live target exist per instrument; protection
    that outlives its position is cancelled at start-up and in every cycle.
89. **Logging is configured by the composition root** (`build_app`): JSON lines, structured events and plain records scrubbed of credentials, rotation and retention as
    configured, files under `<data_dir>/logs`; HTTP client loggers pinned to WARNING because their INFO lines carry URLs (and Telegram's carries the token).
90. **Alerts and Telegram text are scrubbed where they are stored or sent** (`MemoryAlertSink.emit`, `TelegramBot.say`), not only where a notification is composed.

## Task 7 (SPEC.md is the master specification)

91. **The dashboard front end stays dependency-free JavaScript** (no React or HTMX build). SPEC §3 lists React or HTMX as a stack *default*; a static page
    served by FastAPI with a strict content-security policy and no build toolchain is easier to ship, audit and pin. Reversible.
92. **The Claude trade reviewer is opt-in per strategy** (`strategies[].ai_review: true`); `ai_swing` turns it on by default when the AI layer is enabled
    (SPEC §6.8, §12.1). A timeout, a malformed answer twice, an exhausted budget or a disabled AI layer skips the *trade*, never the Risk Engine.
93. **A protective exit that only reduces a position passes the circuit breaker's cool-off** (SPEC priority 1 and §8.3 "every position has a live protective
    stop"); it is still refused while the adapter is flagged by a reconciliation mismatch, because the true quantity is then unknown. Replaces the part of Task 2
    decision 30 that held synthetic stops during the cool-off. In the same spirit an "unreachable" reconciliation flag (we could not compare, the books are not known
    to differ) and a silent market-data feed (a market exit needs no price) no longer hold exits; an authentication block does.
94. **The event calendar is data with an end date, and an ended calendar fails closed.** The bot ships a calendar compiled from the
    publishers' schedules (`tools/gen_event_calendar.py` → `bot/data/event_calendar.yaml`, `valid_until`) layered with the customer's
    `data/events.yaml`. After `valid_until` the Risk Engine refuses new entries (exits unaffected) rather than trade without a blackout
    (SPEC §8.1 "missing data → reject"); the preflight fails a LIVE start on it, and the running bot warns daily from 14 days before.
    Announcement minutes that are not fixed (Bank of Japan, RBI) are covered with a duration on the event.
95. **A strategy that is executable but live-only has the registry status `opt_in`.** Option spreads (SPEC §6.7) cannot be backtested (there is no historical
    option data), so they must never look like the `ready` strategies. `opt_in` strategies run only when the customer sets `enabled` in the configuration,
    are never offered or default-enabled by the setup wizard, and need the Aggressive risk profile (enforced by the runner: DECISIONS 100). The earlier hard refusal
    ("cannot be enabled") is replaced by this gate; the tests that asserted the refusal were rewritten to assert the new gate, not removed.
96. **A spread is two orders opened as a pair, and no single option leg is ever sent.** The long leg goes first and the short leg only after the long has filled
    completely; closing buys the short back first and keeps the long until it has. No per-leg stop exists (a stop on one leg can leave the other naked); the spread
    guard closes at half the maximum loss, half the credit, or five days before expiry. Every automatic closer (kill switch, margin monitor, session expiry,
    protection watchdog, restart recovery) treats a spread leg as part of its spread (BUG-046, 048). Limits are put on each contract's tick grid the safe way
    (buy up, sell down); a spread with no credit left after rounding is not taken.
97. **A rule that cannot be checked refuses an entry but never a reduce-only order** (BUG-047). "No instrument data / no pack / the check raised" is not the same
    as "the rule is broken": a position must stay closable, and the gap raises a CRITICAL alert. A rule that is actually broken still refuses every kind of order.
98. **A data source that cannot be verified refuses instead of guessing.** TrueData is not implemented (its API documentation is not public); FMP intraday is
    refused (the timestamp zone is unknown) and its daily path is marked unverified; provider quotes keep the vendor's own time, so a stale price looks stale.
99. **A dependency advisory with no upgrade path is mitigated in the product and listed explicitly in the audit** (BUG-049): the multidict C extension is
    replaced by its pure-Python implementation (`MULTIDICT_NO_EXTENSIONS=1`, set on import and in the Dockerfile) and `tools/security_check.py` accepts only that
    advisory, with its reason, so any other still fails the audit.
100. **Option spreads need the Aggressive profile, although the §8.2 table lets Balanced run "spreads only".** SPEC §6.7 says the strategy "requires the
    Aggressive profile and explicit opt-in"; §8.2 lists "spreads only" for Balanced and Aggressive. The stricter reading is applied, fail closed, in the runner
    before the Risk Engine is asked (`StrategyRunner._handle_spread`): any other profile, including a custom one, refuses the spread with a stated reason. The
    Risk Engine's own options policy (off for Conservative) is unchanged. If the seller wants spreads on Balanced, relax the runner check and say so here.

## Task 8 (premium UI, Easy Mode)

101. **Brand: the Kestrel identity stays; the Task 8 brief's palette and character do not.** Owner's choice (2026-10-19): ink `#10202B`,
    russet, ember, cream and the wing mark, already used on the launch film, the guide, the app icons and the dashboard, and the fluffy
    kestrel-chick mascot as the Easy Mode guide. The brief's navy `#0E2A47` / amber `#E8A317` palette, Archivo/Inter and the amber-arch
    character are not used; its "amber gate" device becomes the ember gate. See `DESIGN.md`.
102. **Gains and losses share one calm tone.** Money figures use the text colour with a sign, an arrow and a word; green and red are kept for
    system status only (Task 8 rule 10). This reverses the red/green tiles of the first Kestrel re-skin.
103. **Fonts stay system faces until a bundled open-licence face is approved.** Task 8 asks for bundled, subset fonts with no external calls;
    nothing suitable was available locally and downloading one needs the owner's approval. The font tokens make the switch one line.
104. **Colour lives only in `tokens.css`.** Every other stylesheet uses tokens; a test fails on a hex colour anywhere else and re-measures the
    contrast of every declared text/background pair in both themes.

## Task 9 (multiple broker accounts)

105. **An account is a configured connection; its `account_id` is the existing adapter-handle name.** The OMS, stop registry, risk context,
    reconciliation, heartbeats and kill switch are already keyed by that name, so every per-adapter structure becomes per-account without
    a rename. The `Account` model, registry, modes, colours, attestation, assignments and routing are added on top. Task 8 was done before
    Task 9, so the screens in Phase 6 use Task 8's components and the reserved `#account-switcher-slot`.
106. **One installation runs one mode, so LIVE and PAPER accounts never meet.** The engine, journal and adapters are already per mode
    (bug class #28): a registry refuses an account of the other mode, and a basket or ticket refuses a mix. The "separate PAPER view"
    of the brief is therefore the PAPER installation's own All accounts view.
107. **Licence tiers follow SPEC §16 where the brief differs.** Standard = one broker; Pro = several brokers; several accounts at the
    *same* broker need the multi-account (Enterprise) feature, as `LicenseManager.check_accounts` already enforced. The check now runs
    when an account is connected (before any detail is stored) as well as at start-up, and fails closed.
108. **No default account once there are several.** A strategy's signal goes to the accounts it is assigned to, narrowed by each
    account's routing tags and by whether the account's broker trades the instrument; nothing matching means nothing is sent (logged).
    With exactly one account an unassigned strategy keeps going where it is bound, so an upgraded single-broker install is unchanged.
109. **Events before accounts stay without an account.** The journal is append-only and hash-chained; the migration backfills orders
    and trades only when certain (one adapter ever) and never touches events. New events carry the account, and the hash covers it
    only when present, so old chains still verify.
110. **A new account starts its own live ramp-up; existing ones keep the installation's count.** Accounts connected through the
    dashboard are registered with the ramp-up tracker; adopted (migrated) accounts are not, so upgrading changes no sizing.
