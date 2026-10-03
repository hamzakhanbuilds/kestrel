# Alpaca (US equities, ETFs, crypto)

Adapter: `bot/brokers/alpaca/`. Docs read on **2026-10-01** (docs.alpaca.markets: POST /v2/orders,
GET /v2/account, GET /v2/positions, websocket streaming). Several reference pages returned 404 or
no detail; everything marked **UNVERIFIED** below comes from the adapter author's knowledge and
**must be confirmed against a real paper account** (run the contract suite with the paper keys).

## Environments

* `paper=True` (default): `paper-api.alpaca.markets`, stream `wss://paper-api.alpaca.markets/stream`.
* `paper=False`: `api.alpaca.markets`. Live must be selected explicitly.
* Market data: `data.alpaca.markets`, feed `iex` (free). **IEX is not the consolidated tape**: quotes and
  volumes are a fraction of the market, so spread/ADV-based checks are conservative-looking but noisy.
  Set `feed="sip"` with a subscription.

## Mapping

| Topic | Implementation |
|---|---|
| Auth | headers `APCA-API-KEY-ID` / `APCA-API-SECRET-KEY` (secret held as `Secret`). |
| Order reference | `client_order_id` (max 128 chars) carries our 28-char id in full, so `client_ref == client_order_id`. |
| Order types | market, limit, stop, stop_limit, trailing_stop (`trail_price`). TIF: day, gtc, ioc, fok (GTD unsupported; crypto: gtc/ioc only). |
| Quantity | up to 9 decimals as a string; fractional only where the asset is `fractionable`. |
| Statuses | documented list mapped in `mapping.py`; `replaced` → CANCELLED (callers follow `replaced_by`); `pending_new/accepted/held` → SUBMITTING; `suspended` and unknown values → UNKNOWN (forces a status query). |
| Replace | `PATCH /v2/orders/{id}` returns a **new order id**. Always use the id in the `OrderAck`. `order_status(original client id)` follows `replaced_by` (UNVERIFIED field names); `open_orders` maps children back through `replaces`. |
| Duplicates | Alpaca answers 422 for a repeated `client_order_id` (UNVERIFIED); the adapter also checks first (`guard_duplicates`). |
| Instrument master | `GET /v2/assets` (equities + crypto), active and tradable only. `exchange` → MIC: NASDAQ→XNAS, NYSE→XNYS, ARCA→ARCX, AMEX→XASE, BATS→BATS. OTC is dropped (no rule pack). Equity tick tables are left empty so the US rule pack's Reg NMS default applies; crypto uses `price_increment`. Order objects carry no exchange, so keys are resolved by symbol through the master. |
| Crypto data | quotes from `GET /v1beta3/crypto/us/snapshots` (symbols nested under `snapshots`), bars from `GET /v1beta3/crypto/us/bars` (no feed or adjustment), docs read 2026-10-03 |
| Positions | `qty` for `side=short` is forced negative; crypto positions report `BTCUSD` and are normalised to `BTC/USD`. |
| Fills | `trade_updates` websocket (frames arrive as **binary** JSON; text is also handled): events `fill` and `partial_fill` with `execution_id`, `price`, `qty`, `timestamp`. A dropped socket raises `TransientError`: the OMS owns reconnecting and recovers with `executions_since()` (`GET /v2/account/activities/FILL`, UNVERIFIED shape). |
| Timestamps | RFC-3339 with up to 9 fractional digits; trimmed to microseconds. |

## Limits and gaps

* **Rate limit**: not stated in the pages we could read (commonly cited: 200 requests/minute). Token bucket
  at 2.5 req/s (150/min), burst 5, shared by trading and data calls. 429 drains the bucket.
* **Not implemented (TODO)**: options (`/v2/options/contracts`, OCC symbols, multi-leg)
  and history, market-data websocket, bracket/OCO order classes (the OMS emulates them), extended-hours
  per-order flag (adapter-wide `extended_hours=True` marks LIMIT equities), shorting borrow-fee awareness.
* PDT: `multiplier` 4 marks a pattern-day-trader account; the compliance gate's legacy PDT rule uses the configured settings (`docs/us-compliance.md`), not this field.
* Equity/margin: `margin_used = initial_margin`, `margin_available = equity − initial_margin`.
