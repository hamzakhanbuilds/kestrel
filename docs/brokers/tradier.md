# Tradier (US equities and ETFs)

Adapter: `bot/brokers/tradier/` (built on `bot/brokers/restbase.py`). Docs read **2026-10-02** (docs.tradier.com: orders list,
positions, quotes, history, rate limiting). The place-order and balances reference pages returned 404, so the form fields,
the `tag` parameter and the balances shape are **UNVERIFIED**: run the contract suite against a sandbox account
(`TRADIER_SANDBOX_ACCOUNT`, `TRADIER_SANDBOX_TOKEN`) before relying on them. Tested against a stateful fake only.

## Environments

`paper=True` (default): `sandbox.tradier.com/v1`; `paper=False`: `api.tradier.com/v1` (loses the `PAPER` capability).
Bearer token held as `Secret`. Rate limits (docs): 120 requests/min standard and 60/min trading in production, 60/min in the
sandbox; the adapter uses 1.5/s (live) and 0.8/s (sandbox) with a separate bucket for order calls.

## Mapping

| Topic | Implementation |
|---|---|
| Collections | `orders.order` / `positions.position` come back as an object (one), a list (several) or `"null"` (none): `as_list`. |
| Order reference | the `tag` form field (UNVERIFIED) carries our client id; `GET .../orders?includeTags=true` returns it; `order_status` searches the day's orders by tag. Max length used: 64. |
| Order types | market, limit, stop, stop_limit. TIF: day, gtc. IOC/FOK/GTD and trailing are refused. Whole shares only. |
| Side | Tradier needs `buy`/`sell`/`sell_short`/`buy_to_cover`: the adapter asks for the position first (one extra call) and picks the right one. |
| Modify | `PUT` can change price/stop/type/duration; **not** quantity (refused). |
| Instrument master | Tradier has no full instrument list: you pass `symbols=[...]`, they are validated against quotes (exchange letter → MIC: Q XNAS, N XNYS, P ARCX, A XASE, Z BATS), options/OTC skipped; shorting is allowed only for symbols on `/markets/etb` (easy to borrow). |
| Positions | `quantity` negative = short; average price = `cost_basis / quantity`. |
| History | daily/weekly/monthly only (`/markets/history`). Intraday bars are not mapped. |
| Quotes | polled `/markets/quotes`. |
| Errors | 401/403 → `AuthError`; 400/404 → `OrderRejectedError`; 429 → `RateLimitError`; 5xx/timeouts on a mutating call → `AmbiguousError`. |

## The fills limitation (read this)

Tradier exposes no per-execution history with order ids. Fills are **derived** from each order's cumulative `exec_quantity`:
each poll emits the new quantity as a fill with id `orderId-prev-now`, remembered in memory. After a **restart** a partly filled
order is reported again as one cumulative fill; the OMS sees an over-fill, raises a CRITICAL alert and halts the adapter until
an operator accepts the broker position. This fails closed. Position reconciliation is the safety net. Prefer a broker with
real execution reports for strategies that scale in/out.

## Gaps

Options and multileg orders, streaming (polling only), fractional shares, the balances/margin detail beyond equity, cash,
market value and stock buying power, account history (dividends, fees).
