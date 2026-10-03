# Quick-start: Charles Schwab

**Markets:** US stocks and ETFs  
**Adapter name in the bot:** `schwab`

> Trading involves risk, including the loss of all the money you put in. Nothing here is advice. Start in PAPER mode and, when you go live, at the smallest size ([live validation](../live-validation.md)).

## 1. Before you start

- A computer or server that stays on during market hours, with the bot installed ([install](../guides/install.md)).
- Register an app on the Schwab developer portal and complete the OAuth login; the bot is given the access token, its expiry and the refresh-token expiry. If several accounts are linked you must name the account number.

## 2. Run set-up

```bash
bot setup
```

Set-up asks, in order:

1. *LIVE or PAPER?* Choose **paper** first. Live is a deliberate step, taken only after the pre-flight passes and you type the risk acknowledgement.
2. *Broker:* type `schwab`.
3. *Credentials:* `access_token` (hidden), `token_expires_at`, `symbols`, `state_file`. Secrets are typed hidden and stored in your keychain (or an owner-only file in Docker), never in `config.yaml`.
4. Your account id, the instruments to trade, a risk profile (conservative, balanced or aggressive) and the strategies to run.

Set-up verifies the broker connection and runs the pre-flight checks before saving anything. Fix every item marked FAIL and run it again.

## 3. Sessions and renewal

The access token lasts about 30 minutes (the bot's refresh job renews it) and the refresh token about 7 days, after which you must log in again. The bot tells you how many hours remain.

## 4. Paper first

Schwab has no paper environment: PAPER mode uses the built-in simulator.

Let it run for at least a few trading days, watch the dashboard, and read the daily report. Then run the live pre-flight:

```bash
bot preflight
```

## 5. Going live

Switch with `bot mode live` (or the dashboard). The bot asks for your authenticator code and refuses unless the pre-flight passes. Begin at minimum size and compare real fills with what paper showed.

## What to know about this broker

- **Verification status:** The API specification could not be read (the portal is behind a login). Treat the adapter as a draft and verify with tiny real orders.
- Developer notes: [`docs/brokers/schwab.md`](../brokers/schwab.md).

If something does not work, see [troubleshooting](../guides/troubleshooting.md).

