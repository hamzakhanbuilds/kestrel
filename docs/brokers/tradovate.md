# Tradovate (CME-group futures; demo and live)

Adapter: `bot/brokers/tradovate/` (on `restbase.py`). Docs read **2026-10-02** (partner.tradovate.com: orders, entities, auth,
rate limits, penalty tickets). Tested against a stateful fake only. `paper=True` (default) uses `demo.tradovateapi.com`; the
registry's `create_for_mode` enforces `paper` ↔ mode, so LIVE needs `paper=False` explicitly.

## Session

The customer logs in (name/password/`cid`/`sec`) and gives the adapter the **access token and its expiry**. Tokens last **80
minutes**; the adapter renews with `GET /auth/renewaccesstoken` when under 10 minutes remain (limit 15/hour; password is never
stored) and refuses to act on an expired token. Only two concurrent sessions are allowed: do not run a second login with the
same user while the bot runs. `session_expires_at` moves with each renewal.

## What the REST API cannot do (read this)

* **Quotes and charts come from the market-data WebSocket** (`wss://md.tradovateapi.com/v1/websocket`, docs read 2026-10-03;
  `bot/brokers/tradovate/md.py`): `stream_quotes` subscribes with `md/subscribeQuote`, `history` asks `md/getChart` (1, 5, 15,
  30, 60, 240-minute and daily bars) and reads until the end-of-history packet. It authorises with `md_access_token` when you
  give one, else the access token. Real-time CME data needs a market-data subscription on your live Tradovate user.
  UNVERIFIED: whether a chart bar's timestamp is its start or its end (read as the start, so a bar can only arrive late).
* **No bulk instrument master**: pass `symbols={"ESZ6": "XCME", ...}` (contract name → MIC). Each is resolved with
  `contract/find` + `contractMaturity/item` (expiry) + `product/find` (tick size, value per point → multiplier; product name is
  the contract name minus month/year, e.g. `ES`).
* No order-by-client-id query: `clOrdId` lives on **command** entities, details on `orderVersion`, fills on `fill`. A status
  lookup therefore costs 4 list calls (`order`, `orderVersion`, `command`, `fill`) at the 1.2/s default pace (user limit
  5,000/hour). A command that exists without a visible order raises `AmbiguousError` instead of reporting "absent".

## Mapping

| Topic | Implementation |
|---|---|
| Orders | `POST /order/placeorder` with `clOrdId` (our reference), `accountSpec`+`accountId`, Buy/Sell, `orderQty` (whole contracts), Market/Limit/Stop/StopLimit, Day/GTC/IOC/FOK, **`isAutomated: true`** on every place/modify/cancel (algorithmic-order flag) |
| Results | `failureReason: Success` → ack with `orderId`; `Unauthorized` → `AuthError`; `RiskCheckTimeout`/`UnknownReason`/`OtherExecutionRelated` → `AmbiguousError`; every other reason (InvalidPrice, TradingLocked, MaxPosLimitReached, SessionClosed, TooLate…) → `OrderRejectedError(reason)` |
| Statuses | Filled (or Completed with full fills)→FILLED; Working/Suspended/PendingReplace/PendingCancel→ACKNOWLEDGED (PARTIALLY_FILLED if fills>0); PendingNew→SUBMITTING; Canceled/Expired→CANCELLED; Rejected; **Unknown / unfinished Completed → UNKNOWN** |
| Fills | real fills from `fill/list` (`id`), active only, attributed through the command's `clOrdId` |
| Positions / funds | `position/list` (`netPos`, `netPrice`), `cashBalance/getcashbalancesnapshot` (`netLiq`, `totalCashValue`, `initialMargin`) in USD |
| Limits | endpoint-level limits answer **HTTP 200 + `p-ticket`/`p-time`/`p-captcha`**: surfaced as `RateLimitError(retry_after=p-time)` (1 hour for captcha); the adapter does not replay with the ticket — the OMS back-off retries |
| Account | the first open account, or `account_name=` |

## UNVERIFIED

`clOrdId` length/charset (assumed ≤ 40); that command rows are returned for the account's own orders only; exchange MIC per
contract (supplied by you, not read); `contractMaturity` as the only source of expiry; whether `Completed` can mean
finished-with-partial-fills (treated as UNKNOWN); the penalty body keys beyond the documented ones; order-modify semantics for
stop orders; position `netPrice` semantics for flips; how `isAutomated` interacts with your exchange registration (confirm with
Tradovate that your account may submit automated orders).
