# Security review

What was checked, how to re-run each check, and what is still the seller's to do. The review covers the product, not the seller's own
servers, accounts or processes.

Run all of it with:

```bash
python tools/security_check.py all --data-dir ./data
pytest tests/security tests/risk/test_isolation.py tests/interfaces/test_auth.py tests/interfaces/test_dashboard.py tests/webhooks
```

## 1. Secrets scan

`tools/security_check.py secrets` scans every text file for private keys, cloud and API tokens (Anthropic, OpenAI-style, GitHub, Slack,
AWS, Google, Telegram), JSON web tokens and assigned `password`/`secret`/`token` values. Placeholders and references to environment
variables are ignored; a deliberately fake credential in a test carries a `secret-scan: allow (reason)` marker that a reviewer must
accept. The finding output never prints the secret itself.

- Test: `tests/security/test_security_check.py::test_the_shipped_code_configuration_and_tests_contain_no_secrets`, plus tests that each
  rule fires on a planted secret and that placeholders do not.
- Configuration files refuse secrets by construction: `tests/test_config_secrets.py` (a secret in `config.yaml` is an error).

## 2. Canary secrets

A canary is a secret-shaped value planted where a leak would hurt, then searched for everywhere it must not appear.

- **Whole running bot:** `tests/security/test_system_canary.py` starts the application with canary API key and Telegram token, pushes
  them through an alert, a log line, a user question to the assistant, the Telegram channel and every read operation, then stops it and
  searches the logs, console output, outgoing messages, model prompts and **every file on disk**.
- **Logging:** `tests/test_config_secrets.py::TestLoggingCanary`; outbound messages:
  `tests/test_config_secrets.py::test_pattern_redaction_masks_credentials_that_were_never_registered`,
  `tests/interfaces/test_telegram_notify.py::test_secrets_are_redacted_before_any_channel_sees_a_message`.
- **Prompts:** `tests/ai/test_safety_and_injection.py::test_a_canary_secret_never_reaches_the_model` and
  `::test_gateway_blocks_a_secret_in_any_role`.
- **Webhooks:** `tests/webhooks/test_tradingview.py::test_secrets_never_reach_the_logs`.

## 3. Dependencies

`tools/security_check.py dependencies` exports the **locked, non-development** requirements (`uv export --frozen`) and runs `pip-audit`
over exactly that set. It needs the network. If it cannot reach the vulnerability database it says **NOT RUN** and fails: a check that did
not run is never reported as a pass. The lock file pins every version; the Docker build uses it with `--frozen`, so an out-of-date
lock fails the build instead of resolving something new. Re-run before every release and record the date and result in the release
report.

## 4. Static analysis

`tools/security_check.py static` runs bandit over `bot/` at medium severity and above. Findings are triaged in the bug register: an
`assert` used as an invariant, or a deliberately broad `except`, is either converted to an explicit check or documented where it stands.

## 5. Dashboard authentication

`tests/interfaces/test_auth.py` and `tests/interfaces/test_dashboard.py`:

| Property | Test |
|---|---|
| Passwords are salted scrypt hashes; weak ones are refused | `test_scrypt_hashes_are_salted_verify_and_reject_wrong_passwords`, `test_weak_passwords_are_refused` |
| A user cannot log in before confirming the authenticator | `test_a_new_user_cannot_log_in_until_they_confirm_a_code` |
| Password plus a fresh single-use code; every failure looks the same | `test_login_needs_password_and_a_fresh_single_use_code`, `test_every_failure_looks_the_same_from_outside` |
| Lock-out per user and per address | `test_repeated_failures_lock_the_user_and_the_address` |
| Address allow-list before credentials are looked at; a bad entry stops start-up | `test_the_ip_allowlist_refuses_before_looking_at_credentials`, `test_a_bad_allowlist_entry_stops_start_up` |
| Sessions expire (idle and absolute), are bound to the address, and only a token hash is stored | `test_sessions_expire_when_idle_and_at_their_absolute_lifetime`, `test_a_session_is_bound_to_its_address_and_can_be_logged_out_or_revoked`, `test_only_the_hash_of_the_token_is_kept` |
| The credentials file is private and holds nothing in clear | `test_the_credentials_file_holds_no_secrets_in_clear_and_is_private` |
| Proxy headers are believed only from a trusted proxy | `test_forwarded_for_is_believed_only_from_a_trusted_proxy` |
| Strict headers (CSP, no-store, HTTPS only), CSRF and matching origin on every write, size limits, no leaked internals | `test_pages_are_served_with_strict_security_headers`, `test_plain_http_is_refused_unless_explicitly_allowed`, `test_writes_need_the_csrf_token_and_a_matching_origin`, `test_unknown_fields_and_oversized_bodies_are_rejected`, `test_an_unexpected_error_never_leaks_internals` |
| Dangerous actions need a fresh code in the request | `test_dangerous_actions_need_a_code_in_the_request` |
| The front end never writes data as markup | `test_the_static_front_end_never_writes_data_as_markup` |

## 6. Webhooks

`tests/webhooks/test_tradingview.py`: a valid signed alert becomes a signal with a stop; every bad signature gets one uniform 401
(`test_bad_signatures_get_one_uniform_401`); a replay is refused even with a valid signature (`test_replay_is_refused_even_with_a_valid_signature`);
stale, future and pre-start alerts are refused; the replay cache forgets old ids so it cannot grow without bound; source-address
allow-list, body limit and rate limit; allow-lists fail closed; an alert without a valid stop is refused; malformed bodies are refused.

## 7. File permissions

- **Check:** `tools/security_check.py permissions --data-dir D` reports a key folder that is not private, a key or secret file others
  can read, risk limits (or their signature) others can write, and a data folder everyone can write. It reports; it never changes files.
- **Creation:** keys are created with `O_EXCL` and mode 0600 in a 0700 folder (`tests/runtime/test_stores.py`), the TLS key likewise
  (`tests/interfaces/test_dashboard.py::test_a_self_signed_certificate_is_created_once_with_a_private_key`), signed limits and generated
  reports are written atomically at 0600. A key file that others can read is refused at use
  (`tests/runtime/test_stores.py::test_a_key_file_others_can_read_is_refused`).
- **Check on what the bot itself creates:** `tests/security/test_security_check.py::test_a_data_folder_made_by_the_bot_passes`.
- **Limits cannot be edited behind the bot's back:** `tests/risk/test_limits_signing.py` (a changed file or signature blocks trading).

## 8. Isolation of the AI layer and the learning loop

`tests/risk/test_isolation.py` and `tests/ai/test_safety_and_injection.py::test_the_ai_package_cannot_reach_brokers_the_oms_or_signing`:
neither package can import the signer, the keychain, the order system or a broker, and a runtime guard rejects any call into the key
store or the limits writer from either package, even indirectly.

## 9. Container

`tests/test_packaging.py`: read-only root file system, all capabilities dropped, no privilege escalation, a non-root user, the dashboard
published on the loopback address only, secrets mounted read-only and never in environment variables, and an image built from the
lock file with no secret copied in (`.dockerignore` excludes secrets, data, keys and configuration).

## What this review does not cover

Your own servers and accounts, your payment and licensing back office, the security of each broker's API, and anything that happens
after a customer changes the software. Penetration testing by a third party before launch is recommended: the product holds
credentials that can move real money.
