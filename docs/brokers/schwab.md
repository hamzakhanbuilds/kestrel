# Charles Schwab Trader API (US equities and ETFs)

Adapter: `bot/brokers/schwab/` (on `restbase.py`, `refstate.py`). **The API specification could not be read** on 2026-10-02: the
Schwab developer portal sits behind a login (HTTP 403). Only schwab-py's public documentation was readable. Treat this adapter as a
**draft that must be verified against a real account with tiny orders** before it touches money. Tested against a stateful fake only.
Schwab has no paper environment; the internal `PaperBroker` is the paper mode.

## What the readable sources confirmed

The order status vocabulary (ACCEPTED, WORKING, QUEUED, PENDING_*, AWAITING_*, FILLED, CANCELED, REPLACED, REJECTED, EXPIRED, NEW,
UNKNOWN…); that **creating an order returns no JSON** (the id is in the `Location` header); that listing orders takes
entered-time bounds and status filters; that the refresh token has a seven-day term and may expire earlier or later; that
positions are an account field; that quotes and price history exist.

## Session

OAuth is outside the adapter (the access token lasts ≈ 30 minutes, the refresh token ≈ 7 days, then a human must log in again).
Give it `access_token`, `token_expires_at` and ideally `refresh_token_expires_at`; the runner's refresh job calls
`update_token(...)`. `session_expires_at` reports the **refresh token's** end (the point needing a human) and `health()` says how
many hours remain. An expired access token refuses calls (`AuthError`). With several linked accounts you **must** pass
`account_number=` (the adapter will not guess).

## No client reference

Schwab orders carry no client order id, so the adapter uses the same fail-closed scheme as Kotak Neo
(see `docs/brokers/kotakneo.md`, `bot/brokers/refstate.py`): a write-ahead `state_file` records each send before it leaves; an
acknowledged send is tracked by the order id from `Location`; a lost acknowledgement is matched against today's orders by symbol +
instruction + quantity + type + price + entered time, **only when exactly one unclaimed order matches** (none inside 30 s, or
several, → `AmbiguousError`). A replace creates a **new order id** and the state entry follows it. Keep the state file durable.

## Mapping (from memory unless stated; all UNVERIFIED)

| Topic | Implementation |
|---|---|
| Endpoints | `GET /trader/v1/accounts/accountNumbers` (→ `hashValue`), `GET /trader/v1/accounts/{hash}[?fields=positions]`, `POST/GET /trader/v1/accounts/{hash}/orders`, `PUT/DELETE …/orders/{id}`, `GET /marketdata/v1/quotes`, `/marketdata/v1/pricehistory` |
| Order JSON | `session: NORMAL`, `duration` DAY/GOOD_TILL_CANCEL/FILL_OR_KILL, `orderType` MARKET/LIMIT/STOP/STOP_LIMIT, `price`, `stopPrice`, `orderStrategyType: SINGLE`, one `orderLegCollection` leg with `instruction`, whole-share `quantity`, `instrument {symbol, assetType: EQUITY}` |
| Open vs close | instruction BUY / SELL / **SELL_SHORT / BUY_TO_COVER** chosen from the current position (one extra call, like Tradier) |
| Statuses | FILLED; WORKING/QUEUED/ACCEPTED/PENDING_*/AWAITING_STOP_CONDITION…→ACKNOWLEDGED (PARTIALLY_FILLED if fills); NEW/PENDING_ACKNOWLEDGEMENT→SUBMITTING; CANCELED/EXPIRED/REPLACED→CANCELLED; REJECTED; **AWAITING_MANUAL_REVIEW, PENDING_RECALL, UNKNOWN → UNKNOWN** |
| Fills | execution legs in `orderActivityCollection` (id `orderId:index`, stable across polls) |
| Positions / funds | `longQuantity − shortQuantity`, `averagePrice`; `currentBalances.liquidationValue` / `cashBalance` / `availableFunds` (margin used = equity − available; semantics UNVERIFIED) |
| Errors | 401/403 → `AuthError`; 400/404/422 → `OrderRejectedError`; 429 → `RateLimitError`; 5xx/timeouts on a mutating call → `AmbiguousError`; a created order without a readable `Location` → `AmbiguousError` |
| Limits | adapter default 1.5/s (orders 1.5/s, burst 3); the real limit (commonly cited as 120 requests/minute) is UNVERIFIED |

## Not supported here

Options, multi-leg and conditional orders, extended-hours sessions, fractional shares, IOC. Symbols are supplied
(`symbols={"AAPL": "XNAS"}`); there is no instrument master.

## UNVERIFIED

Everything in the mapping table; header casing of `Location`; whether `filledQuantity`/`orderActivityCollection` appear in list
results; timestamp format (`+0000` handled); replace semantics (assumed: new id, old order `REPLACED`); rate limits; whether
`GOOD_TILL_CANCEL` and `FILL_OR_KILL` are the exact enum names; order-list window parameters.
