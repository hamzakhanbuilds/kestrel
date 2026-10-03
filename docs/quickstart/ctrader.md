# Quick-start: cTrader

**Markets:** FX (demo and live)  
**Adapter name in the bot:** `ctrader`

> Trading involves risk, including the loss of all the money you put in. Nothing here is advice. Start in PAPER mode and, when you go live, at the smallest size ([live validation](../live-validation.md)).

## 1. Before you start

- A computer or server that stays on during market hours, with the bot installed ([install](../guides/install.md)).
- Create an application in the cTrader Open API portal (client id and secret), authorise your account, and note the access token and your cTID account id.

## 2. Run set-up

```bash
bot setup
```

Set-up asks, in order:

1. *LIVE or PAPER?* Choose **paper** first. Live is a deliberate step, taken only after the pre-flight passes and you type the risk acknowledgement.
2. *Broker:* type `ctrader`.
3. *Credentials:* `connection`, `client_id`, `client_secret` (hidden), `access_token` (hidden), `ctid_account_id`. Secrets are typed hidden and stored in your keychain (or an owner-only file in Docker), never in `config.yaml`.
4. Your account id, the instruments to trade, a risk profile (conservative, balanced or aggressive) and the strategies to run.

Set-up verifies the broker connection and runs the pre-flight checks before saving anything. Fix every item marked FAIL and run it again.

## 3. Sessions and renewal

Tokens are renewed through the Open API; check expiry in the bot's status.

## 4. Paper first

Use a cTrader demo account for PAPER mode.

Let it run for at least a few trading days, watch the dashboard, and read the daily report. Then run the live pre-flight:

```bash
bot preflight
```

## 5. Going live

Switch with `bot mode live` (or the dashboard). The bot asks for your authenticator code and refuses unless the pre-flight passes. Begin at minimum size and compare real fills with what paper showed.

## What to know about this broker

- **Verification status:** Never run against a live server. The account must be a netting account: the bot refuses hedging accounts.
- Developer notes: [`docs/brokers/ctrader.md`](../brokers/ctrader.md).

If something does not work, see [troubleshooting](../guides/troubleshooting.md).

