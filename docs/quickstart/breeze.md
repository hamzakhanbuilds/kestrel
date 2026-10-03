# Quick-start: ICICI Direct (Breeze)

**Markets:** NSE cash, NSE F&O  
**Adapter name in the bot:** `breeze`

> Trading involves risk, including the loss of all the money you put in. Nothing here is advice. Start in PAPER mode and, when you go live, at the smallest size ([live validation](../live-validation.md)).

## 1. Before you start

- A computer or server that stays on during market hours, with the bot installed ([install](../guides/install.md)).
- Create a Breeze app (app key and secret key) and complete the daily login to obtain a session token.
- A **static IP address** registered with your broker ([how to get one](../india-static-ip.md)). The broker rejects API orders from any other address, and the live pre-flight checks it.
- Your exchange **Algo-ID** for each strategy, if your broker issues one ([India compliance](../india-compliance.md)).

## 2. Run set-up

```bash
bot setup
```

Set-up asks, in order:

1. *LIVE or PAPER?* Choose **paper** first. Live is a deliberate step, taken only after the pre-flight passes and you type the risk acknowledgement.
2. *Broker:* type `breeze`.
3. *Credentials:* `app_key`, `secret_key` (hidden), `session_token` (hidden), `token_issued_at`. Secrets are typed hidden and stored in your keychain (or an owner-only file in Docker), never in `config.yaml`.
4. Your account id, the instruments to trade, a risk profile (conservative, balanced or aggressive) and the strategies to run.

Set-up verifies the broker connection and runs the pre-flight checks before saving anything. Fix every item marked FAIL and run it again.

## 3. Sessions and renewal

The session token's lifetime is not stated by ICICI; the bot assumes 06:00 IST next day. Log in each trading day.

## 4. Paper first

No order sandbox: PAPER mode uses the built-in simulator.

Let it run for at least a few trading days, watch the dashboard, and read the daily report. Then run the live pre-flight:

```bash
bot preflight
```

## 5. Going live

Switch with `bot mode live` (or the dashboard). The bot asks for your authenticator code and refuses unless the pre-flight passes. Begin at minimum size and compare real fills with what paper showed.

## What to know about this broker

- **Verification status:** Checksum format and several field names are UNVERIFIED. Verify with a small real order.
- No market orders are allowed (the bot uses marketable limits) and a plain stop-market is not available: protective stops use a stop-limit with a wide limit.
- Hard limits: 100 calls per minute and 5,000 per day; the bot counts them and stops reading at 4,700.
- No historical data through this adapter: use another data source for history.
- Developer notes: [`docs/brokers/breeze.md`](../brokers/breeze.md).

If something does not work, see [troubleshooting](../guides/troubleshooting.md).

