# Privacy Notice

> Template for a lawyer to review. Adapt to the seller's company, jurisdictions and processors.

**Principle:** the software runs on **your** machine. Your broker credentials, orders, positions and journal stay there.

## What the software stores locally
Journal database (orders, fills, risk decisions, audit trail), configuration, signed risk limits, license file, logs (secrets are
redacted). Secrets are held in the operating system's key store, not in files.

## What leaves your machine
* **Nothing by default.** Telemetry is **opt-in only**, off until you switch it on, and you can switch it off at any time.
* If you opt in, only anonymous technical data is sent: product version, platform, error codes and counts, adapter names, crash
  signatures. Never credentials, account numbers, balances, positions, orders, instrument-level trades, or free text.
  Run `bot telemetry preview` to see the complete list of fields it would send, and `bot telemetry status` to see whether it is on.
  It needs `telemetry.enabled: true` and an https `telemetry.endpoint` in `config.yaml`; with either missing nothing is sent.
* **Trade sharing for beta testers (optional, off unless you run `bot share on` with an invite):** closed trades (symbol, side,
  quantity, prices, times), their profit or loss and costs, and paper or live go to the person who invited you. Never
  credentials, account numbers, balances, open positions, orders or free text. See [beta-tester monitoring](beta-monitoring.md).
* **Your broker and data vendors** receive the requests the software makes on your behalf, under your account with them.
* **AI features (optional, Pro tier):** if you enable them, the prompts you configure are sent to the AI provider you chose, using
  your own API key. Prompts contain market context and strategy summaries; account identifiers and secrets are removed before
  sending. You can leave this disabled.
* **Telegram (optional):** alert and report messages go to the bot chat you configure.
* **Licensing:** license files are verified offline. No license server is contacted.

## Seller-side data
The seller keeps the details needed to issue and support your license: customer name or ID, contact email, payment records, license
history and the hashed machine fingerprint you supply. Retention and legal bases: [seller to complete].

## Your choices
Opt out of telemetry, delete local data by uninstalling and deleting the data folder, ask the seller for access to or deletion of
the data they hold about you: [seller contact].
