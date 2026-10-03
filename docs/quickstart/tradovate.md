# Quick-start: Tradovate

**Markets:** CME-group futures  
**Adapter name in the bot:** `tradovate`

> Trading involves risk, including the loss of all the money you put in. Nothing here is advice. Start in PAPER mode and, when you go live, at the smallest size ([live validation](../live-validation.md)).

## 1. Before you start

- A computer or server that stays on during market hours, with the bot installed ([install](../guides/install.md)).
- In Tradovate create an API application (`cid`, `sec`); log in to obtain an access token and its expiry; list the contracts to trade (name to exchange).

## 2. Run set-up

```bash
bot setup
```

Set-up asks, in order:

1. *LIVE or PAPER?* Choose **paper** first. Live is a deliberate step, taken only after the pre-flight passes and you type the risk acknowledgement.
2. *Broker:* type `tradovate`.
3. *Credentials:* `access_token` (hidden), `token_expires_at`, `symbols`, `md_access_token` (hidden). Secrets are typed hidden and stored in your keychain (or an owner-only file in Docker), never in `config.yaml`.
4. Your account id, the instruments to trade, a risk profile (conservative, balanced or aggressive) and the strategies to run.

Set-up verifies the broker connection and runs the pre-flight checks before saving anything. Fix every item marked FAIL and run it again.

## 3. Sessions and renewal

Tokens last 80 minutes: the bot renews them automatically (the password is never stored). Only two concurrent sessions are allowed: do not log in elsewhere with the same user.

## 4. Paper first

Tradovate's demo environment is used for PAPER mode.

Let it run for at least a few trading days, watch the dashboard, and read the daily report. Then run the live pre-flight:

```bash
bot preflight
```

## 5. Going live

Switch with `bot mode live` (or the dashboard). The bot asks for your authenticator code and refuses unless the pre-flight passes. Begin at minimum size and compare real fills with what paper showed.

## What to know about this broker

- **Verification status:** Tested against a fake only.
- The REST API has no quotes or charts: you need another data provider for futures prices.
- Developer notes: [`docs/brokers/tradovate.md`](../brokers/tradovate.md).

If something does not work, see [troubleshooting](../guides/troubleshooting.md).

