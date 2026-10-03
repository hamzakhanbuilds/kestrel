# India: static IP for API orders

Since SEBI's retail algo framework (circular of February 2025, mandatory for brokers from 1 April 2026) a broker accepts API
orders only from an IP address you have registered with it. Orders from any other address are rejected. Most brokers take one
or two addresses (check yours: some limit how often they can be changed, for example once every seven days, and need a new
session after a change).

The bot checks this at every LIVE start: the **Live Preflight** compares the machine's public IP with the address in
`config.yaml` (`brokers[].static_ip`) and refuses to start trading on a mismatch.

```yaml
brokers:
  - {name: kite, adapter: zerodha, account_id: "AB1234", static_ip: "203.0.113.7", instruments: ["XNSE:RELIANCE"]}
```

## Getting a static IP

| Option | Notes |
|---|---|
| A VPS with a fixed or reserved IP (cloud providers call it an *Elastic IP*, *static external IP*, *reserved IP* or *floating IP*) | the usual choice: a small Linux server in India or nearby, running the bot in Docker (`deploy/`). Prices and regional availability change: check the provider's current terms. |
| A home or office connection with a static IP from your ISP | cheapest if the ISP offers it; a *dynamic* address that changes on reconnect will break trading until you update the broker. |
| A mobile hotspot or VPN with a shared address | **not suitable**: the address is not yours and not stable. |

Rules of thumb: put the dashboard behind HTTPS and the `dashboard.ip_allowlist`; keep the server's clock synchronised (the bot checks
NTP drift at start and hourly); register the address with the broker **before** the first live session; after any change of address,
update both the broker and `static_ip`.

## What the bot cannot know

Whether your broker has actually whitelisted the address. The preflight verifies the address the bot *runs from*; a rejection from
the broker at order time is reported as an alert and the order is never retried blindly.

Sources checked on 2026-10-02 (secondary summaries; confirm against SEBI's circular and your broker's notice):
[Sahi](https://www.sahi.com/blogs/sebi-algo-trading-rules-2026-what-every-retail-trader-must-know-before-april),
[HDFC Sky](https://hdfcsky.com/sky-learn/algo-trading/sebi-algo-trading-rules),
[Tradejini](https://www.tradejini.com/blogs/what-sebis-new-algo-trading-rules-mean-for-you).
