# Quick-start: Built-in paper trading (no broker)

**Markets:** Any market the bot has rules for  
**Adapter name in the bot:** `paper`

> Trading involves risk, including the loss of all the money you put in. Nothing here is advice. Start in PAPER mode and, when you go live, at the smallest size ([live validation](../live-validation.md)).

## 1. Before you start

- A computer or server that stays on during market hours, with the bot installed ([install](../guides/install.md)).
- Nothing to create: the simulator needs no account.

## 2. Run set-up

```bash
bot setup
```

Set-up asks, in order:

1. *LIVE or PAPER?* Choose **paper** first. Live is a deliberate step, taken only after the pre-flight passes and you type the risk acknowledgement.
2. *Broker:* type `paper`.
3. *Credentials:* none are typed; the connection settings are in the configuration.
4. Your account id, the instruments to trade, a risk profile (conservative, balanced or aggressive) and the strategies to run.

Set-up verifies the broker connection and runs the pre-flight checks before saving anything. Fix every item marked FAIL and run it again.

## 3. Sessions and renewal

Not applicable.

## 4. Paper first

This is PAPER mode: simulated fills against the quotes you give it, with the same Risk Engine, stops and journal as LIVE.

Let it run for at least a few trading days, watch the dashboard, and read the daily report. Then run the live pre-flight:

```bash
bot preflight
```

## 5. Going live

Switch with `bot mode live` (or the dashboard). The bot asks for your authenticator code and refuses unless the pre-flight passes. Begin at minimum size and compare real fills with what paper showed.

## What to know about this broker

- **Verification status:** A simulator: it shows that your set-up works, not what a real market would have done.


If something does not work, see [troubleshooting](../guides/troubleshooting.md).

