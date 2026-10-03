# Fyers API v3 (India: NSE/BSE cash, NSE F&O)

Adapter: `bot/brokers/fyers/` (on `restbase.py` + `india.py`). **Docs could not be read** on 2026-10-02: `myapi.fyers.in/docsv3`
and the community posts returned 404 / a client-rendered shell. Only the Go SDK README and a search summary were readable, so
**almost everything below is UNVERIFIED** and must be checked against a live account (small orders) before real money.
Tested against a stateful fake only; PAPER mode is the internal `PaperBroker`.

## What the readable sources confirmed

Base `https://api-t1.fyers.in/api/v3`; order fields `symbol` (`NSE:SBIN-EQ`), `qty`, `type`, `side` (1 buy), `productType`
(CNC/INTRADAY/MARGIN/MTF), `limitPrice`, `stopPrice`, `validity`, `disclosedQty`, `offlineOrder`; modify uses the order `id`;
`appId:accessToken` is the authorisation form (stated for the websocket).

## Session

Customer logs in (OAuth) and supplies `app_id` + access token + issue time. Expiry assumed 06:00 IST next day (UNVERIFIED);
exposed as `session_expires_at`; expired token refuses `connect` with `AuthError`. No password stored or automated.

## Mapping (all UNVERIFIED unless above)

| Topic | Implementation |
|---|---|
| Order reference | `orderTag` (≈20 alphanumerics; `max_ref_length` 20); the echoed tag may carry a `<n>:` prefix, stripped when matching |
| Endpoints | `POST/PATCH/DELETE /orders/sync`, `GET /orders`, `/tradebook`, `/positions`, `/funds`, `/profile`; data host paths `/data/quotes`, `/data/history` |
| Order types | LIMIT 1, MARKET 2, STOP 3, STOP_LIMIT 4; side ±1; DAY/IOC; CNC / INTRADAY(MIS) / MARGIN(NRML) |
| Statuses | 2 filled, 1 cancelled, 5 rejected, 4 transit→SUBMITTING, 6 pending→ACKNOWLEDGED (PARTIALLY_FILLED if filled>0); **anything else → UNKNOWN** |
| Fills | `/tradebook` rows (`tradeNumber`), attributed via tag |
| Symbol master | `public.fyers.in/sym_details/{NSE_CM,NSE_FO,BSE_CM}.csv`, headerless; columns by index (name 1, lot 3, tick 4, expiry epoch 8, ticker 9, underlying 13, strike 15, option 16); type derived from the ticker suffix (`-EQ`, `FUT`, option column). Rows with a bad shape/zero lot are skipped |
| Errors | 401/403 or message mentioning token/authenticate/expired → `AuthError`; 400 → `OrderRejectedError(code)`; `s:"error"` with no code on a mutating call → `AmbiguousError`; 429/"rate limit" → `RateLimitError` |
| Limits | adapter defaults 5/s (standard & orders); real limits UNVERIFIED |

## UNVERIFIED (everything not in "confirmed")

All paths and verbs; type/side/status codes; tag rules and echo format; response keys (`orderBook`, `tradeBook`, `netPositions`,
`fund_limit` titles, `d[].v.bid/ask`, `candles`); CSV column layout; token lifetime; rate limits; algo-id mechanics under SEBI rules.
