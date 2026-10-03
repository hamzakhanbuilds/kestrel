# Quick-start: Tradier

**Markets:** US stocks and ETFs  
**Adapter name in the bot:** `tradier`

> Trading involves risk, including the loss of all the money you put in. Nothing here is advice. Start in PAPER mode and, when you go live, at the smallest size ([live validation](../live-validation.md)).

## 1. Before you start

- A computer or server that stays on during market hours, with the bot installed ([install](../guides/install.md)).
- Create an access token and note your account number in the Tradier dashboard (sandbox and production are separate).

## 2. Run set-up

```bash
bot setup
```

Set-up asks, in order:

1. *LIVE or PAPER?* Choose **paper** first. Live is a deliberate step, taken only after the pre-flight passes and you type the risk acknowledgement.
2. *Broker:* type `tradier`.
3. *Credentials:* `account_id`, `token` (hidden). Secrets are typed hidden and stored in your keychain (or an owner-only file in Docker), never in `config.yaml`.
4. Your account id, the instruments to trade, a risk profile (conservative, balanced or aggressive) and the strategies to run.

Set-up verifies the broker connection and runs the pre-flight checks before saving anything. Fix every item marked FAIL and run it again.

## 3. Sessions and renewal

Tokens do not expire daily.

## 4. Paper first

Tradier's sandbox is used for PAPER mode.

Let it run for at least a few trading days, watch the dashboard, and read the daily report. Then run the live pre-flight:

```bash
bot preflight
```

## 5. Going live

Switch with `bot mode live` (or the dashboard). The bot asks for your authenticator code and refuses unless the pre-flight passes. Begin at minimum size and compare real fills with what paper showed.

## What to know about this broker

- **Verification status:** The order and balance reference pages were unavailable: run the contract suite against a sandbox account before relying on it.
- Developer notes: [`docs/brokers/tradier.md`](../brokers/tradier.md).

If something does not work, see [troubleshooting](../guides/troubleshooting.md).

