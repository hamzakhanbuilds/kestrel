# Bugs found in Tasks 6 and 7

Format per TASK_6. Hunts are numbered as in TASK_6 Phase 2. Entries found while finishing Phase 1 are marked "Found by: Phase 1 (hunt N)".
Fixes are made in Phase 3 in severity order.

### BUG-001 — An adapter exception that is not an `AdapterError` escapes the send path and leaves the order SUBMITTING
- Severity: CRITICAL
- Area: oms
- Found by: Phase 1 (hunt 4, fail-closed audit), reading `OrderManager._place`
- Reproduction: an adapter whose `place_order` raises `KeyError` (e.g. a broker reply without the expected id field, after the request reached the broker). To be turned into a failing test in Phase 3.
- Expected vs actual: expected that the outcome is treated as UNKNOWN (maybe sent), the status is queried before any retry, and the order and intent are finalised. Actual: the exception propagates out of `submit`, the order stays SUBMITTING with an open write-ahead intent, and nothing at runtime resolves it until the next startup recovery.
- Root cause: `_place` catches only the `AdapterError` taxonomy; `AdapterHandle.call` re-raises anything else.
- Fix: `_place` and `_query_until_known` now treat any other exception as the ambiguous case: ask the broker (found means placed); otherwise UNKNOWN with the reason, never resent blind, resolved by the next cycle; `AdapterHandle.call` counts such an exception against the adapter's circuit breaker.
- Regression test: `tests/oms/test_core.py::test_an_exception_that_is_not_an_adapter_error_is_ambiguous_not_fatal`, `::test_an_unexpected_exception_with_no_trace_at_the_broker_is_unknown_and_never_resent`, `::test_a_broken_adapter_counts_against_its_circuit_breaker`
- Status: fixed (Phase 3)

### BUG-002 — `OmsConfig.max_adv_fraction` was configured but never used
- Severity: MEDIUM
- Area: oms
- Found by: Phase 1 (completion audit, TASK_3 A.4)
- Reproduction: set `max_adv_fraction`; orders were never sliced by ADV.
- Expected vs actual: entries sliced to ≤ fraction × ADV; actual: setting ignored.
- Root cause: the slicing plan only used the freeze quantity.
- Fix: `_slice_plan` now caps entry slices at `max_adv_fraction × ADV` (ADV from the new `adv=` provider) and refuses plans above `max_slices`.
- Regression test: `tests/oms/test_smart_orders.py::test_entries_are_sliced_by_average_daily_volume`, `::test_unknown_adv_or_no_provider_does_not_slice`, `::test_too_many_slices_is_refused_before_anything_is_sent`
- Status: fixed (during Phase 1, because it was an incomplete Task 3 item)

### BUG-003 — Contract-suite history test skipped for every adapter
- Severity: LOW
- Area: brokers (tests)
- Found by: Phase 0 skip scan
- Reproduction: `test_history_returns_bars_in_order` skipped unless the adapter had a public `clock` (none did).
- Fix: runs for every provider with the provider's clock (`ContractEnv.now`); fakes must return bars; only `NotSupportedError` skips, with the reason.
- Regression test: `tests/contract/test_contract.py::test_history_returns_bars_in_order`
- Status: fixed

### BUG-004 — The runner would have sent market-order entries, which the OMS refuses (no entry could ever trade)
- Severity: HIGH
- Area: oms / runtime
- Found by: Phase 1 (new runner test), integration of Task 4 runtime
- Reproduction: `tests/runtime/test_runner_context.py::test_a_signal_is_evaluated_by_the_risk_engine_and_submitted_through_the_oms`
- Expected vs actual: expected an approved entry to reach the broker; actual `PolicyViolationError: market orders are only for exits and the kill switch`.
- Root cause: HANDOFF said the runner must give entries marketable limit prices; nothing did.
- Fix: `StrategyRunner._priced` converts a market signal to a marketable limit (touch + buffer, tick grid, aggressive direction); no quote means rejection.
- Regression test: the test above, `::test_without_a_quote_the_engine_rejects_and_no_order_exists`
- Status: fixed

