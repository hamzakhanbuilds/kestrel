# FAQ

**Will this make money?**
No one can promise that and this product does not. It executes rules you choose, with limits you set. Results depend on the market,
your settings and luck, and you can lose all the money you trade. Past results (including every report and backtest here) do not
predict future results.

**Is it advice?**
No. See the [disclaimer](../disclaimer.md).

**Does it trade by itself?**
Yes, inside the limits you set, in the mode you chose. LIVE trades real money. PAPER simulates. You can freeze or flatten at any time.

**Why is LIVE the default?**
So that nobody thinks they are testing when they are not. Going live still requires the pre-flight to pass and a typed
acknowledgement, and the dashboard shows the mode permanently.

**Where are my broker keys stored?**
In your operating system's keychain (desktop) or in owner-only files under `secrets/` (Docker). Never in `config.yaml`, logs or the
image. The AI assistant, if you turn it on, never sees them.

**Does it send my data anywhere?**
No telemetry unless you opt in, and then only what the opt-in screen lists. See the [privacy notice](../privacy.md). Your journal stays
on your machine.

**Can the AI change my risk limits or place orders?**
No. It is advisory. Limits are signed and the AI layer cannot read the signing keys or write the limits file; its suggestions need your
approval, and a command it prepares needs your confirmation.

**What if my computer or internet dies?**
Stops placed at the broker remain in force. When the bot returns it reconciles with the broker, checks every position has a stop,
and only then trades. Where a broker does not support exchange-held stops the bot keeps the stop itself, which does not protect you
while it is offline: the quick-start for your broker says which case applies.

**Which brokers are supported?** See the [quick-starts](../index.md). Each page states honestly how well that adapter has been verified;
several have only been tested against a simulation of the broker's documented API, which is why you validate at minimum size first.

**Do I need a static IP?** In India, yes: brokers accept API orders only from addresses you have registered. See
[India: static IP](../india-static-ip.md).

**Can I run it on my phone?** No. Run it on a computer or server, and use the dashboard or Telegram from your phone.

**How do I stop everything right now?** The dashboard's *Flatten* button, `bot flatten`, Telegram `/kill`, or the keyboard hotkey. Use
*Freeze* (`bot freeze`) to stop new orders without closing positions.

**How do I update?** [Updates and rollback](updates.md).

**Tax?** The tax-lot export (`bot export tax_lots`) is a record for your adviser, not tax advice.
