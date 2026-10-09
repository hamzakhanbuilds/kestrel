# ICICI Direct Breeze (India: NSE cash, NSE F&O)

Adapter: `bot/brokers/breeze/` (on `restbase.py` + `india.py`; `RestClient` gained a `signer` hook for the per-request checksum).
Docs read **2026-10-02** (api.icicidirect.com/breezeapi/documents). Tested against a stateful fake only; PAPER mode is the
internal `PaperBroker`. **This is the most constrained Indian API; read the limits before enabling it.**

## Limits that shape the adapter

* **No market orders** (SEBI) — `MARKET` is refused before any call. Use marketable limits (the OMS already does for entries).
  Order types are `limit` and `stoploss` only, so a **stop-market is not available**: STOP_LIMIT maps to `stoploss`
  (`price` = limit, `stoploss` = trigger); a plain STOP is refused. The OMS must use a stop-limit with a wide limit, or a synthetic stop.
* **100 calls/minute and 5,000 calls/day**; 10 order actions/second. The adapter paces at ~1.5 calls/s, counts calls per IST
  day, **refuses reads (funds, positions, quotes) after 4,700**, and keeps the last 300 for order actions and order-book queries.
  `health()` reports `calls_today`. Polling defaults to 10 s; use the OMS `poll`/reconciliation intervals accordingly.
* `product` is the **segment** (cash/futures/options/btst): CNC ↔ cash, NRML ↔ futures/options; **MIS is refused**.
* Orders only from a **registered static IP**. Session token lifetime is not stated; the adapter assumes 06:00 IST next day.
* The order list takes an exchange and a date range (≤10 days): the adapter queries NSE and NFO for today (2 calls per scan).

## Mapping

| Topic | Implementation |
|---|---|
| Auth | `X-AppKey`, `X-SessionToken`, `X-Timestamp` (UTC, 0 ms), `X-Checksum` = `"token " + SHA256(timestamp + exact JSON body + secret)` (the `token ` prefix is from memory of the SDK: UNVERIFIED). GET requests carry a JSON body |
| Order reference | `user_remark` (alphanumerics only; `max_ref_length` 20); lookup scans today's orders |
| Statuses | Executed→FILLED; Partially Executed→PARTIALLY_FILLED; Ordered/Queued→ACKNOWLEDGED; Requested→SUBMITTING; Cancelled/Expired/Partially Executed And Expired/Cancelled→CANCELLED; Rejected; **Freezed/other→UNKNOWN** |
| Fills | **derived** from executed quantity (qty − pending − cancelled) per order; each slice's price from the change in cumulative cost; remembered in memory. After a restart a part-filled order is re-reported as one cumulative fill → the OMS flags an overfill and a human resolves (same trade-off as Tradier) |
| Errors | HTTP 200 + `Status != 200`: session/token/checksum words → `AuthError`; API-limit words → `RateLimitError`; **any other error on a mutating call → `AmbiguousError`** (the body cannot tell validation from system errors; the OMS then queries by remark); on a read → `TransientError` |
| Quotes | one `GET /quotes` per instrument (counts toward the daily cap) |
| History | `GET /historicalcharts` (docs read 2026-10-03): 1minute, 5minute, 30minute and 1day bars, requested in chunks (the page limit is not documented); row times are exchange-local and read as IST bar starts (UNVERIFIED: a late reading only delays a bar). Every call counts against the 5,000/day budget |
| Funds | equity = `total_bank_balance`; margin used = `block_by_trade_balance`; available = `allocated_equity − block_by_trade_equity` (semantics UNVERIFIED) |
| Security master | `SecurityMaster.zip`: `NSEScripMaster.txt` (equity series EQ) and `FONSEScripMaster.txt` (FUT/OPT). ICICI's own short stock code is what orders use; the neutral symbol is the NSE symbol |

## UNVERIFIED

Checksum header format (`token ` prefix) and session-token handling; master column names (`ShortName`, `ExchangeCode`, `Series`,
`Lotsize`/`LotSize`, `TickSize`, `InstrumentName`, `ExpiryDate` `dd-Mon-yyyy`, `StrikePrice`, `OptionType`); `user_remark` length;
whether `Status`/`Error` carry the codes assumed; the trade-list shape (unused); order-list date format and timestamps;
`stoploss`/`validity_date` semantics; quote response shape (list vs object); funds semantics; token lifetime.

## Quote freshness
Breeze quotes are polled (`poll_seconds`, default 10). The Risk Engine refuses entries on a quote older than `market_data.stale_quote_seconds` (default 5), so with the defaults about half of all entries on Breeze are refused as stale. Raise the limit for the Indian exchanges (`market_data.stale_quote_overrides: {XNSE: 12, XBOM: 12}`) or lower `poll_seconds` within the broker's rate limit. This could not be checked against a live account.
