# DhanHQ v2 (India: NSE/BSE cash, NSE F&O)

Adapter: `bot/brokers/dhan/` (on `restbase.py` + `india.py`). Docs read **2026-10-02** (dhanhq.co/docs/v2: orders, annexure,
portfolio, funds, instruments, market-quote, historical-data) — the best-documented of the Indian brokers. Tested against a
stateful fake only; PAPER mode is the internal `PaperBroker`.

## Session and compliance

* The customer generates a JWT access token (+ client id) in Dhan's console; the adapter reads its `exp` for
  `session_expires_at`. An expired token refuses `connect` (`AuthError`); DH-901 from the server → `AuthError`. No password stored.
* Order placement requires a **whitelisted static IP** (documented). Documented quote limit: **1 request/second**, up to 1,000
  instruments per request (the adapter's `quotes` bucket). Order/other limits are not published (DH-904 exists); adapter default 5/s.

## Mapping

| Topic | Implementation |
|---|---|
| Order reference | `correlationId` (documented max **30 chars** → `max_ref_length` 30); lookup by **`GET /orders/external/{id}`** (not-found treated as DH-905/404) |
| Order types | LIMIT, MARKET, STOP_LOSS (stop-limit), STOP_LOSS_MARKET; DAY/IOC; CNC / INTRADAY(MIS) / MARGIN(NRML). CO/BO/MTF/AMO not used |
| Statuses | TRADED→FILLED; PART_TRADED→PARTIALLY_FILLED; PENDING/TRIGGERED→ACKNOWLEDGED; TRANSIT→SUBMITTING; CANCELLED/EXPIRED→CANCELLED; REJECTED; **CLOSED/other → UNKNOWN** |
| Fills | `GET /trades` rows (`exchangeTradeId` is the fill id), attributed through the order book's `correlationId` |
| Positions / funds | `GET /positions` (`netQty`, `costPrice`); `GET /fundlimit` (`availabelBalance` [sic], `utilizedAmount`); equity = available + utilized (UNVERIFIED) |
| Instrument master | compact CSV by column name; segments NSE_EQ/NSE_FNO/BSE_EQ; EQUITY, FUTIDX/FUTSTK, OPTIDX/OPTSTK; zero-lot and index rows skipped; tick treated as paise ÷100 |
| Quotes/history | `POST /marketfeed/quote` (best bid/ask from depth); `/charts/historical` (daily), `/charts/intraday` (1/5/15/60; 25 not mapped) |
| Errors | 401/403, DH-901/902 → `AuthError`; DH-904 / 429 → `RateLimitError`; 400 / DH-903/905/906 → `OrderRejectedError(code)`; 5xx or timeout on a mutating call → `AmbiguousError` |

## UNVERIFIED

Order-book and trade-book field names (`filledQty`, `averageTradedPrice`, `exchangeTradeId`, `exchangeTime`, `updateTime`,
`omsErrorDescription`); the modify body (`legName`, etc.); which value an unknown correlation id returns; the master CSV's
`SEM_SMST_SECURITY_ID` column and tick unit; error body keys (`errorCode`, `errorMessage`); history `instrument` value for stock vs
index derivatives and the epoch base of `timestamp`; what `availabelBalance` includes; order-rate limits; algo-id mechanics.
