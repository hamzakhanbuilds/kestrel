# Zerodha Kite Connect

Adapter: `bot/brokers/zerodha/`. Docs read on **2026-10-01** from kite.trade/docs/connect/v3
(orders, user, market-quotes, portfolio, historical, exceptions) and Zerodha's retail-algo
announcement (kite.trade forum, "Preparing to comply with SEBI's retail algo rules").

## What the adapter does

| Area | Implementation |
|---|---|
| Login | The **customer** opens `login_url()`, logs in at Zerodha, and is redirected with a one-time `request_token`. `complete_login(request_token, api_secret)` exchanges it (`POST /session/token`, checksum = sha256(api_key + request_token + api_secret)). No password is stored; login is never automated. |
| Session expiry | The access token expires at **06:00 IST next day**. The adapter computes that moment, reports it in `health()` (warning 30 min before), and raises `AuthError` (blocking orders) once expired. Broker-native stops live at the exchange and are unaffected. |
| Orders | `POST /orders/regular` (form-encoded). MARKET/LIMIT/SL-M/SL map to ours; `TRAILING_STOP`, `GTC/GTD/FOK` and `CASH/MARGIN` products raise `NotSupportedError` *before* any request (the OMS emulates them). |
| Market protection | Mandatory for MARKET and SL-M orders (0 is rejected). Default `-1` (automatic), configurable. |
| Reference | Kite's `tag` is alphanumeric, **max 20 characters**; our client order id is 28. `client_ref = <mode letter> + last 19 ULID chars` (80 random bits). `order_status` finds orders by tag in `GET /orders`. The OMS matches on `adapter.client_ref(cid)`. |
| Idempotency | Kite does **not** de-duplicate tags, so `place_order` first looks for today's order with the same tag and refuses a duplicate (`guard_duplicates=True`). |
| Fills | `GET /trades` polled (1 s). `executions_since()` recovers fills after a disconnect. Streaming via KiteTicker is a TODO. |
| Quotes | `GET /quote` polled (limit 1 req/s; up to 500 instruments). |
| Instrument master | `GET /instruments` CSV: lot size, tick size, expiry, strike, token. Index rows and unknown types are skipped. **Freeze quantities are not in this file** (use the NSE/BSE freeze file; TODO). |
| Timestamps | IST wall-clock strings; converted with a fixed +05:30 offset (India has no DST). |

## Compliance (SEBI retail algo framework)

* **Static IP**: orders from an IP not whitelisted under *IP Whitelist* at developers.kite.trade are
  rejected. Order endpoints only; data endpoints work from any IP. See `KiteAdapter.static_ip_note()`.
* **Algo ID**: the exchange-assigned algo id is attached by the broker; there is no API field for it.
* **Rate**: 10 orders/second per client (429 above); more needs exchange registration of the strategy.
  Documented limits: 400 orders/min, 5,000/day, quote 1 req/s, historical 3 req/s, other 10 req/s.
  Our token buckets: orders 6/s sustained (burst 8, so 360/min), quote 0.9/s, historical 2.5/s, other 8/s.
* MCX does not support IOC in the algo segment; slicing is capped at 10 slices (we slice in the OMS).

## Quirks and caveats

* **No paper/sandbox.** Zerodha has none, so PAPER mode for Zerodha uses `PaperBroker`
  (`bot/brokers/paper.py`). The adapter is contract-tested against a **stateful fake of the documented
  API** (`tests/brokers/fakes/kite.py`), *not* against live Zerodha. **Verify with a small real order
  before relying on it.**
* **Equity is approximated**: `net + utilised.debits + holdings value + m2m_unrealised` (Kite has no net-
  liquidation field). Verify against the Kite console; the Risk Engine sizes from this number.
* `unsettled_cash` is not reported (Kite gives no T+1 breakdown): the Risk Engine then treats cash as settled.
* `GET /orders` lists **today's** orders only; `order_status` returns `None` for older ones.
* Errors: 403/`TokenException` → `AuthError`; `InputException`, `OrderException`, `MarginException`,
  `HoldingException` → `OrderRejectedError(code=<type>)`; 429 → `RateLimitError`; 5xx on a submit →
  `AmbiguousError`; a timeout after sending → `AmbiguousError`; connection refused → `TransientError`.
* Not yet implemented: GTT, baskets, iceberg/auto-slice varieties, AMO, MTF product, KiteTicker streaming.
