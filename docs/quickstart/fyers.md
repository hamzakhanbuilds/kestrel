# Quick-start: Fyers (API v3)

**Markets:** NSE / BSE cash, NSE F&O  
**Adapter name in the bot:** `fyers`

> Trading involves risk, including the loss of all the money you put in. Nothing here is advice. Start in PAPER mode and, when you go live, at the smallest size ([live validation](../live-validation.md)).

## 1. Before you start

- A computer or server that stays on during market hours, with the bot installed ([install](../guides/install.md)).
- Create an app in the Fyers API dashboard (app id) and complete the OAuth login to obtain an access token.
- A **static IP address** registered with your broker ([how to get one](../india-static-ip.md)). The broker rejects API orders from any other address, and the live pre-flight checks it.
- Your exchange **Algo-ID** for each strategy, if your broker issues one ([India compliance](../india-compliance.md)).

## 2. Run set-up

```bash
bot setup
```

Set-up asks, in order:

1. *LIVE or PAPER?* Choose **paper** first. Live is a deliberate step, taken only after the pre-flight passes and you type the risk acknowledgement.
2. *Broker:* type `fyers`.
3. *Credentials:* `app_id`, `access_token` (hidden), `token_issued_at`. Secrets are typed hidden and stored in your keychain (or an owner-only file in Docker), never in `config.yaml`.
4. Your account id, the instruments to trade, a risk profile (conservative, balanced or aggressive) and the strategies to run.

Set-up verifies the broker connection and runs the pre-flight checks before saving anything. Fix every item marked FAIL and run it again.

## 3. Sessions and renewal

Expiry is assumed to be 06:00 IST next day (UNVERIFIED); log in each trading day.

## 4. Paper first

No order sandbox: PAPER mode uses the built-in simulator.

Let it run for at least a few trading days, watch the dashboard, and read the daily report. Then run the live pre-flight:

```bash
bot preflight
```

## 5. Going live

Switch with `bot mode live` (or the dashboard). The bot asks for your authenticator code and refuses unless the pre-flight passes. Begin at minimum size and compare real fills with what paper showed.

## What to know about this broker

- **Verification status:** The Fyers documentation could not be read when this adapter was written: almost everything is UNVERIFIED. Do not enable it for real money until you have run small real orders and compared every response.
- Treat this adapter as a draft until you have verified it on your own account at minimum size.
- Developer notes: [`docs/brokers/fyers.md`](../brokers/fyers.md).

If something does not work, see [troubleshooting](../guides/troubleshooting.md).

