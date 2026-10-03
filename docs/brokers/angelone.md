# Angel One SmartAPI (India: NSE/BSE cash, NSE F&O)

Adapter: `bot/brokers/angelone/` (on `restbase.py` + `india.py`). Docs read **2026-10-02** (smartapi.angelone.in: Orders, Login);
the pages returned only summaries, so most endpoint paths and response shapes are **UNVERIFIED** (list below). Tested against a
stateful fake only; there is no order sandbox, so Angel One's PAPER mode is the internal `PaperBroker`.

## Session and compliance

* The **customer logs in** (client code + password + TOTP → `jwtToken`) and gives the adapter the JWT. Session expiry is the
  JWT's own `exp` claim, reported in `health()`; an expired JWT refuses `connect` with `AuthError`. No password or TOTP secret is
  stored or automated. Refreshing via `generateTokens` is not automated (customer re-supplies a token).
* Every request carries `X-PrivateKey` (API key), `X-UserType`, `X-SourceID`, `X-ClientLocalIP`, `X-ClientPublicIP`,
  `X-MACAddress` and `Authorization: Bearer`. SEBI static-IP rules apply: register your public IP with Angel One.
* Rate limits: not read; the adapter defaults to 2/s (standard) and 5/s (orders). Confirm and tune.

## Mapping

| Topic | Implementation |
|---|---|
| Order reference | `ordertag` (limit UNVERIFIED; `max_ref_length` 20, the id's last 20 chars); lookup by scanning the order book |
| Order types | MARKET, LIMIT, STOPLOSS_MARKET, STOPLOSS_LIMIT (variety STOPLOSS for stops, else NORMAL). Duration DAY/IOC. Product CNC→DELIVERY, MIS→INTRADAY, NRML→CARRYFORWARD |
| Trading symbol | master symbol; cash equities are sent with `-EQ` (the neutral symbol has it stripped) |
| Statuses | `complete`→FILLED; `open`/`trigger pending`/`modified`...→ACKNOWLEDGED (PARTIALLY_FILLED if filled>0); `pending`/`validation pending`→SUBMITTING; `cancelled`; `rejected`; **unknown → UNKNOWN** |
| Fills | real executions from `getTradeBook` (`fillid`), attributed through the order book's tag |
| Positions / funds | `getPosition`, `getRMS`; **equity = `net`** (conservative if `net` is already net of margin) |
| Instrument master | `OpenAPIScripMaster.json`: NSE `-EQ` series, NFO futures/options; strike ÷100, tick paise ÷100; zero-lot rows skipped |
| Quotes/history | polled `market/v1/quote` (FULL, depth); `getCandleData` for 1/5/15/30-min, hourly, daily |
| Errors | **HTTP 200 + `status:false`** is normal: `AG8001/2/3`/"invalid token" → `AuthError`; "access rate" text/429 → `RateLimitError`; code present → `OrderRejectedError`; **no code on a mutating call → `AmbiguousError`** (the order may exist) |

## UNVERIFIED

Every path and body except the order-placement field list; response shapes of order book/trade book/positions/RMS/quote/candles;
timestamp formats (`01-Oct-2026 20:30:00`, time-only `filltime` assumed); `ordertag` length; error-code meanings; rate limits;
what `net` in RMS means; algo-id mechanics under the SEBI framework; whether an `-EQ` suffix is required for every series.
