# Quick-start: Practice crypto futures (pretend money)

**Markets:** USDT perpetual futures, from public prices  
**Adapter name in the bot:** `perps_practice`

> Trading involves risk, including the loss of all the money you put in. Nothing here is advice. Start in PAPER mode and, when you go live, at the smallest size ([live validation](../live-validation.md)).

## 1. Before you start

- A computer or server that stays on during market hours, with the bot installed ([install](../guides/install.md)).
- Nothing to create: it needs no exchange account and no key.

## 2. Run set-up

```bash
bot setup
```

Set-up asks, in order:

1. *LIVE or PAPER?* Choose **paper** first. Live is a deliberate step, taken only after the pre-flight passes and you type the risk acknowledgement.
2. *Broker:* type `perps_practice`.
3. *Credentials:* none are typed; the connection settings are in the configuration.
4. Your account id, the instruments to trade, a risk profile (conservative, balanced or aggressive) and the strategies to run.

Set-up verifies the broker connection and runs the pre-flight checks before saving anything. Fix every item marked FAIL and run it again.

## 3. Sessions and renewal

Not applicable.

## 4. Paper first

It is only a practice account: it cannot be used in LIVE mode.

## 5. Going live

There is no live mode for this one.

## What to know about this broker

- **Verification status:** A simulator tested against a fake of the public price calls, not yet against a real exchange.
- Long and short at 1x. Fees, slippage and funding are charged; USDT counts as 1 US dollar.
- Stops and targets fill only while the bot is running. Set-up and limits: [the desk](../hamza-desk.md).


If something does not work, see [troubleshooting](../guides/troubleshooting.md).

