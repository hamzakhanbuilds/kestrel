# Quick-start: Crypto exchanges (CCXT: Binance and others)

**Markets:** Crypto spot  
**Adapter name in the bot:** `ccxt`

> Trading involves risk, including the loss of all the money you put in. Nothing here is advice. Start in PAPER mode and, when you go live, at the smallest size ([live validation](../live-validation.md)).

## 1. Before you start

- A computer or server that stays on during market hours, with the bot installed ([install](../guides/install.md)).
- Create an API key on the exchange with trading permission and withdrawals disabled, and restrict it to your server's IP if the exchange allows.

## 2. Run set-up

```bash
bot setup
```

Set-up asks, in order:

1. *LIVE or PAPER?* Choose **paper** first. Live is a deliberate step, taken only after the pre-flight passes and you type the risk acknowledgement.
2. *Broker:* type `ccxt`.
3. *Credentials:* `secret` (hidden), `password` (hidden). Secrets are typed hidden and stored in your keychain (or an owner-only file in Docker), never in `config.yaml`.
4. Your account id, the instruments to trade, a risk profile (conservative, balanced or aggressive) and the strategies to run.

Set-up verifies the broker connection and runs the pre-flight checks before saving anything. Fix every item marked FAIL and run it again.

## 3. Sessions and renewal

API keys do not expire daily.

## 4. Paper first

Exchanges with a sandbox/testnet use it for PAPER mode; those without (for example Kraken) use the built-in simulator.

Let it run for at least a few trading days, watch the dashboard, and read the daily report. Then run the live pre-flight:

```bash
bot preflight
```

## 5. Going live

Switch with `bot mode live` (or the dashboard). The bot asks for your authenticator code and refuses unless the pre-flight passes. Begin at minimum size and compare real fills with what paper showed.

## What to know about this broker

- **Verification status:** Never run against a real exchange: only a fake and, where configured, the Binance testnet. Spot only (no futures or margin yet).
- Developer notes: [`docs/brokers/ccxt.md`](../brokers/ccxt.md).

If something does not work, see [troubleshooting](../guides/troubleshooting.md).

