# Quick-start: Upstox

**Markets:** NSE / BSE cash, NSE F&O  
**Adapter name in the bot:** `upstox`

> Trading involves risk, including the loss of all the money you put in. Nothing here is advice. Start in PAPER mode and, when you go live, at the smallest size ([live validation](../live-validation.md)).

## 1. Before you start

- A computer or server that stays on during market hours, with the bot installed ([install](../guides/install.md)).
- Create an app in the Upstox developer console and complete the OAuth login to obtain an access token.
- A **static IP address** registered with your broker ([how to get one](../india-static-ip.md)). The broker rejects API orders from any other address, and the live pre-flight checks it.
- Your exchange **Algo-ID** for each strategy, if your broker issues one ([India compliance](../india-compliance.md)).

## 2. Run set-up

```bash
bot setup
```

Set-up asks, in order:

1. *LIVE or PAPER?* Choose **paper** first. Live is a deliberate step, taken only after the pre-flight passes and you type the risk acknowledgement.
2. *Broker:* type `upstox`.
3. *Credentials:* `access_token` (hidden), `token_issued_at`. Secrets are typed hidden and stored in your keychain (or an owner-only file in Docker), never in `config.yaml`.
4. Your account id, the instruments to trade, a risk profile (conservative, balanced or aggressive) and the strategies to run.

Set-up verifies the broker connection and runs the pre-flight checks before saving anything. Fix every item marked FAIL and run it again.

## 3. Sessions and renewal

The access token lapses daily; you log in again each trading day. The bot reports the expiry early and blocks new entries once it has passed.

## 4. Paper first

No order sandbox: PAPER mode uses the built-in simulator.

Let it run for at least a few trading days, watch the dashboard, and read the daily report. Then run the live pre-flight:

```bash
bot preflight
```

## 5. Going live

Switch with `bot mode live` (or the dashboard). The bot asks for your authenticator code and refuses unless the pre-flight passes. Begin at minimum size and compare real fills with what paper showed.

## What to know about this broker

- **Verification status:** Docs partly read; response shapes UNVERIFIED. Verify with a small real order.
- Rate limit: 2,000 requests per 30 minutes is the binding cap (about one per second).
- Developer notes: [`docs/brokers/upstox.md`](../brokers/upstox.md).

If something does not work, see [troubleshooting](../guides/troubleshooting.md).

