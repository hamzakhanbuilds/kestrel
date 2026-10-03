# Interactive Brokers (TWS / IB Gateway via `ib_async`)

Adapter: `bot/brokers/ibkr/`. Sources, read **2026-10-01**: the `ib_async` API reference (method and
class names, checked against the installed package by `tests/brokers/test_ibkr.py`), and IBKR's TWS API
documentation as summarised in search results (the IBKR campus pages returned 403 to our fetcher).
**The adapter has not been run against a real TWS/Gateway**: it is tested against a fake `IB` that
returns real `ib_async` data classes. Run the contract suite against a paper session before trusting it:

```bash
IBKR_PAPER_PORT=4002 uv run pytest tests/contract -k ibkr_paper
```

## Facts that shape the adapter

| Topic | Behaviour |
|---|---|
| Ports | TWS 7496 live / 7497 paper; IB Gateway 4001 live / 4002 paper (defaults in the adapter). |
| Socket | **Localhost only**: a non-loopback host raises unless `allow_remote=True` (the API socket is unauthenticated and unencrypted). |
| Daily restart | TWS/Gateway restart daily; full re-login weekly (Sunday). Configure `restart_window_utc=RestartWindow(start, duration)`: inside it `connect()`/orders raise `TransientError` and `health()` reports `restart_window=True`. The OMS (single reconnect owner) reconnects afterwards and recovers fills via `executions_since()`. |
| Message rate | 50 messages/s ceiling; token bucket at 40/s. |
| Historical data pacing (bug #16) | 60 requests / 10 min; identical request no more than once per 15 s; ≥6 requests for one contract within 2 s is a violation; BID_ASK counts double. `HistoricalPacer` queues requests (it never violates). Requests are chunked per bar size (`SPAN_DAYS`, conservative: verify). |
| References | `orderRef` carries our full `client_order_id` (so `client_ref == client_order_id`). `order_status` calls `reqAllOpenOrders` + `reqCompletedOrders` first, so orders from earlier sessions are found after a restart. |
| Order ids | `broker_order_id` is `permId` when assigned, else `orderId`; **both** are accepted for modify/cancel. Use `client_ref` for matching. |
| Modify | IB modifies by resending the same `orderId`; the id does not change. |
| Acknowledgement | `placeOrder` returns before IB answers. We wait up to `ack_timeout` for a definite state: `Inactive`/`Cancelled` → `OrderRejectedError` (with IB's error text); still `PendingSubmit` → `AmbiguousError` (the order may be alive: query `order_status`). |
| Floats | ib_async returns floats. `mapping.dec()` converts through `repr` (189.35 → exactly `Decimal("189.35")`) and maps IB's unset markers (NaN, -1, 1.797e308) to `None`. |
| Instruments | There is no daily instrument file: `instrument_master()` builds specs from contract details for the configured `universe`; tick table from the exchange's market rule (`reqMarketRuleAsync`), flat `minTick` fallback if the boundaries are misaligned. |
| Exchanges | primary exchange → MIC map in `mapping.py` (NASDAQ, NYSE, ARCA, AMEX, LSE, IBIS, SBF, TSEJ, SEHK, ASX, TSE, SGX, NSE, BSE). `SMART` is a router and never an identity: unknown venues raise `NotSupportedError` (fail closed). |
| Account | equity = `NetLiquidation` (base currency), `unsettled_cash = TotalCashValue − SettledCash`, margin from `InitMarginReq`/`AvailableFunds`. `what_if_margin(req)` returns IBKR's own margin estimate (feeds the Risk Engine's margin check). |
| Positions | `avgCost` includes the contract multiplier; the adapter divides it out. Marks come from `portfolio()`. |

## Not implemented / TODO

* Daily bars are stamped 00:00 UTC of the trade date (IB gives a date, not a time); the data layer must
  align them with session opens.
* Commission reports can arrive after the execution: `Fill.fees` is set only when already attached.
* Bracket/OCO via IB parent/child orders, combo (spread) orders, algos (TWAP/VWAP), options chains, FX and
  crypto routing details are mapped but untested; forex/crypto contracts need per-venue verification.
* Market data needs a subscription (`market_data_type=1` live, 3 delayed); delayed data must not be
  used for trading decisions (the freshness guard would mark it stale only if timestamps say so).
