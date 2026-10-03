# OANDA (spot FX, v20 REST)

Adapter: `bot/brokers/oanda/`. Docs read on **2026-10-01** (developer.oanda.com/rest-live-v20: order,
account, position, pricing, transaction, primitives and development-guide pages). **Never run against a real
practice account**: only a stateful fake and the contract suite (an OANDA practice provider is wired and
runs when `OANDA_PRACTICE_ACCOUNT` and `OANDA_PRACTICE_TOKEN` are set).

## Environments

* `paper=True` (default): `api-fxpractice.oanda.com`. `paper=False`: `api-fxtrade.oanda.com`; live must be
  selected explicitly and loses the `PAPER` capability (the registry refuses it outside LIVE mode).
* Bearer token (held as `Secret`); `Accept-Datetime-Format: RFC3339` is always sent so timestamps do not
  depend on an account default.

## Mapping

| Topic | Implementation |
|---|---|
| Numbers | every OANDA decimal is a string; parsed with `to_decimal`. Units are sent as signed strings (negative = sell). |
| Order reference | `clientExtensions.id` carries our client id in full; `GET /orders/@{id}` is `order_status`. |
| Order types | MARKET (FOK, or IOC when asked), LIMIT, STOP (`price` = our stop price). TIF: GTC, IOC, FOK, DAY → **GFD** (good for the OANDA trading day). **Not mapped:** STOP_LIMIT (OANDA has none), trailing, GTD, bracket (the OMS places stops itself). |
| Reduce-only | `positionFill: REDUCE_ONLY` (OANDA enforces reduce-only discipline for us). |
| Results | 201 with a fill transaction → FILLED; with a cancel transaction → CANCELLED; else ACKNOWLEDGED. 400 → `OrderRejectedError` with OANDA's `rejectReason` in `code` (e.g. `INSUFFICIENT_MARGIN`, `MARKET_HALTED`, `CLIENT_ORDER_ID_ALREADY_EXISTS`). Timeout/5xx on a mutating call → `AmbiguousError`. |
| Replace | `PUT /orders/{id}` creates a **new** order id; always use the id in the ack. `order_status(original client id)` follows `replacedByOrderID`; `open_orders` resolves children through `replacesOrderID` (field names UNVERIFIED). |
| Duplicates | checked before sending; OANDA also rejects a repeated client id. |
| Instrument master | `GET /accounts/{id}/instruments`, `type == CURRENCY` only, both currencies registered. Tick = 10^-displayPrecision, step = 10^-tradeUnitsPrecision, `maximumOrderUnits` → `freeze_quantity`. CFDs and metals are skipped (no rule pack). Keys are `FOREX:EUR/USD`; the instrument currency is the quote currency. |
| Account | equity = NAV, cash = balance, margin used/available from `/summary`. |
| Positions | long/short sides netted (short units are negative); average price from the open side. A hedged instrument (long **and** short) raises: not supported. |
| Fills | `transactions/sinceid` polled (`stream_fills`; `executions_after(cursor)` recovers a gap), `executions_since(time)` pages `transactions?type=ORDER_FILL`. Commission becomes `fees`. |
| Quotes/history | polled `/pricing` (best bid/ask, skipped when not tradeable); `/instruments/{name}/candles` (mid), complete candles only, paged. |
| Rate limits | documented guidance: 100 requests/s on persistent connections, 2 new connections/s. One persistent client at 20/s. |

## UNVERIFIED (confirm on a practice account)

Maximum length of `clientExtensions.id`; the candles endpoint (the page 404'd); the `replacedByOrderID` /
`replacesOrderID` field names; whether `type` filters `transactions/sinceid`; partial-fill behaviour of IOC
orders (filled quantity is read from the filling transaction); the exact margin-closeout threshold used for
`health()`.

## Gaps

No CFDs/metals, no streaming endpoints (pricing and transactions are polled), no hedging accounts, no
stop-loss-on-fill (stops belong to the OMS), no financing/rollover accounting.
