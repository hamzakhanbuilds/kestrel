# Quick-start: Zerodha (Kite Connect)

**Markets:** NSE / BSE cash, NSE F&O, MCX  
**Adapter name in the bot:** `zerodha`

> Trading involves risk, including the loss of all the money you put in. Nothing here is advice. Start in PAPER mode and, when you go live, at the smallest size ([live validation](../live-validation.md)).

## 1. Before you start

- A computer or server that stays on during market hours, with the bot installed ([install](../guides/install.md)).
- Create a Kite Connect app at developers.kite.trade; note its API key and API secret. `bot auth` / the login link gives you a one-time `request_token`.
- A **static IP address** registered with your broker ([how to get one](../india-static-ip.md)). The broker rejects API orders from any other address, and the live pre-flight checks it.
- Your exchange **Algo-ID** for each strategy, if your broker issues one ([India compliance](../india-compliance.md)).

## 2. Run set-up

```bash
bot setup
```

Set-up asks, in order:

1. *LIVE or PAPER?* Choose **paper** first. Live is a deliberate step, taken only after the pre-flight passes and you type the risk acknowledgement.
2. *Broker:* type `zerodha`.
3. *Credentials:* `api_key`, `access_token` (hidden). Secrets are typed hidden and stored in your keychain (or an owner-only file in Docker), never in `config.yaml`.
4. Your account id, the instruments to trade, a risk profile (conservative, balanced or aggressive) and the strategies to run.

Set-up verifies the broker connection and runs the pre-flight checks before saving anything. Fix every item marked FAIL and run it again.

## 3. Sessions and renewal

You log in at Zerodha every trading day (the access token expires at 06:00 IST next day). The bot warns 30 minutes before and stops opening new positions once the session has expired; stops already at the broker are unaffected.

## 4. Paper first

Zerodha has no paper environment: PAPER mode uses the bot's built-in simulator.

Let it run for at least a few trading days, watch the dashboard, and read the daily report. Then run the live pre-flight:

```bash
bot preflight
```

## 5. Going live

Switch with `bot mode live` (or the dashboard). The bot asks for your authenticator code and refuses unless the pre-flight passes. Begin at minimum size and compare real fills with what paper showed.

## What to know about this broker

- **Verification status:** Tested against a stateful fake of the documented API. Verify with one small real order before relying on it.
- Equity is approximated (Kite has no net-liquidation figure); compare the bot's equity with the Kite console.
- 10 orders per second is the broker's limit for unregistered algos; the bot stays at 8 or fewer.
- Developer notes: [`docs/brokers/zerodha.md`](../brokers/zerodha.md).

If something does not work, see [troubleshooting](../guides/troubleshooting.md).

