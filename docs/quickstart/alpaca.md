# Quick-start: Alpaca

**Markets:** US stocks, ETFs, crypto  
**Adapter name in the bot:** `alpaca`

> Trading involves risk, including the loss of all the money you put in. Nothing here is advice. Start in PAPER mode and, when you go live, at the smallest size ([live validation](../live-validation.md)).

## 1. Before you start

- A computer or server that stays on during market hours, with the bot installed ([install](../guides/install.md)).
- Create API keys in the Alpaca dashboard (paper keys for paper trading, live keys for live).

## 2. Run set-up

```bash
bot setup
```

Set-up asks, in order:

1. *LIVE or PAPER?* Choose **paper** first. Live is a deliberate step, taken only after the pre-flight passes and you type the risk acknowledgement.
2. *Broker:* type `alpaca`.
3. *Credentials:* `key_id`, `secret` (hidden). Secrets are typed hidden and stored in your keychain (or an owner-only file in Docker), never in `config.yaml`.
4. Your account id, the instruments to trade, a risk profile (conservative, balanced or aggressive) and the strategies to run.

Set-up verifies the broker connection and runs the pre-flight checks before saving anything. Fix every item marked FAIL and run it again.

## 3. Sessions and renewal

API keys do not expire daily; rotate them if you suspect exposure.

## 4. Paper first

Alpaca has its own paper environment (`paper-api.alpaca.markets`), used for PAPER mode with your paper keys.

Let it run for at least a few trading days, watch the dashboard, and read the daily report. Then run the live pre-flight:

```bash
bot preflight
```

## 5. Going live

Switch with `bot mode live` (or the dashboard). The bot asks for your authenticator code and refuses unless the pre-flight passes. Begin at minimum size and compare real fills with what paper showed.

## What to know about this broker

- **Verification status:** Several reference pages were unavailable when the adapter was written: confirm everything against a real paper account first.
- The free IEX feed is not the full market: spreads and volumes look thinner than they are.
- Developer notes: [`docs/brokers/alpaca.md`](../brokers/alpaca.md).

If something does not work, see [troubleshooting](../guides/troubleshooting.md).

