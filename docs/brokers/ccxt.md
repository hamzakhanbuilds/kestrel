# CCXT (Binance and other crypto exchanges)

Adapter: `bot/brokers/ccxt/` (`CcxtAdapter("binance", ...)`). Written against CCXT **4.5.85** (pinned),
checking its installed source and behaviour on **2026-10-01** (the pin is now 4.5.98, upgraded for
security advisories and checked by the test suite only): error class hierarchy, number handling,
unified method signatures, `has` capability flags, precision modes and `set_sandbox_mode`. The CCXT
manual pages that could be fetched were too thin to rely on, so nothing here depends on them.
**Never run against a real exchange**: only a stateful fake of the unified API plus the contract suite
(a Binance spot-testnet provider is wired and runs when `BINANCE_TESTNET_KEY`/`BINANCE_TESTNET_SECRET`
are set).

## What it answers: "will it work on Binance?"

Yes for **spot** trading on Binance and any other CCXT exchange with a unified spot API (Bybit, OKX,
Kraken, Coinbase, KuCoin, ...), subject to the gaps below. It does **not** yet cover futures/perpetuals,
margin, or lending: those markets are skipped in the instrument master.

## Environments

* `paper=True` (default): calls `set_sandbox_mode(True)`. Exchanges without a sandbox (Kraken, for
  example) raise `NotSupportedError` and cannot be used for paper trading; use the internal
  `PaperBroker` for them.
* `paper=False`: the real exchange. Must be selected explicitly. The registry refuses a live adapter in
  PAPER/BACKTEST/SHADOW mode.
* Keys must be **trade-only, withdrawal-disabled**, ideally IP-restricted (the crypto rule pack's
  preflight asks for this).

## Mapping

| Topic | Implementation |
|---|---|
| Numbers | `exchange.number = str`, so CCXT returns decimal text; all parsing is `to_decimal`. Orders are sent with `amount`/`price` as decimal strings. A test fails the fake if a float is ever sent. |
| Order reference | unified `clientOrderId` param; kept as is up to 32 characters (`client_ref`). |
| Order types | MARKET, LIMIT, STOP (market stop via `triggerPrice`), STOP_LIMIT. TRAILING_STOP is refused. TIF: GTC, IOC, FOK. **DAY is sent as GTC** (24/7 venues have no trading day; the OMS owns the deadline). GTD refused. |
| Statuses | `open` (→ PARTIALLY_FILLED if filled > 0), `closed` (→ FILLED), `canceled`, `expired`, `rejected`; anything else → UNKNOWN. |
| Errors | `AuthenticationError`/`PermissionDenied`/`AccountSuspended` → `AuthError`; `RateLimitExceeded`/`DDoSProtection` → `RateLimitError`; `InsufficientFunds`/`InvalidOrder`/`BadSymbol`/`DuplicateOrderId` (code `DUPLICATE`)/`OrderNotFound` (code `NOT_FOUND`) → `OrderRejectedError`; `NotSupported` → `NotSupportedError`; `NetworkError` family (incl. `RequestTimeout`, `ExchangeNotAvailable`, `OnMaintenance`) → **`AmbiguousError` on a mutating call** (CCXT cannot say whether the request arrived), `TransientError` on reads. |
| Rate limits | CCXT's own throttler (`enableRateLimit`, exchange-specific weights). The adapter **refuses to connect if it is off**. |
| Instrument master | spot, active markets only; quote currency must be a registered currency (an unknown quote such as FDUSD is skipped). Tick/step from `precision` in TICK_SIZE or DECIMAL_PLACES mode; SIGNIFICANT_DIGITS mode cannot be expressed and is skipped (never guessed). Instrument keys are `CRYPTO:BASE/QUOTE`. |
| Account | `fetch_balance`. Equity = quote-asset balance + holdings valued at the `BASE/USDT` last price. Holdings without a USDT market are **left out** (equity is understated, never overstated). Cash = free quote balance. |
| Positions | Spot has no positions: non-quote holdings are reported as long positions, ignoring dust (< `dust_value`, default 1 quote unit). **Cost basis is unknown**: `avg_price` is the mark and `unrealized_pnl` is `None`; the journal, not the exchange, is the source of truth for P&L. |
| Fills | Polled `fetch_my_trades` per tracked symbol, de-duplicated by trade id; fees from the trade's `fee`. `executions_since` catches up after a gap. A failed poll raises, and the OMS reconnects. |
| Quotes/history | Polled `fetch_tickers`; `fetch_ohlcv` paged, incomplete bars excluded. CCXT Pro websockets are a later addition. |
| Modify | `edit_order` when the exchange supports it (the id usually changes; the client ref is carried over); otherwise `NotSupportedError`: cancel and replace. |

## Duplicate protection and restarts

Binance requires `newClientOrderId` to be unique **among open orders only**, so relying on the exchange
is not enough. `place_order` first searches the symbol's open and closed orders for our reference
(`guard_duplicates`). `order_status` needs to know *where* to look because `fetch_order` by client id is
not unified: it uses its in-memory map, else the `symbols=[...]` you configured. If it cannot establish
where to look it raises **`AmbiguousError`** instead of returning "no such order", because answering
`None` could make the OMS resend an order that exists. **Always pass `symbols=[...]` for every market you
trade** so a restart can still resolve orders.

## Gaps (honest list)

* Spot only; no futures/perpetuals/margin/lending/earn.
* No websocket streams (polling only); latency is poll interval, not exchange latency.
* No order-book depth, so slippage estimates for crypto use the rule defaults.
* Market buys on venues that require a price or cost for market buys (`createMarketBuyOrderRequiresPrice`,
  e.g. some Kraken/OKX configurations) are not handled yet.
* Exchange-specific behaviours (Binance's `LOT_SIZE`/`NOTIONAL` filters, minimum notional) are enforced by the
  exchange and surface as `OrderRejectedError`; the instrument master only carries tick, step and minimum amount.
* Withdrawal permission cannot be verified through the unified API; the operator must set keys correctly.
