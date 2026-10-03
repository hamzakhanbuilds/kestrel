# Quick-start: Kotak Neo

**Markets:** NSE / BSE cash, NSE F&O  
**Adapter name in the bot:** `kotakneo`

> Trading involves risk, including the loss of all the money you put in. Nothing here is advice. Start in PAPER mode and, when you go live, at the smallest size ([live validation](../live-validation.md)).

## 1. Before you start

- A computer or server that stays on during market hours, with the bot installed ([install](../guides/install.md)).
- Create the API app in the Neo dashboard (consumer key); log in with TOTP then MPIN to obtain the trade token, `sid` and the `baseUrl` returned by the login call.
- A **static IP address** registered with your broker ([how to get one](../india-static-ip.md)). The broker rejects API orders from any other address, and the live pre-flight checks it.
- Your exchange **Algo-ID** for each strategy, if your broker issues one ([India compliance](../india-compliance.md)).

## 2. Run set-up

```bash
bot setup
```

Set-up asks, in order:

1. *LIVE or PAPER?* Choose **paper** first. Live is a deliberate step, taken only after the pre-flight passes and you type the risk acknowledgement.
2. *Broker:* type `kotakneo`.
3. *Credentials:* `consumer_key` (hidden), `trade_token` (hidden), `sid`, `base_url`, `ucc`, `state_file`, `token_issued_at`. Secrets are typed hidden and stored in your keychain (or an owner-only file in Docker), never in `config.yaml`.
4. Your account id, the instruments to trade, a risk profile (conservative, balanced or aggressive) and the strategies to run.

Set-up verifies the broker connection and runs the pre-flight checks before saving anything. Fix every item marked FAIL and run it again.

## 3. Sessions and renewal

Lifetime is not documented; the bot uses the token's own expiry when readable, else the next IST midnight. After any change of static IP you need a new session.

## 4. Paper first

No order sandbox: PAPER mode uses the built-in simulator.

Let it run for at least a few trading days, watch the dashboard, and read the daily report. Then run the live pre-flight:

```bash
bot preflight
```

## 5. Going live

Switch with `bot mode live` (or the dashboard). The bot asks for your authenticator code and refuses unless the pre-flight passes. Begin at minimum size and compare real fills with what paper showed.

## What to know about this broker

- **Verification status:** Field names beyond the documented ones are UNVERIFIED. Verify with a small real order.
- The Kotak order API has no client reference field, so the bot keeps a write-ahead state file (`state_file`). Keep it on durable storage: if it is lost, earlier orders appear without a reference and reconciliation flags them.
- Two static IPs are allowed and can be changed once every 7 days.
- Developer notes: [`docs/brokers/kotakneo.md`](../brokers/kotakneo.md).

If something does not work, see [troubleshooting](../guides/troubleshooting.md).

