# United States

Tooling, not legal advice.

## Pattern day trader rule: replaced

FINRA replaced Rule 4210's day-trading margin provisions with an **intraday margin standard**: the SEC approved the amendments in
April 2026 and they took effect on 4 June 2026. The "pattern day trader" designation, the four-day-trades-in-five-days test and the
25,000 minimum are gone; a **2,000 minimum equity** applies to margin accounts that use leverage. Brokers have until 20 October 2027 to
implement the new standard, so a broker may still apply the old rule for a while.

In the bot (`compliance.us`):

- `min_margin_equity` (default 2,000): a **margin** entry is refused when the account's equity is lower (or unknown). Cash purchases
  are unaffected.
- `legacy_pdt` (default off): switch it on if your broker still applies the old rule. Then a further margin entry is refused once three day
  trades are on the books in the last seven days and equity is below `legacy_pdt_equity` (default 25,000). The count is conservative:
  seven calendar days always cover five sessions, so it can over-count and never under-count.
- Exits are never blocked.

## Short-sale restriction and limit-up / limit-down

The rule pack carries the rules (short selling allowed or restricted, price bands). The Risk Engine blocks a short entry while the
short-sale restriction is in force for an instrument and keeps orders inside the price band; both depend on the market state the
data source supplies (`MarketState.ssr_active`, halts, bands). The bot does not ship a market-data source that reports halts and
restrictions: with none connected they are treated as not in force. Connect a source or check your broker's restricted lists.

## Wash sales

`bot export tax_lots` tags a **loss** as `wash_sale_candidate` when the same instrument was bought within 30 days before or after it was
realised. Whether a different security is "substantially identical" is a question for your tax adviser; the tag is a prompt, not a ruling.

Sources checked on 2026-10-02: [FINRA](https://www.finra.org/compliance-tools/weekly-archive/04152026),
[WilmerHale](https://www.wilmerhale.com/en/insights/client-alerts/20260423-sec-approves-amendments-to-finra-rule-4210-replacing-day-trading-margin-requirements-with-a-modernized-intraday-margin-standard),
[King & Spalding](https://www.kslaw.com/news-and-insights/finra-adopts-sweeping-changes-to-margin-requirements-for-day-trading).
