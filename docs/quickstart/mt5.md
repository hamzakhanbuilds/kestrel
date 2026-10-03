# Quick-start: MetaTrader 5

**Markets:** FX with any MT5 broker  
**Adapter name in the bot:** `mt5`

> Trading involves risk, including the loss of all the money you put in. Nothing here is advice. Start in PAPER mode and, when you go live, at the smallest size ([live validation](../live-validation.md)).

## 1. Before you start

- A computer or server that stays on during market hours, with the bot installed ([install](../guides/install.md)).
- MetaTrader 5 has no network API: run `tools/mt5_bridge.py` on the Windows machine with the terminal (it listens on the loopback address and needs a bearer token you choose), then give the bot the bridge address and a magic number that marks its orders.

## 2. Run set-up

```bash
bot setup
```

Set-up asks, in order:

1. *LIVE or PAPER?* Choose **paper** first. Live is a deliberate step, taken only after the pre-flight passes and you type the risk acknowledgement.
2. *Broker:* type `mt5`.
3. *Credentials:* `bridge`, `magic`. Secrets are typed hidden and stored in your keychain (or an owner-only file in Docker), never in `config.yaml`.
4. Your account id, the instruments to trade, a risk profile (conservative, balanced or aggressive) and the strategies to run.

Set-up verifies the broker connection and runs the pre-flight checks before saving anything. Fix every item marked FAIL and run it again.

## 3. Sessions and renewal

The terminal must stay logged in; the bridge is the only thing the bot talks to.

## 4. Paper first

Use a broker demo account for PAPER mode.

Let it run for at least a few trading days, watch the dashboard, and read the daily report. Then run the live pre-flight:

```bash
bot preflight
```

## 5. Going live

Switch with `bot mode live` (or the dashboard). The bot asks for your authenticator code and refuses unless the pre-flight passes. Begin at minimum size and compare real fills with what paper showed.

## What to know about this broker

- **Verification status:** The reference bridge is tested only against a fake package, never a real terminal.
- Hedging accounts are refused; volume changes are not supported (the bot cancels and re-places).
- Developer notes: [`docs/brokers/mt5.md`](../brokers/mt5.md).

If something does not work, see [troubleshooting](../guides/troubleshooting.md).

