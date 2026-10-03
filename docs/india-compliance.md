# India: SEBI retail algo framework

Tooling, not legal advice. The framework (circular of February 2025; Algo-ID tagging mandatory for brokers from 1 April 2026)
puts the registration of algorithms on the **broker** and the exchange. The rules below are what the bot enforces; what you must
do with your broker is in the checklist.

## What the bot does

| Requirement | In the bot |
|---|---|
| Every algorithmic order carries an exchange-assigned **Algo-ID** | The broker attaches it to orders from your registered API app (the adapter docs say so). The bot **refuses new entries** for a strategy that has no Algo-ID recorded under `compliance.india.algo_ids`, and writes the Algo-ID into the audit record of every order. |
| Below **10 orders per second** per exchange you are an ordinary API user; above it the strategy must be registered | The order rate is capped below that: `compliance.india.ops_per_second` (default 8, at most 9). The cap is written into the signed risk limits (`jurisdiction_ops_cap`), so the Risk Engine enforces it, and the compliance gate counts again as defence in depth. |
| Orders only from a **registered static IP** | The Live Preflight compares the public IP with `brokers[].static_ip` ([docs/india-static-ip.md](india-static-ip.md)). |
| Audit logs kept for **5 years** | `retention.audit_retention_days` defaults to 1825; a lower value is flagged as a CRITICAL problem for an Indian customer. The journal is append-only and hash-chained; nothing deletes from it. |
| The logic of each strategy must be explainable | `bot export strategy_docs` writes, for every strategy you run, its logic, every parameter in use with defaults and ranges, and the risk controls that bound it. |
| Exits are never blocked | The compliance gate refuses *entries* only. A missing Algo-ID never stops the bot closing a position: it is reported as a warning. |

```yaml
jurisdiction: IN
compliance:
  india:
    algo_ids: {trend_following: "YOUR-ALGO-ID", "*": "DEFAULT-ID-IF-YOUR-BROKER-USES-ONE"}
    ops_per_second: 8
```

## Workflow with your broker (do this before the first live session)

1. Create the broker's API app and complete the broker's API/algo onboarding and risk disclosures.
2. Whitelist your static IP(s) with the broker; set `brokers[].static_ip`.
3. Ask the broker how it treats your strategies. Below 10 orders per second the broker normally classifies you as an ordinary API user;
   if you need more, the strategy must be registered through the broker with the exchange, and the broker gives you an **Algo-ID** per strategy.
4. Record each Algo-ID under `compliance.india.algo_ids` (or `"*"` if the broker gives one ID for everything).
5. Run `bot export strategy_docs --fmt json` and keep the output with your registration papers.
6. Run `bot preflight`: static IP, license, signed limits and the rest must pass.
7. Start with PAPER, then the smallest live size ([docs/live-validation.md](live-validation.md)).

## Not verified here

- Whether each broker echoes the Algo-ID in its order responses (the unified order model has no field for it, so the bot cannot check
  that the broker really attached it; confirm with your broker's order book on the first live orders).
- Broker-specific limits on the number of whitelisted IPs and how often they can change.
- Exchange-specific details for derivatives and currency segments.

Sources checked on 2026-10-02: [Sahi](https://www.sahi.com/blogs/sebi-algo-trading-rules-2026-what-every-retail-trader-must-know-before-april),
[HDFC Sky](https://hdfcsky.com/sky-learn/algo-trading/sebi-algo-trading-rules),
[Mutwo Labs](https://mutwolabs.com/blog/sebi-algo-trading-framework-2026-broker-guide),
[AlgoIP](https://algoip.in/compliance). Secondary sources: read SEBI's circular and your broker's notice before relying on this.
