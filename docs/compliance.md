# Compliance tools

Hooks and exports, not legal advice. Configuration lives under `compliance:` and `jurisdiction:` in `config.yaml`.

| Area | What it does | Details |
|---|---|---|
| India | Algo-ID on every order, order rate below the self-registration threshold, static IP, 5-year audit retention, strategy documents | [india-compliance.md](india-compliance.md), [india-static-ip.md](india-static-ip.md) |
| United States | intraday-margin minimum equity (and the legacy day-trader rule where a broker still applies it), short-sale and price-band awareness, wash-sale tags | [us-compliance.md](us-compliance.md) |
| EU / UK | retail product eligibility: a blocklist (`compliance.eu_uk.product_blocklist`) that also grows when a broker rejects an order as not available to retail clients | below |
| Restricted markets | an exchange whose rule pack says day trading is prohibited (the China Stock Connect pack) is refused for entries unless you enable it in `compliance.restricted.allow` | below |
| All | audit trail (CSV/JSON), tax lots (CSV/JSON), strategy documents, retention check | `bot export audit_trail|tax_lots|strategy_docs --fmt csv|json` or the dashboard's *Compliance exports* |

## How the gate treats orders

The OMS calls the compliance gate for every order after the Risk Engine's approval. **Entries** that break a rule, or whose check fails,
are refused with a reason. **Exits, stops and flatten orders are never blocked**: a position must always be closable. A rule they would
break is reported as a warning. See `bot/compliance/gate.py`.

## EU and UK

Retail clients may not be able to trade some products (for example complex ETFs and derivatives without a Key Information Document).
Set `compliance.eu_uk.product_blocklist` to instrument keys or symbols you must not trade. When a broker rejects an order with an
eligibility reason (the phrases are configurable), the instrument is added to a persisted blocklist and you get an alert.

## Restricted markets

A venue where a position bought today cannot be sold today cannot be protected on its entry day, which breaks the bot's rule that every
position has a protective stop. The bundled `china` pack describes Shanghai and Shenzhen Stock Connect (no day trading, a 10 % daily
price limit, T+1 settlement, long-only; **verify every figure** with your broker). Entries there are refused unless you list the
exchange under `compliance.restricted.allow`, which is you saying you accept the missing day-one protection.

## Audit trail

`audit_trail` lists orders (with their compliance tags), their modifications and cancels, fills, risk decisions with their inputs and
sizing, AI verdicts, parameter and strategy-version changes, kill-switch and breaker events, reconciliation and configuration changes.
Every row has its place in the journal's hash chain; the JSON export says whether the whole chain still verifies. Credentials are
redacted on the way out.