### BUG-005 — Repricing a stale entry was rejected as a duplicate of itself (order chasing could never work)
- Severity: HIGH
- Area: runtime / risk integration
- Found by: Phase 1 (runner test)
- Reproduction: `tests/runtime/test_runner_context.py::test_repricing_creates_a_fresh_decision_and_forgets_unknown_orders`
- Expected vs actual: expected a fresh approved replacement; actual the engine counted the still-pending original as a duplicate.
- Root cause: the repricing context included the order being replaced in `pending`.
- Fix: `ContextBuilder.risk_context(replacing=...)` excludes it. (The chase delay, 20 s, is longer than the duplicate window, 10 s, by design: DECISIONS #75.)
- Regression test: the test above
- Status: fixed

### BUG-006 — Adapter options for optional constructor parameters were silently ignored
- Severity: MEDIUM
- Area: runtime (credentials)
- Found by: Phase 1 (`tests/runtime/test_supervisor_credentials_state.py`)
- Reproduction: `options: {feed: sip}` for Alpaca never reached the adapter.
- Root cause: only required and `Secret`-typed parameters were read.
- Fix: every constructor parameter may be set through `options` (converted by its annotation); a `Secret`-typed one in the config is refused.
- Regression test: `test_credentials_come_from_the_secrets_chain_by_name_and_options_from_the_config`, `test_option_values_are_converted_to_the_constructors_types`
- Status: fixed

### BUG-007 — The control socket accepted `"args": []` (and any falsy non-object) as "no arguments"
- Severity: LOW
- Area: interfaces
- Found by: Phase 1 (socket test)
- Fix: only an absent or null `args` means no arguments; anything else that is not an object is a malformed request.
- Regression test: `tests/interfaces/test_ops_cli_hotkey.py::test_refusals_travel_as_errors_and_a_client_cannot_pose_as_another_source`
- Status: fixed

### BUG-008 — A deep data directory made the control socket path longer than the OS allows; a shared /tmp fallback could be squatted
- Severity: MEDIUM
- Area: interfaces
- Found by: Phase 1 (CLI test on a long pytest temp path)
- Fix: `socket_path` falls back to a per-user private directory (0700, owner-checked, re-tightened); the client refuses a socket owned by another user.
- Regression test: `test_a_deep_data_directory_gets_a_short_private_socket_path`, `test_the_private_fallback_directory_is_created_closed_and_cannot_be_squatted`, `test_the_client_refuses_a_socket_another_user_owns`
- Status: fixed

### BUG-009 — Outbound alerts only redacted *registered* secrets
- Severity: HIGH
- Area: core / interfaces (secrets in messages)
- Found by: Phase 1 (notification test with an unregistered `api_key=sk-ant-...`)
- Fix: `redact_secret_patterns` (registered values plus credential-looking patterns) used for every outbound notification.
- Regression test: `tests/test_config_secrets.py::test_pattern_redaction_masks_credentials_that_were_never_registered`, `tests/interfaces/test_telegram_notify.py::test_secrets_are_redacted_before_any_channel_sees_a_message`
- Status: fixed (other outbound paths, e.g. exports and logs, are covered by hunt 14)

### BUG-010 — The dashboard's TLS private key was briefly world-readable
- Severity: MEDIUM
- Area: interfaces (security)
- Found by: Phase 1 (code review while moving the code for the licensing guard test)
- Root cause: `write_bytes` then `chmod(0o600)`.
- Fix: created with `O_EXCL` and mode 0600 from the first byte, in a 0700 folder.
- Regression test: `tests/interfaces/test_dashboard.py::test_a_self_signed_certificate_is_created_once_with_a_private_key`
- Status: fixed

### BUG-011 — A distillation proposal could smuggle a risk change through its text ("raise the daily loss limit")
- Severity: HIGH
- Area: learning / ai
- Found by: Phase 1 (distillation test)
- Fix: the risk-text screen covers loss limits, drawdown, leverage, exposure caps, ceilings, kill switch, stops and approvals, in names and in prose.
- Regression test: `tests/learning/test_distill.py::test_unsafe_or_invalid_proposals_are_discarded_with_a_reason`
- Status: fixed

### BUG-012 — A rollback could be repeated, and a version rolled back as bad could be reinstalled
- Severity: MEDIUM
- Area: updates (Task 5 C)
- Found by: Phase 1 (first run of the rollback test)
- Root cause: rollback picked the last "applied" entry without consuming it, so a second rollback restored the same link again, and nothing remembered which versions had been rolled back.
- Fix: applied and rolled-back entries are paired like a stack; `apply` refuses a version in `bad_versions()`.
- Regression test: `tests/test_updates.py::test_rollback_restores_the_previous_release`
- Status: fixed

### BUG-013 — `bot auth` always used the OS keychain, so it failed inside the Docker image
- Severity: HIGH (a customer on the Docker install could not enrol a dashboard user at all)
- Area: runtime (Task 5 C packaging)
- Found by: Phase 1 (reviewing the container install path end to end)
- Root cause: `cli_auth` constructed `KeyringTotpSecrets` directly instead of using the secret store chosen by `secrets.backends`.
- Fix: it now uses `stores_for(config).totp` (owner-only file under `<data_dir>/keys` for the `docker` backend).
- Regression test: `tests/runtime/test_cli_entrypoints.py::test_auth_in_a_container_keeps_the_authenticator_secret_in_an_owner_only_file`
- Status: fixed

### BUG-014 — `poll_bars` re-fed the whole look-back window to the runner on every poll
- Severity: MEDIUM (cost grows with the window: a 1-minute timeframe and a 5-day window is thousands of bars per instrument every poll; the runner de-duplicated, so results were right)
- Area: runtime feeds
- Found by: Phase 1 (the soak harness counted 224,000 `on_bar` calls in 12 seconds for 8 instruments)
- Fix: the newest delivered bar is remembered per instrument and older or equal bars are skipped before the runner.
- Regression test: `tests/runtime/test_feeds_app.py::test_the_history_window_is_not_re_fed_to_the_runner_on_every_poll`
- Status: fixed

### BUG-015 — A marketable entry priced past the circuit band was refused instead of being kept inside it
- Severity: MEDIUM (a missed entry at a circuit limit, never an unsafe order: the Risk Engine's market-rules check refused it)
- Area: runtime entry pricing / market rules (bug-matrix row 7: "rule-pack validation + clamp")
- Found by: Phase 1 (bug-matrix review: the pack's `clamp_to_band` had no caller anywhere in the product)
- Root cause: the entry buffer (10 bp past the touch) can push a limit beyond the exchange's band when the market is at a limit; nothing pulled it back.
- Fix: `DataDrivenRulePack.clamp_price` (safe direction only: a buyer pays less, a seller asks more) is applied by `StrategyRunner._priced` using `ContextBuilder.market_state`; the clamp happens *before* the Risk Engine decides, never after approval (a change after approval would break the signed approval).
- Regression test: `tests/runtime/test_runner_context.py::test_a_marketable_entry_is_pulled_inside_the_price_band_at_a_circuit_limit`, `tests/test_rules.py::TestIndiaNseEquity::test_clamp_never_moves_price_to_a_worse_level`
- Status: fixed

### BUG-016 — Every recorded trade carried the exit price as its entry price, and no trade had an expected price
- Severity: HIGH (the entry price feeds the tax-lot export, the learning loop's analytics and the track record; slippage could never be measured)
- Area: OMS trade recording (`OrderManager._record_trade`)
- Found by: Phase 1 (the backtest-versus-paper parity test printed entry == exit for every paper trade)
- Root cause: after a position is fully closed its stored average price is zero, so `_record_trade` fell back to the closing fill's price for the entry price; and `expected_entry_price` was never populated anywhere.
- Fix: `FillOutcome` carries the average price (and expected price) *before* the closing fill; entries record the touch as their expected price (migration 0004 adds `expected_price` to `oms_orders` and `oms_positions`; scale-ins weight it like the average price); an entry with no quote has no expected price rather than a guess.
- Regression test: `tests/oms/test_core.py::test_a_recorded_trade_keeps_the_real_entry_price_and_the_price_that_was_expected`, `::test_scaling_in_averages_both_the_entry_price_and_the_expected_price`, `::test_an_entry_with_no_quote_has_no_expected_price_rather_than_a_guess`; `tests/backtest/test_paper_parity.py`
- Status: fixed

### BUG-017 — One broken cancel aborted the whole freeze for that adapter
- Severity: HIGH (the kill switch's freeze is a safety path)
- Area: oms kill switch (`OmsKillSwitch.cancel_all_orders`)
- Found by: Phase 3 (the same-pattern sweep after BUG-001: every `except (AdapterError, AdapterBlockedError)` in a safety path)
- Root cause: the per-order helper caught only adapter errors, and `asyncio.gather` re-raised the first other exception, so the remaining cancels' results (and the orphan sweep) were lost; one unknown order that could not be cancelled also hid every later orphan.
- Fix: each cancel and each orphan cancel is isolated and reported (`oms.freeze_cancel_failed` / `oms.freeze_orphans`); the controller already isolated adapters from each other.
- Regression test: `tests/oms/test_reconcile_killswitch_sessions.py::test_one_broken_cancel_never_stops_the_others_from_being_cancelled`
- Status: fixed

### BUG-018 — Broker adapters turned Decimal prices and quantities into floats without checking the value survived
- Severity: MEDIUM (lossless for every realistic price; a value with more digits than a float holds would have been sent rounded, off the tick grid)
- Area: brokers (bug class #1: float rounding)
- Found by: Phase 2 (hunt 5, money-math audit: `float(` outside the lint-banned packages)
- Fix: `bot.brokers.wire.wire_number` converts only if the float equals the Decimal exactly, otherwise a definite `OrderRejectedError("UNREPRESENTABLE")` before anything is sent; all order-body conversions in the Upstox, Saxo, IBKR, Tradovate, Fyers, Dhan and cTrader adapters use it.
- Regression test: `tests/brokers/test_wire.py` (including an AST guard: no adapter may call a bare `float(...)` on an order field)
- Status: fixed

### BUG-019 — A broker timestamp without a time zone was read as the computer's local time
- Severity: MEDIUM (a wrong instant on fills, quotes and expiries; only when a broker omits the zone, but the same reply meant different times on different machines)
- Area: brokers (bug class #5: timezone errors)
- Found by: Phase 2 (hunt 6, time audit: `datetime.fromisoformat(...).astimezone(UTC)` on naive values)
- Fix: `bot.brokers.timeparse.utc_from` refuses a value with no zone (`ValueError`); used by the Alpaca, OANDA, Schwab, Tradier, Tradovate and Saxo timestamp parsers.
- Regression test: `tests/brokers/test_timeparse.py` (runs with the machine's clock set to India)
- Status: fixed

### BUG-020 — Alerts raised in a worker thread (auto-demotion in the nightly learning run) were never delivered to the customer
- Severity: HIGH (a strategy was reverted automatically and the owner was never told)
- Area: interfaces / runtime (concurrency audit, hunt 7)
- Found by: Phase 2 (hunt 7: `NotifierSink.emit` needs a running loop in the calling thread; the learning loop runs in `asyncio.to_thread`)
- Fix: the sink remembers the application's loop (`bind()`, called in `TradingApp.start`) and hands thread-raised alerts to it with `run_coroutine_threadsafe`; before binding it keeps them as before.
- Regression test: `tests/interfaces/test_telegram_notify.py::test_an_alert_raised_in_a_worker_thread_still_reaches_the_customer`
- Status: fixed

### BUG-021 — A protective target hit in fragments re-armed new targets on a stale position and drove the book short
- Severity: CRITICAL (an oversell opens a short position nobody asked for, with no stop)
- Area: oms protection (`ProtectionManager.sync` / `_ensure_order` / `_resize`)
- Found by: Phase 2 (hunt 8, randomised crash/restart chaos: seed 6 ended at -79 shares after a 37-share long)
- Root causes (three, each sufficient to misprice the protection): (1) `sync` could run twice at once for one instrument: placing a stop makes the order system catch up fills, which re-enters `sync`; the outer call then resumed with its older, smaller position and resized the stop/target back down; (2) `_resize` sent the order's *remaining* quantity as the broker's quantity, which is the order's *total* including fills; (3) when a modify failed (the order had already filled) it cancelled and placed a replacement sized to a stale position, and each fragment of the old fill repeated that, so five replacements each sold about a position's worth.
- Fix: `sync` is guarded per instrument (a nested call only marks it dirty and the running pass goes round again, at most five times, then alerts); the quantity sent on a resize is `filled + remaining`; after a failed modify the order system first catches up fills, re-reads the position, and only then replaces (`_place` always sizes to the position *now* and refuses a flat one).
- Regression tests: `tests/oms/test_protection.py::test_a_target_hit_in_fragments_never_sells_more_than_the_position`, `::test_a_resize_of_a_partly_filled_protective_order_keeps_the_fills_in_its_total`; the chaos suite `tests/oms/test_crash_chaos.py` (150 seeds)
- Status: fixed

### BUG-022 — Stops and targets stayed live at the broker after a crash had interrupted the closing of a position
- Severity: CRITICAL (a stale stop that fires opens a short position the bot does not know about)
- Area: oms recovery (`startup_recovery`, `run_cycle`)
- Found by: Phase 2 (hunt 8, chaos seed 22: crash while booking an exit's fills; after restart the book and broker were flat but a stop and a target were still working)
- Root cause: start-up protected every open position, but never looked for protection that belonged to a position that was no longer open (the teardown that cancels it ran after the closing fill was recorded, and the crash fell in between).
- Fix: `ProtectionManager.clear_orphans` cancels stops and targets (named by a protection row or not) for any instrument with no position, and runs at start-up and in every periodic cycle, with a WARNING alert.
- Regression test: `tests/oms/test_crash.py::test_a_crash_between_the_closing_fill_and_the_teardown_leaves_no_live_protection`; `tests/oms/test_crash_chaos.py`
- Status: fixed

### BUG-023 — A crash after a stop was replaced left two live stops (and two targets could follow the same way)
- Severity: CRITICAL (two stops that both fire sell twice the position: a short with no protection)
- Area: oms protection (`_ensure_order`)
- Found by: Phase 2 (hunt 8, chaos seed 43 after widening it with broker-side cancels and outages)
- Root cause: `_ensure_order` looked for a live protective order only when the protection row named *no* order; if it named one that was now dead (cancelled by the broker) it placed a replacement without considering the live one a crash had just placed.
- Fix: a missing or terminal order makes it adopt any live protective order of that kind for the instrument; after each pass `_cancel_extras` cancels every live stop or target other than the one kept, with a WARNING alert.
- Regression test: `tests/oms/test_crash.py::test_a_crash_after_replacing_a_cancelled_stop_never_leaves_two_live_stops`; `tests/oms/test_crash_chaos.py`
- Status: fixed

### BUG-024 — The Telegram poll loop spun without yielding when the server answered instantly with nothing
- Severity: MEDIUM (100 % CPU, every other task starved, the API hammered; it showed as a 15-minute hang of one test in the full suite)
- Area: interfaces / telegram (concurrency audit, hunt 7)
- Found by: Phase 2 (the full-suite run hung inside `FakeApi.get_updates`)
- Fix: `poll_forever` yields after every poll, and when a long poll returns at once with no updates it waits a second (interruptible by the stop flag) before asking again.
- Regression test: `tests/interfaces/test_telegram_notify.py::test_a_server_that_answers_instantly_with_nothing_cannot_starve_the_bot_or_be_hammered`
- Status: fixed

### BUG-025 — Alerts shown on the dashboard and the CLI carried whatever secret a log line or broker error had put in them
- Severity: HIGH (secrets in UI output; found by the first whole-bot canary run)
- Area: risk alerts / interfaces (hunt 14, canary secrets)
- Found by: Phase 2 (`tests/security/test_system_canary.py`: the `alerts` read operation returned the canary)
- Root cause: `MemoryAlertSink` stored the alert text as given; only outbound notifications (BUG-009) and logs were redacted, not what `ControlPlane.alerts()` serves.
- Fix: the sink redacts every alert's message (registered secrets and credential-shaped text) and its details when it stores it.
- Regression test: `tests/security/test_system_canary.py::test_canary_secrets_never_leave_the_running_bot`; `tests/risk/test_components.py` (alert sink)
- Status: fixed

### BUG-026 — The running bot never configured logging: no redaction processor, no log files, no rotation or retention
- Severity: HIGH (core rule: no secrets in logs; bug class #27: log growth; the redacting, rotating logger existed and was tested, but nothing ever called it)
- Area: runtime / core logging (hunt 14, canary secrets; hunt 2, core-rules sweep)
- Found by: Phase 2 (the whole-bot canary test; `grep configure_logging` found no caller in the product)
- Root cause: `configure_logging` was written in Task 1 and only its own tests used it; `build_app` did not, so structlog ran with its defaults (console renderer, nothing scrubbed, nothing written to disk).
- Fix: `build_app` configures logging once per start: JSON lines, secrets and credential-shaped text scrubbed (structured events and plain `logging` records both), rotation and retention as configured, files under `<data_dir>/logs`; HTTP client loggers are pinned to WARNING (their INFO lines carry full URLs, and Telegram's carries the bot token).
- Regression test: `tests/security/test_system_canary.py::test_canary_secrets_never_leave_the_running_bot`, `tests/runtime/test_feeds_app.py::test_the_running_bot_writes_redacted_json_logs_under_its_data_folder`
- Status: fixed

### BUG-027 — Messages pushed straight to Telegram were not scrubbed (only notifications through the notifier were)
- Severity: MEDIUM (reports, status replies and pushed text reach the owner's phone; a credential-shaped string in any of them would have gone out)
- Area: interfaces / telegram (hunt 14)
- Found by: Phase 2 (the canary test pushed text with canary secrets through `TelegramBot.push`)
- Fix: every outgoing message passes `TelegramBot.say`, which now applies `redact_secret_patterns` before the API sees it.
- Regression test: `tests/security/test_system_canary.py::test_canary_secrets_never_leave_the_running_bot`
- Status: fixed

### BUG-028 — A customer could not obtain the machine fingerprint a license is bound to, and the Docker install could not carry the host's identity
- Severity: HIGH (the licensing flow in the docs starts with "the customer runs the fingerprint command"; there was none, and the compose file bind-mounted `/etc/machine-id`, which does not exist on a macOS or Windows host)
- Area: licensing / packaging (Task 5 B, C)
- Found by: Phase 2 (review of the install path end to end, and a coverage gap in `bot/licensing/machine.py`)
- Fix: `bot fingerprint` prints the hash (or says exactly how to supply a machine id); the installers read the host's id (Linux machine-id, macOS platform UUID, Windows MachineGuid) into `.env` as `BOT_MACHINE_ID`, which the compose file passes in; the file mount and an unused `BOT_MACHINE_ID_FILE` setting were removed; `docs/licensing.md` and the install guide say how.
- Regression tests: `tests/licensing/test_machine.py` (every platform branch and the command), `tests/test_packaging.py::test_the_host_identity_reaches_the_container_through_the_installer_not_a_file_mount`
- Status: fixed

### BUG-029 — `bot update apply` assumed "nothing is open" whenever the running bot could not be asked
- Severity: MEDIUM (fail-open in an update guard; in Docker the update runs in a separate container whose view of the bot's socket is not guaranteed)
- Area: updates (fail-closed audit)
- Found by: Phase 2 (review of the Docker update flow)
- Fix: a manual apply with unknown positions is refused until a person confirms with `--yes-open-positions` (the automatic path already refused); the docs use `docker compose exec` for commands that talk to the running bot.
- Regression test: `tests/test_updates.py::test_a_manual_update_when_positions_cannot_be_checked_needs_an_explicit_yes`, `tests/runtime/test_update_cmd.py::test_apply_refuses_when_the_running_bot_cannot_be_asked_unless_a_person_confirms`
- Status: fixed

### BUG-030 — A non-adapter exception from `connect` or `health` escaped the one place that reconnects (same pattern as BUG-001)
- Severity: HIGH
- Area: oms handle (same-pattern sweep after BUG-001)
- Found by: Phase 3 (looking for every `except AdapterError` in a safety path)
- Fix: `AdapterHandle.reconnect` treats any failure of a health probe or a connect attempt as "not healthy / failed attempt"; and `AdapterHandle.call`, which every adapter call passes through, now turns any exception that is not an `AdapterError` into `AmbiguousError` (the order system's established "maybe sent: ask the broker" path) and counts it against the adapter's circuit, so no call site can be surprised.
- Regression test: `tests/oms/test_handle_and_recovery_paths.py::test_reconnect_treats_an_adapter_that_blows_up_as_unreachable_not_as_a_crash`, `tests/oms/test_core.py::test_a_broken_adapter_counts_against_its_circuit_breaker`, `::test_an_unexpected_exception_with_no_trace_at_the_broker_is_never_sent_blind`
- Status: fixed

### BUG-031 — The whole data-layer package (`bot/data/`) was never committed: a fresh clone could not import the bot
- Severity: CRITICAL (repository integrity: the product could not be built from version control, and CI could never have passed)
- Area: repository
- Found by: Phase 4 (the clean-checkout verification: the clean environment sorted `bot.data` imports differently, and `ls bot/data` failed)
- Root cause: `.gitignore` had `data/` (meant for the runtime data folder), which also matches `bot/data/`.
- Fix: the runtime-state rules are anchored to the repository root (`/data/`, `/logs/`, `/config.yaml`, `/.env`) and `bot/data/` is committed.
- Regression tests: `tests/test_repository.py` (no unanchored ignore rule may match anything in the source folders; the runtime rules must be anchored; every imported `bot.*` package exists); and the clean-checkout run itself, which is part of the release procedure (`HANDOFF.md`).
- Status: fixed

### BUG-032 — The soak harness's final book-versus-broker check crashed whenever a position was open at the end of a run
- Severity: LOW (a defect in the seller's tool, not in the product; it made the short-soak test pass or fail depending on whether a position happened to be open when it stopped)
- Area: tools/soak.py
- Found by: Phase 4 (the clean-checkout test run failed once, with `Position has no attribute instrument_key`)
- Fix: read the broker's positions as `p.instrument.key`.
- Regression test: `tests/test_soak.py::test_the_final_book_check_reads_the_brokers_positions_correctly`
- Status: fixed

### BUG-033 — The journal, lessons database and log files were created world-readable
- Severity: MEDIUM (orders, fills, balances and trade notes readable by every other user of the machine; not credentials, which were already private)
- Area: core journal / ai lessons (hunt 14, file permissions on what a real run creates)
- Found by: Phase 4 (`security_check permissions` on the data folder of the 2-hour soak: `paper.db` was 0644)
- Fix: `bot.core.private.ensure_private_file` creates a SQLite file with mode 0600 from the first byte (SQLite gives the `-wal` and `-shm` files the same mode) and tightens an existing one; used by the journal engine and the lessons store; the rotating log handler opens every file (including after a rollover) through the same helper, so log files are 0600 too.
- Regression test: `tests/test_private_files.py`
- Status: fixed

## Task 7

Numbering continues from Task 6. "Found by: Task 7 Phase A" means found while comparing the code with SPEC.md.

### BUG-034 — A recorded trade leaves the entry commission out of its costs and its net P&L
- Severity: MEDIUM
- Area: oms (trade journal)
- Found by: Task 7 Phase A (SPEC §7.1 "all costs")
- Reproduction: open a position with a fill carrying fees, close it with a fill carrying fees; the `TradeRecord` has `costs` = the closing fees only and `pnl_base` = gross − closing fees.
- Expected vs actual: costs = entry + exit fees, net P&L = gross − all fees; actual: entry fees vanish, so every trade looks better than it was (expectancy, allocation, auto-demotion and the measured-cost calibration all read it).
- Root cause: `OrderManager._record_trade` only sees the closing fill; positions do not carry the fees paid to open them.
- Fix: positions keep the fees paid to open them (`entry_fees`, migration 0005); a closing fill releases the closed share; the trade's costs are every commission of the round trip and its net P&L subtracts them all.
- Regression test: `tests/oms/test_trade_journal.py::test_costs_include_the_entry_commission_and_times_come_from_the_entry`
- Status: fixed (Task 7, with gap G-06)

### BUG-035 — A recorded trade's signal and order times are the closing order's, not the entry's
- Severity: MEDIUM
- Area: oms (trade journal)
- Found by: Task 7 Phase A (SPEC §7.1 "signal time vs order time vs fill time")
- Reproduction: any trade closed by a stop: `signal_ts` and `order_ts` are clamped to `min(stop order created, entry fill)`, i.e. they equal the entry fill time or the stop's creation time.
- Expected vs actual: the entry signal's time and the entry order's time; actual: meaningless values, so signal-to-fill latency cannot be measured.
- Root cause: `_record_trade` uses `order.request.created_at` of the closing order.
- Fix: the position remembers the order that opened it (`entry_cid`); the trade takes the entry order's creation time and the signal time the runner passes with the entry (`submit(attribution=)`).
- Regression test: `tests/oms/test_trade_journal.py::test_costs_include_the_entry_commission_and_times_come_from_the_entry`
- Status: fixed (Task 7, with gap G-06)

### BUG-036 — The OMS's realised P&L ignores the price divisor (LSE prices in pence)
- Severity: HIGH
- Area: oms (positions, trade journal)
- Found by: Task 7 Phase A (reading every money computation for SPEC §7.1)
- Reproduction: an LSE instrument with `price_divisor=100` (prices in GBX): buy 100 at 1000p, sell at 1010p. Realised P&L should be £10; the trade records £1,000.
- Expected vs actual: P&L in the instrument currency = price difference × quantity × multiplier ÷ divisor; actual: the divisor is ignored, so P&L and the trade figures are 100 times too large for every pence-quoted instrument; the learning loop, reports and statements read them.
- Root cause: `OmsStore.record_fill` multiplies by `multiplier` only; every other money path (`InstrumentSpec.notional`, sizing, settlement, margin) divides by `price_divisor`.
- Fix: `OmsStore.record_fill` divides by `price_divisor` like every other money path.
- Regression test: `tests/oms/test_trade_journal.py::test_pence_quoted_pnl_is_divided_by_the_price_divisor`
- Status: fixed (Task 7, with gap G-06)

### BUG-037 — Price bands and the short-sale trigger were measured from the last bar, not yesterday's close
- Severity: HIGH
- Area: runtime (market state for the Risk Engine and the price-band clamp)
- Found by: Task 7 Phase B (G-15, adding the short-sale trigger)
- Reproduction: a strategy on intraday bars; `ContextBuilder.market_state(...).prev_close` was the close of the latest 5-minute bar of *today*.
- Expected vs actual: daily price bands (India circuits, China, Tokyo) and the 10 % short-sale trigger are defined against the previous session's close; with intraday bars the band moved with every bar, so a limit could be clamped or refused against the wrong band and a real circuit could go unnoticed.
- Root cause: `prev_close=last_bar.close` regardless of the bar's date.
- Fix: `_prev_close` takes the last bar from an earlier exchange-local day.
- Regression test: `tests/runtime/test_runner_context.py::test_bands_and_the_short_sale_trigger_use_yesterdays_close_not_the_last_bar` (fails on the old code: the reference was 149, today's bar)
- Status: fixed

### BUG-038 — The US short-sale restriction (Rule 201) never applied in the running bot
- Severity: MEDIUM
- Area: markets / runtime
- Found by: Task 7 Phase B (G-15)
- Reproduction: a US stock 12 % below yesterday's close; a short-sale entry at the bid was approved.
- Expected vs actual: after a 10 % fall a short sale must be priced above the best bid until the end of the next trading day; the check existed (`USRulePack`) but only ran when `MarketState.ssr_active` was set, and nothing at run time set it.
- Root cause: the trigger was left to "the caller", and the runtime never computed it.
- Fix: the trigger is rule data (`short_sale_trigger_pct`, `short_sale_price_test`) evaluated by every pack from the previous close and the last price; the runtime remembers the trigger day and carries it to the next trading day. Japan's price restriction uses the same mechanism (stricter: above the last trade).
- Regression test: `tests/test_rules.py::TestInternationalPacks::test_the_us_short_sale_restriction_triggers_on_a_ten_percent_fall`, `tests/runtime/test_runner_context.py::test_a_short_sale_restriction_carries_over_to_the_next_trading_day`
- Status: fixed

### BUG-039 — Partial exits were left out of the trade journal
- Severity: MEDIUM
- Area: oms (trade journal)
- Found by: Task 7 Phase B (G-06, reading `_record_trade`)
- Reproduction: close half a position with a target, the rest with the stop: one trade is recorded with the second half's quantity and P&L only.
- Expected vs actual: one round trip with the whole quantity, P&L and costs; actual: the first exit's P&L and fees vanished from the journal (and from every statistic built on it).
- Root cause: a trade was only recorded for the fill that made the position flat, from that fill's numbers.
- Fix: the position row accumulates the round trip (closed quantity, entry and exit value, realised P&L, fees) across partial exits; the trade is recorded from the totals when it is flat again or flips.
- Regression test: `tests/oms/test_trade_journal.py::test_partial_exits_are_part_of_the_round_trip`
- Status: fixed

### BUG-040 — The consecutive-loss breaker was never fed in the running bot
- Severity: HIGH
- Area: oms / risk (SPEC §8.3 breakers)
- Found by: Task 7 Phase B (G-06)
- Reproduction: four losing round trips in a row for one strategy: it keeps opening trades.
- Expected vs actual: after `consecutive_loss_limit` losses the strategy is paused for the day; actual: `RiskEngine.record_trade_closed` had no caller outside its unit tests.
- Root cause: the breaker was built and tested in Task 2, but the OMS (Task 3) never reported closed trades to it.
- Fix: every recorded round trip is passed to `record_trade_closed` with the exchange-local trading day; a failure to count raises a CRITICAL alert.
- Regression test: `tests/oms/test_trade_journal.py::test_consecutive_losing_round_trips_pause_the_strategy`
- Status: fixed

### BUG-041 — Measured fee rates ignore contract multipliers and price divisors
- Severity: LOW
- Area: learning (measured costs)
- Found by: Task 7 Phase B (G-06 sweep for the BUG-036 pattern)
- Reproduction: `measured_costs(trades)` as the learning loop calls it, for a futures contract (multiplier 50) or a pence-quoted stock.
- Expected vs actual: fees as basis points of the traded notional; actual: the notional is quantity x price (the loop passes no multipliers), so futures fee rates are 50 times too high and pence-quoted ones 100 times too low.
- Root cause: `TradeRecord` carries no notional and the loop passes no multipliers.
- Fix: `measured_costs(contract_of=)` gives the notional as quantity x price x multiplier / price divisor; the loop takes `contract_of` and the app supplies it from the order system's specs. An instrument with no known contract is left out of the fee average (never guessed).
- Regression test: `tests/learning/test_analytics_regime.py::test_bug_041_fee_rates_use_the_contract_multiplier_and_the_price_divisor`
- Status: fixed

### BUG-042 — A demoted strategy with no earlier version was never paused
- Severity: MEDIUM
- Area: learning / runtime
- Found by: Task 7 Phase B (G-05, following the nightly report)
- Reproduction: the first live version of a strategy breaches its demotion rule (drawdown 1.5x the backtest, or negative expectancy): `check_live` returns `needs_pause=True`.
- Expected vs actual: the strategy stops opening trades; actual: the running bot discarded the nightly report, so the strategy kept trading.
- Root cause: `TradingApp._learning_loop` ignored the report returned by `run_nightly`.
- Fix: `_act_on_nightly` pauses such a strategy through the control plane (audited, source "system") and raises the negative-expectancy flags as alerts; the control plane accepts "system" as the source of the bot's own actions (also needed by the outage auto-flatten of G-10, whose real call path would otherwise have been refused).
- Regression test: `tests/runtime/test_feeds_app.py::test_the_nightly_report_is_acted_on`, `tests/runtime/test_outage.py::test_the_running_bot_can_flatten_on_its_own_behalf`
- Status: fixed

### BUG-043 — The learning loop had no live versions to work on
- Severity: MEDIUM
- Area: runtime / learning
- Found by: Task 7 Phase B (G-07)
- Reproduction: enable `learning`; the weekly job reports "no live version" for every strategy, the monthly job and the demotion checks skip them all.
- Expected vs actual: the configured parameters are the incumbent the loop optimises against, compares with and demotes; actual: nothing registered them, so the loop never did anything.
- Root cause: `_bindings` read `versions.live()` but never created the first version.
- Fix: the configured parameters (with the strategy's defaults) are registered and set live at build time when no live version exists.
- Regression test: `tests/runtime/test_learning_runtime.py::test_configured_strategies_become_the_first_live_versions`
- Status: fixed

### BUG-044 — Approvals, rollbacks and auto-demotions only took effect after a restart
- Severity: HIGH
- Area: runtime (strategy runner)
- Found by: Task 7 Phase B (G-07)
- Reproduction: approve a candidate, or let auto-demotion revert a losing version: the registry's live pointer moves, but the running strategy keeps the old parameters and the old version tag (so the per-version ramp-up never starts).
- Expected vs actual: the new version trades from the next bar, at ramp-up size; actual: a demoted version kept trading until the bot was restarted.
- Root cause: bindings were built once in `build_app` and never compared with the registry again.
- Fix: `StrategyRunner.follow_live_versions` (checked on bars, at most once a minute) rebuilds a strategy whose live version changed, with an alert; an unusable version pauses the strategy.
- Regression test: `tests/runtime/test_learning_runtime.py::test_the_runner_follows_a_changed_live_version`
- Status: fixed

### BUG-045 — AI lessons were kept in memory only
- Severity: LOW
- Area: runtime / AI
- Found by: Task 7 Phase B (G-08)
- Reproduction: run with the AI layer on, restart: every lesson is gone, so the reviewer retrieves nothing and the monthly distillation reads an empty month.
- Expected vs actual: lessons persist (SPEC §12.2 "stores a structured lesson"); actual: `build_ai_service` defaulted to an in-memory SQLite store and the runtime did not pass a path.
- Root cause: the runtime never set `lessons_path`.
- Fix: lessons live in `<data_dir>/ai_lessons.db` (owner-only, BUG-033).
- Regression test: `tests/runtime/test_ai_runtime.py::test_ai_enabled_wires_the_reviewer_and_lessons_persist`
- Status: fixed

### Triage of the notes made during Phase 1
- bandit's 51 `assert` findings (32 in the Risk Engine): all are `... is not None` type narrowing (`tests/risk/test_asserts_are_only_type_narrowing.py` keeps it that way), and every
  check runs under a handler that turns an exception into a rejection, so stripping them under `python -O` could only make a check fail closed, never approve.
- `except ...: pass` in `bot/risk/engine.py` (payload logging) and `bot/oms/handle.py` (reconnect): the engine one only affects what is written to the journal about a broken input;
  the reconnect ones are now deliberate and annotated (BUG-030).
- CI ran the 100,000-example property test under coverage (slower than ten minutes): CI now runs it in its own step without coverage, and also runs the security checks and a short soak.

### BUG-046 — The OMS cycle could unwind or double-close a spread that was being opened or closed
- Severity: HIGH
- Area: OMS (options spreads, G-03)
- Found by: Task 7 Phase C (review of `SpreadManager` against the concurrent `run_cycle`)
- Reproduction: `tests/oms/test_spreads.py::test_bug_046_*` - a `check()` between the legs of `open()` (or during `close()`).
- Expected vs actual: an operation in flight is left alone; actual: `check()` saw an `opening` record with a long leg and no short, treated it as a crash leftover and sold the long leg that had just been bought (or re-ran a close that was still executing).
- Root cause: interrupted and in-flight operations were indistinguishable; both are `opening`/`closing` records.
- Fix: an in-flight set held by `open()` and `close()` that `check()` skips; only records whose operation died with the process are repaired.
- Regression test: the two tests above.
- Status: fixed

### BUG-047 — Missing instrument data blocked the exit of a position
- Severity: HIGH
- Area: OMS (pre-send rules, G-13)
- Found by: Task 7 Phase C (reading the pre-send path against the instrument-master changes of G-14)
- Reproduction: `tests/oms/test_presend_rules.py::test_bug_047_*` - a reduce-only market order for an instrument the order system has no spec for.
- Expected vs actual: a position stays closable; actual: `_presend_problem` returned "no market rules or instrument data" and the order was stored REJECTED, for flatten and exit orders as for entries (the kill-switch flatten included).
- Root cause: "cannot check" and "rule broken" were the same refusal, applied to every order kind.
- Fix: a rule that cannot be checked still refuses entries, but a reduce-only order is sent with a CRITICAL `oms.presend_unchecked` alert; a rule that is actually broken refuses every kind as before.
- Regression test: the test above.
- Status: fixed

### BUG-048 — Critical margin could close one leg of a spread
- Severity: HIGH
- Area: OMS (margin monitor x options spreads)
- Found by: Task 7 Phase C (checking every automatic closer against the spread-leg rule)
- Reproduction: `tests/oms/test_spreads.py::test_bug_048_*` - an open spread and critical margin.
- Expected vs actual: the pair is closed short leg first; actual: the monitor ranked the legs as ordinary positions and sent a single-leg exit, so the long leg could be sold while the short was still open.
- Root cause: the margin monitor predates `SpreadManager` and only knew `exit_position`.
- Fix: a ranked position that is a spread leg is closed through `SpreadManager.close` (short first, long kept until the short is flat); a spread being opened or closed is skipped.
- Regression test: the test above.
- Status: fixed

### BUG-049 — A dependency advisory with no upgrade path (multidict, CVE-2026-104874)
- Severity: LOW (not reachable by this product; mitigated)
- Area: dependencies / packaging
- Found by: Task 7 Phase C (hunt 15, `pip-audit` on the installed environment)
- Reproduction: `pip-audit --local` reports multidict 6.7.1 (C extension): a reference leak in items-view union/subtraction. Proof that it exists here: `operand | d.items()` leaks 50,000 references with the C extension and 0 with the pure-Python implementation.
- Expected vs actual: no known vulnerability in the locked set; actual: one, and it cannot be fixed by upgrading, because `ccxt` 4.5.85 (the newest published) pins multidict 6.7.1.
- Root cause: transitive pin by an upstream library.
- Fix: the product selects the pure-Python multidict (`MULTIDICT_NO_EXTENSIONS=1`, set in `bot/__init__.py` before any import and in the Dockerfile); the dependency audit lists the advisory in `ACCEPTED_ADVISORIES` with its reason, so anything else still fails the audit. The bot never evaluates items-view set operations on remote input, so it was not reachable in any case.
- Regression test: `tests/security/test_dependency_mitigation.py` (3): the import selects the pure-Python build, that build does not leak, the container sets it, every accepted advisory is explained.
- Status: mitigated. Re-check when a ccxt release allows multidict 6.9.1 or later, then remove the exception.

### BUG-050 — The soak harness delivered no bars to the bot on long or fast runs
- Severity: MEDIUM (it would have invalidated the seller's 14-day soak, an acceptance criterion; it does not affect trading)
- Area: tooling (`tools/soak.py`)
- Found by: Task 7 Phase E (the first 2-hour run showed 0 orders after 12 minutes; a probe reproduced it)
- Reproduction: `tests/test_soak.py::test_bug_050_*`. The harness started virtual time `expected_bars + 400` minutes in the past whatever the bar speed. The bot's bar poller reads only the last five days (`poll_bars`), so a 14-day run at one real minute per bar (14 days back) or a 2-hour run at 0.5 s per bar (10 days back) had every bar outside the window: the bot saw no data and traded nothing, and the run's verdict would only have said "no activity" at the very end.
- Expected vs actual: bars reach the bot from the first minute; actual: none did.
- Root cause: the lead was meant for accelerated runs (virtual time faster than real time, bars must already be complete) and was applied to real-time runs too; nothing checked it against the poll window.
- Fix: the lead is computed from the speed-up (none at one real minute per bar), and a run whose lead would leave the poll window is refused up front with the advice to raise `--bar-seconds`.
- Regression tests: the two tests above (a 14-day real-time run starts within a day of now; a 10-day lead is refused).
- Status: fixed

### BUG-051 — The stop watchdog's heartbeat lapsed most of the time, so the Risk Engine refused entries and exits
- Severity: CRITICAL
- Area: OMS / Risk Engine heartbeats (pre-existing since the OMS was written; not introduced by Task 7)
- Found by: Task 7 Phase E (the first real-time soak placed no orders; a probe on the real clock, then on the pre-Task-7 baseline, showed the same)
- Reproduction: `tests/runtime/test_stop_watchdog_cadence.py::test_bug_051_*`; with production defaults the probe reported `oms.stops` missing at 8 s, 12 s, 16 s ... 40 s of every 45 s cycle, identically on commit 4e50317.
- Expected vs actual: a healthy bot is never "missing a heartbeat"; actual: `oms.stops` has a 10 s limit but was beaten only inside `run_cycle`, which runs every 45 s. While a heartbeat is missing the Risk Engine rejects new entries (`_c_mode_and_state`) **and exits** (`_c_exit_state`, `for_exit=True`), so about three quarters of the time a synthetic stop firing or a strategy exit was refused (native broker-side stops were unaffected). Fail-closed, but a bot that cannot close a position is not safe.
- Root cause: the watchdog's cadence was tied to the reconcile interval; every test and the earlier soak ran with a 1-2 s cycle, which hid it.
- Fix: a separate `stop-watchdog` loop runs `protection.tick()` (the real audit, not a bare beat) every quarter of the heartbeat limit (2.5 s); the soak harness no longer runs a slower OMS cycle than production (45 s).
- Sweep for the same pattern: `feed` (60 s limit, 30 s poll), `broker:*` (120 s, 30 s), `oms` (3 x 45 s) all beat well inside their limits; verified on the real clock with a genuine 45 s cycle (160 s, zero lapses).
- Regression tests: the two tests above and `tests/test_soak.py::test_bug_051_*`.
- Status: fixed

### BUG-052 — The soak's only strategy was paused by the consecutive-loss breaker, so most of the soak ran idle
- Severity: LOW (tooling; the breaker itself behaved correctly)
- Area: tooling (`tools/soak.py`)
- Found by: Task 7 Phase E (soak 1 "passed" with 7 closed trades: Task 6's run had 120)
- Reproduction: `soak_cycle` lost 4 trades in a row on the random walk nine minutes in; the log shows `breaker.consecutive_losses ... paused for 2026-10-09`; no position was opened for the remaining 110 minutes.
- Expected vs actual: the soak keeps the whole system busy for its whole length; actual: it traded for about 9 minutes. The breaker has only been live in the running bot since BUG-040 was fixed in this task, which is why the earlier soak never met it.
- Root cause: the harness used the default limits (`consecutive_loss_limit` 4) for a strategy that cannot win reliably.
- Fix: the harness signs its own limits with the consecutive-loss limit out of reach (the loss-percentage halts stay).
- Regression test: `tests/test_soak.py::test_the_soak_strategy_cannot_be_paused_by_the_consecutive_loss_breaker`.
- Status: fixed

### BUG-053 — The CI workflow file was invalid YAML, so CI could never run
- Severity: MEDIUM (release process; no effect on the bot)
- Area: packaging / CI (`.github/workflows/ci.yml`)
- Found by: the first push to GitHub (the run failed in 0 s: "workflow file issue")
- Reproduction: `yaml.safe_load` of the file fails at line 36: a step name contained "step: under coverage", and an unquoted colon followed by a space is a YAML mapping separator.
- Expected vs actual: CI lints, type-checks, tests and audits every push; actual: GitHub refused to start it. The file had been written and described as "CI" without ever being run or parsed.
- Root cause: nothing in the test suite parsed the workflow files.
- Fix: the step name no longer contains a colon.
- Regression test: `tests/test_packaging.py::test_every_github_workflow_is_valid_yaml` (confirmed to fail on the old file).
- Status: fixed

### BUG-054 — The dashboard showed money and prices with every internal decimal
- Severity: MEDIUM (customer-facing; no effect on trading)
- Area: dashboard (`bot/interfaces/static/app.js`)
- Found by: capturing the real dashboard for the launch materials (paper mode, simulated data)
- Reproduction: equity and P&L appeared as "24924.0949334427574342418322 9" and prices as "63579.5665351526670860245146 1": the page wrote the exact decimal strings the API returns.
- Expected vs actual: amounts a person can read; actual: up to 28 decimals.
- Root cause: no display formatting in the front end.
- Fix: `money()` (2 decimals, thousands separators), `price()` (2 to 4 decimals, 6 significant digits under 1) and `qty()` (trailing zeros trimmed) for every money, price and quantity cell. Display only: the API and the journal keep exact decimals.
- Regression test: `tests/interfaces/test_dashboard.py::test_bug_054_money_and_prices_are_rounded_for_display`.
- Status: fixed
