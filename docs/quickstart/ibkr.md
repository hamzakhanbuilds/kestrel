# Quick-start: Interactive Brokers

**Markets:** Stocks, ETFs, futures, options and FX worldwide  
**Adapter name in the bot:** `ibkr`

> Trading involves risk, including the loss of all the money you put in. Nothing here is advice. Start in PAPER mode and, when you go live, at the smallest size ([live validation](../live-validation.md)).

## 1. Before you start

- A computer or server that stays on during market hours, with the bot installed ([install](../guides/install.md)).
- Run TWS or IB Gateway on the same machine and enable the API in its settings. No key is needed: the connection is a local socket (ports 7496/7497 for TWS, 4001/4002 for Gateway; live/paper).

## 2. Run set-up

```bash
bot setup
```

Set-up asks, in order:

1. *LIVE or PAPER?* Choose **paper** first. Live is a deliberate step, taken only after the pre-flight passes and you type the risk acknowledgement.
2. *Broker:* type `ibkr`.
3. *Credentials:* none are typed; the connection settings are in the configuration.
4. Your account id, the instruments to trade, a risk profile (conservative, balanced or aggressive) and the strategies to run.

Set-up verifies the broker connection and runs the pre-flight checks before saving anything. Fix every item marked FAIL and run it again.

## 3. Sessions and renewal

TWS and Gateway restart daily and need a full login weekly. Configure the restart window so the bot waits through it instead of reporting an outage.

## 4. Paper first

Use an IBKR paper account (the paper ports) for PAPER mode.

Let it run for at least a few trading days, watch the dashboard, and read the daily report. Then run the live pre-flight:

```bash
bot preflight
```

## 5. Going live

Switch with `bot mode live` (or the dashboard). The bot asks for your authenticator code and refuses unless the pre-flight passes. Begin at minimum size and compare real fills with what paper showed.

## What to know about this broker

- **Verification status:** Not yet run against a real TWS/Gateway: only against a fake. Run the contract suite on a paper session first.
- The API socket is unauthenticated: it only ever listens on this machine, and the bot refuses a non-local host.
- Developer notes: [`docs/brokers/ibkr.md`](../brokers/ibkr.md).

If something does not work, see [troubleshooting](../guides/troubleshooting.md).

