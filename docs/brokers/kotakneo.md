# Kotak Neo Trade API (India: NSE/BSE cash, NSE F&O)

Adapter: `bot/brokers/kotakneo/` (on `restbase.py` + `india.py`). Docs read **2026-10-02** (github.com/Kotak-Neo/Kotak-Neo `docs/`:
authentication, trading-apis, order-report-apis, static-ip-whitelisting, positions, limits, instruments, quotes, historical-data).
Tested against a stateful fake only; PAPER mode is the internal `PaperBroker`. (The older `Kotak-neo-api-v2` Python SDK repo is
archived; this adapter speaks the REST API directly.)

## Session and compliance

* Login is TOTP then MPIN, done by the customer; the adapter is handed the **trade token**, **sid**, the **baseUrl** returned by
  `tradeApiValidate`, and the dashboard **consumer key** (used for scrip master, quotes and history). Lifetime is not documented:
  the JWT `exp` is used when readable, else next IST midnight (UNVERIFIED). Nothing secret is stored or automated.
* Static IP is required for order calls (2 IPs; changeable once per 7 days; **new session after an IP change**). Kotak appends the
  exchange algo id. Limit: **10 orders/second** (adapter 8/s, burst 8). Bracket/cover orders were discontinued 2026-04-01 (unused).

## No client reference — read this

The REST order body has **no tag/reference field**, so the broker cannot answer "do you have my order?". The adapter compensates:

1. Every send is recorded in a **write-ahead state file** (`state_file=`, keep it on durable storage) before the request leaves:
   reference → segment, symbol, side, quantity, type, price, send time; the order number is added once acknowledged.
2. `order_status(ref)`: an acknowledged send is looked up by order number; an unacknowledged one (lost response) is matched in the
   order book by instrument + side + quantity + type + price + time, **only if exactly one unclaimed order matches**. Zero matches
   inside a 45 s settle window, several matches, or an unreadable timestamp raise `AmbiguousError` (the OMS then leaves the order
   UNKNOWN for a human); zero matches after the window → `None`. A reference never written to the file → `None`.
3. A definite rejection (`Not_Ok`, 400/422, 401, 429) or "not sent" failure removes the write-ahead entry.
4. `open_orders()` re-attaches references through the state file, so recovery after a restart works only if the file survives.

If the state file is lost, orders placed earlier appear without a client reference and reconciliation will flag them.

## Mapping

| Topic | Implementation |
|---|---|
| Body | one form field `jData` with stringified JSON; headers `Sid`, `Auth`, `neo-fin-key: neotradeapi` (market data: `Authorization: <consumer key>`) |
| Order types | `pt`: L, MKT, SL, SL-M; `rt`: DAY/IOC; `pc`: CNC/MIS/NRML; `es`: nse_cm/bse_cm/nse_fo. Market orders become protected limits at Kotak |
| Statuses | complete→FILLED; open/trigger pending/modified→ACKNOWLEDGED (PARTIALLY_FILLED if filled>0); open pending/validation pending→SUBMITTING; cancelled; rejected; **other→UNKNOWN** |
| Fills | `/quick/user/trades` rows; the id is built from order number, time, quantity, price and a duplicate index (no trade id is documented) |
| Positions / funds | `/quick/user/positions` (net = fill + carry-forward buys − sells; average from amounts); `/quick/user/limits` (`Net` = equity, `MarginUsed`, `NotionalCash`) |
| Scrip master | `masterscrip/file-paths` → CSVs `nse_cm`, `nse_fo`, `bse_cm`; NSE F&O expiry = epoch + 315511200 (documented); tick ÷100, strike ÷100 |
| Quotes/history | `quotes/neosymbol/<seg>\|<token>,…/all` (depth top level); `historical/details` 1/5/15/30/60-min and daily |
| Errors | `stat: Not_Ok` is a **definite** answer → `OrderRejectedError(stCode)`; 401 / token words → `AuthError`; 5xx or timeout on a mutating call → `AmbiguousError` |

## UNVERIFIED

Row field names beyond the documented ones (`fldQty`, `trgPrc`, `ordDtTm` and `exTm` formats); the file-paths response shape
(adapter takes any `.csv` URL in it); scrip-master columns `pInstType`, `pOptionType`, `dStrikePrice;` (×100), `dTickSize` (paise),
`pGroup`, `pSymbolName`; whether the SDK's `tag` is accepted in `jData` (not used); session lifetime; position net-quantity
semantics (`qty` was not explained, so it is computed); what `Net` in limits includes; trade-book row ids.
