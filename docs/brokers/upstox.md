# Upstox (India: NSE/BSE cash, NSE F&O)

Adapter: `bot/brokers/upstox/` (on `restbase.py` + `india.py`). Docs read **2026-10-02** (upstox.com/developer/api-documentation:
place-order, get-order-details, rate-limiting). Anything not shown by those pages is **UNVERIFIED** (list below). Tested against a
stateful fake only; there is no order sandbox, so Upstox's PAPER mode is the internal `PaperBroker`.

## Session and compliance

* The **customer logs in** (OAuth) and gives the adapter an access token plus when it was issued; the token lapses daily
  (03:30 IST, UNVERIFIED), the adapter reports `session_expires_at` in `health()` so the OMS alerts early and blocks new
  entries. An expired token refuses `connect` with `AuthError`. No password is ever stored or automated.
* SEBI retail-algo rules: orders should come from a whitelisted static IP and below the exchange order-rate threshold. How the
  broker attaches the exchange algo id is **UNVERIFIED** (no API field was found); confirm with Upstox.
* Rate limits (docs): regular algos 10 orders/s, 500/min, **2,000 per 30 min**; standard APIs share the 2,000/30 min cap;
  exceeding may suspend access. The binding limit is the 30-minute one (~1.1/s), so the adapter uses 1.0/s with bursts of
  10 (standard) and 8 (orders), and polls every 3 s by default.

## Mapping

| Topic | Implementation |
|---|---|
| Hosts | orders `POST https://api-hft.upstox.com/v2/order/place`; everything else `api.upstox.com`; instruments from `assets.upstox.com` |
| Order reference | `tag` (no documented length limit; we send our 28-char id, `max_ref_length` 40); lookup by scanning `order/retrieve-all` (the details endpoint also accepts `tag`) |
| Order types | MARKET (with `market_protection: -1`, documented as required), LIMIT, SL, SL-M. Validity DAY/IOC only. Product CNC/NRML→`D`, MIS→`I` (MTF not mapped) |
| Statuses | `complete`→FILLED; `open`/`trigger pending`/`modify pending`/...→ACKNOWLEDGED (PARTIALLY_FILLED if filled>0); `put order req received`/`validation pending`/`open pending`→SUBMITTING; `cancelled`, `cancelled after market order`→CANCELLED; `rejected`→REJECTED; **unknown → UNKNOWN** (forces a status query) |
| Fills | **real executions** from `order/trades/get-trades-for-day` (`trade_id` is the fill id, attributed through the order's tag) |
| Positions | `portfolio/short-term-positions`, signed net quantity |
| Instrument master | gzipped JSON per exchange (`NSE`, `BSE`): equities, futures and options in the cash/F&O segments; indices and zero-lot rows skipped; lot, freeze quantity, expiry and strike from the file; `tick_size` read as **paise** (UNVERIFIED) |
| Quotes/history | polled `market-quote/quotes` (best bid/ask from depth); `historical-candle` for 1minute/30minute/day/week/month |
| Errors | 401/403 or `UDAPI100050` → `AuthError`; 400/404 → `OrderRejectedError` (code = Upstox `errorCode`); 429 → `RateLimitError`; 5xx/timeout on a mutating call → `AmbiguousError` |

## UNVERIFIED

`tag` length/charset; the full status appendix; `tick_size` unit; response shapes of retrieve-all, trades-for-day, positions,
funds and quotes; token lifetime; algo-id mechanics; whether `order/details?tag=` returns one order or a list; the
`PUT /v2/order/modify` body (assumed to need order_type, quantity, validity, price, trigger_price).
