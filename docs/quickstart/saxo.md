# Quick-start: Saxo Bank

**Markets:** Stocks and ETFs, FX spot, futures  
**Adapter name in the bot:** `saxo`

> Trading involves risk, including the loss of all the money you put in. Nothing here is advice. Start in PAPER mode and, when you go live, at the smallest size ([live validation](../live-validation.md)).

## 1. Before you start

- A computer or server that stays on during market hours, with the bot installed ([install](../guides/install.md)).
- Create an app in the Saxo developer portal and complete OAuth outside the bot; supply the access token and its expiry, and the instruments to trade.

## 2. Run set-up

```bash
bot setup
```

Set-up asks, in order:

1. *LIVE or PAPER?* Choose **paper** first. Live is a deliberate step, taken only after the pre-flight passes and you type the risk acknowledgement.
2. *Broker:* type `saxo`.
3. *Credentials:* `access_token` (hidden), `token_expires_at`, `symbols`. Secrets are typed hidden and stored in your keychain (or an owner-only file in Docker), never in `config.yaml`.
4. Your account id, the instruments to trade, a risk profile (conservative, balanced or aggressive) and the strategies to run.

Set-up verifies the broker connection and runs the pre-flight checks before saving anything. Fix every item marked FAIL and run it again.

## 3. Sessions and renewal

The bot's refresh job renews the token; an expired token blocks calls.

## 4. Paper first

Saxo's simulation gateway is used for PAPER mode.

Let it run for at least a few trading days, watch the dashboard, and read the daily report. Then run the live pre-flight:

```bash
bot preflight
```

## 5. Going live

Switch with `bot mode live` (or the dashboard). The bot asks for your authenticator code and refuses unless the pre-flight passes. Begin at minimum size and compare real fills with what paper showed.

## What to know about this broker

- **Verification status:** The least verified adapter: most response shapes are unconfirmed. Run it on the simulation gateway and compare every response before touching live.
- You list the instruments to trade; the bot does not discover them.
- Developer notes: [`docs/brokers/saxo.md`](../brokers/saxo.md).

If something does not work, see [troubleshooting](../guides/troubleshooting.md).

