# Saxo Bank OpenAPI (stocks/ETFs, FX spot, futures; sim and live)

Adapter: `bot/brokers/saxo/`. Docs read **2026-10-02** (developer.saxobank.com: order-placement, algo-orders, rate-limiting, the
placeorder reference, the ExternalReference article). **Many reference pages returned only endpoint lists, not field schemas**, so this
is the **least verified** adapter: the order-placement body, ExternalReference behaviour, error names, idempotency and limits are
documented; most response shapes are not. Tested against a stateful fake that encodes those assumptions (it proves internal
consistency, not Saxo's behaviour). Run it on the **sim** gateway (`paper=True`, the default) and compare every response with the
fake before touching live.

## Session

OAuth is done outside the adapter: give it the access token and its expiry; the runner's refresh job calls
`adapter.update_token(token, expires_at)`. An expired token refuses calls (`AuthError`). The first active account (or
`account_id=`) is used. Environments: `gateway.saxobank.com/sim/openapi` (paper) and `/openapi` (live); `create_for_mode` enforces
`paper` ↔ mode.

## Instruments are supplied, not discovered

Pass `symbols=[SaxoSymbol(uic, asset_type, symbol, exchange, currency, tick_size, lot_size, multiplier, expiry)]` (asset types:
`Stock` → equity/ETF, `FxSpot` → FX, `ContractFutures` → futures with `expiry`). The reference-data endpoints were not readable, so
the adapter does not guess tick sizes or lots.

## Mapping

| Topic | Implementation |
|---|---|
| Orders | `POST /trade/v2/orders`: `AccountKey`, `Uic`, `AssetType`, `BuySell`, `Amount`, `OrderType` Market/Limit/Stop/StopLimit, `OrderPrice` (limit price, or the trigger for stops), `StopLimitPrice` (stop-limit's limit; assumed), `OrderDuration.DurationType` DayOrder/GoodTillCancel/ImmediateOrCancel/FillOrKill, **`ManualOrder: false`** (algorithmic), `ExternalReference` = our reference (≤ 50 chars) |
| Idempotency | `x-request-id` = hash of the body: a retried identical request is the same request; a different order is never mistaken for a duplicate inside Saxo's 15-second window. **Saxo does not check ExternalReference uniqueness**, so the adapter's own duplicate guard (look up before send) is the only protection against a second order with the same reference |
| Errors | `TradeNotCompleted` (documented: execution status uncertain) → `AmbiguousError`; 409 → `OrderRejectedError("DUPLICATE")`; 401 / token codes → `AuthError`; other 400/404/422 → `OrderRejectedError(ErrorCode)`; 5xx/timeouts on mutating calls → `AmbiguousError`; 429 → `RateLimitError` |
| Limits | documented **120 requests/minute per session per service group, 1 order/second per session**: limiter 1.5/s (burst 10) and 0.9/s (burst 1) for orders |
| Order lookup | working orders from `/port/v1/orders/me` (`ExternalReference` documented as returned); finished orders from `/cs/v1/audit/orderactivities` today (assumed fields below) |
| Fills | activity rows with status `Fill`/`FinalFill` (`LogId` as fill id, `FillAmount`, `ExecutionPrice`) — assumed |
| Positions / funds | `/port/v1/netpositions/me` (`NetPositionBase.Amount`, `NetPositionView.AverageOpenPrice` — names partly documented), `/port/v1/balances` (`TotalValue`, `CashBalance`, `MarginUsedByCurrentPositions`, `MarginAvailableForTrading` — assumed) |
| Quotes/history | `/trade/v1/infoprices/list` (Bid/Ask; a missing quote is skipped, never invented); `/chart/v1/charts` (assumed shape) |

## UNVERIFIED

Everything marked "assumed" above; activity-log field names and whether `FillAmount`/`ExecutionPrice` are per fill or cumulative;
`StopLimit` price semantics; whether open orders expose `FilledAmount`; `Duration` vs `OrderDuration` in order rows; the 401/403
error codes; rate-limit header names beyond the documented pattern; whether `ManualOrder: false` requires an algo agreement with
Saxo for your account; futures/FX amount units (FX in base-currency units, futures in contracts).
