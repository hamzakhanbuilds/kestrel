# Adapter SDK: adding a broker in about a day

A broker adapter is a class that satisfies `bot.brokers.base.BrokerAdapter`. The OMS, Risk Engine and
strategies never see broker specifics. If your broker has an API that allows automated trading, you
can support it by following this checklist. (A broker without such an API cannot be supported, and some
brokers' terms forbid bots; check theirs.)

## 1. Read the docs first (1-2 hours)

Create `docs/brokers/<name>.md` and answer, from the broker's **current official** documentation:

* paper/sandbox environment? base URLs, auth, and how a **customer** logs in (never store a password or
  automate a login the terms prohibit); token/session expiry;
* order types, time-in-force, products, quantity rules (whole units? fractional?);
* the reference field for our `client_order_id` and its **length limit** (derive a shorter `client_ref` if
  under 28 characters, as Zerodha does);
* does the broker de-duplicate references? (assume **no** and guard in the adapter);
* order status values and which are working/terminal; what a replace/modify does to the order id;
* rate limits, order-rate caps and any regulatory algo rules (static IP, algo id, market protection);
* error format; which errors mean "not sent" vs "may have been sent";
* instrument list endpoint (lot/tick/expiry/freeze) and symbol conventions;
* how fills are delivered (stream or history) and how to recover fills after a disconnect;
* time zones of every timestamp.

Mark anything you could not verify **UNVERIFIED**.

## 1b. For a REST API, start from `restbase.py` (saves most of the work)

`bot/brokers/restbase.py` (`RestBrokerAdapter`) is the base most adapters in this repository use (Upstox, Dhan, Fyers, Angel One, Kotak
Neo, Breeze, Tradier, Tradovate, Schwab, Saxo). You implement the *hooks* that translate the broker's API to our models; the base gives
you what the OMS relies on: a duplicate-reference guard on `place_order`, `order_status` by the broker-side reference (it survives a
restart), fills polled from the trade history and de-duplicated by fill id (`executions_since` recovers a gap), polled quotes, cached
history and instrument master, and calls before `connect` failing as `TransientError`. Use `bot.brokers.http.RestClient` for requests,
`bot.brokers.wire.wire_number` for every price and quantity that goes into a JSON body (an exact value or a rejection, never a silent
rounding), and `bot.brokers.timeparse.utc_from` for every timestamp the broker sends (a time with no zone is refused). Brokers that
cannot echo our reference use `bot/brokers/refstate.py` (a write-ahead state file; see Kotak Neo and Schwab).

Then add a customer quick-start: one entry in `FACTS` in `tools/gen_quickstarts.py` (where the credentials come from, how the session
renews, whether there is a paper environment, how well the adapter has been verified) and run `python tools/gen_quickstarts.py`;
`tests/test_docs.py` fails if an adapter has no quick-start or a quick-start asks for a credential the adapter does not take.

## 2. Copy the template (5 minutes)

```bash
cp -r bot/brokers/_template bot/brokers/<name>
```

Rename the class and `name`, set honest `capabilities`, and fill every `TODO`.

## 3. The rules every adapter follows

1. **Errors decide OMS behaviour** (`bot/brokers/base.py`): `TransientError` = not sent (retry ok);
   `AmbiguousError` = may have been sent (query `order_status` before any retry); `OrderRejectedError` =
   refused; `RateLimitError`; `AuthError` (session expired: block orders). `RestClient` maps transport
   failures for you if you pass `mutating=True` on submits/modifies/cancels.
2. **Decimals only.** Parse JSON with `bot.core.dataio.parse_json` (`RestClient` does); convert floats from
   SDKs through `repr` (see `ibkr/mapping.dec`). Never `float` money.
3. **UTC only.** Convert broker timestamps to UTC at the boundary (a fixed offset is fine where the zone has
   no DST; otherwise use `bot.markets`).
4. **Fail before sending**: unsupported order type/TIF/product -> `NotSupportedError` *before* any request.
5. **Never guess identity**: a position or order for an instrument not in the master is an `AdapterError`.
6. **Idempotency**: refuse a repeated `client_order_id` (check first if the broker does not).
7. **Rate limits**: a token bucket per endpoint, set *below* the published ceiling (`ratelimit.py`).
8. **No secrets in logs/repr**: hold keys as `Secret`; build headers lazily.
9. **Reconnects belong to the OMS**: streams raise `TransientError` when the connection drops; they do not
   reconnect themselves (single reconnect owner, bug class #14).
10. `place_order` must return the broker's order id; if a modify changes the id, return the new one.

## 4. Test it (2-3 hours)

1. Write a stateful **fake** of the broker's API (see `tests/brokers/fakes/kite.py`, `alpaca.py`, `ib.py`):
   enforce what the real API enforces (headers, mandatory fields, error JSON), and do **not** de-duplicate
   unless the real API does.
2. Add a provider to `tests/contract/providers.py` returning a `ContractEnv` (adapter, a tradable
   instrument, a reference price, hooks to force a disconnect). Add a second provider for the real
   paper/sandbox account that calls `require_env(...)` so it **skips** without credentials.
3. Run the contract suite: `uv run pytest tests/contract -k <name>`. It checks identity, health, account,
   positions, instrument master, place/modify/cancel far from market, unknown id, duplicate id, marketable
   fill, forced disconnect and reconnect, and burst rate-limit behaviour.
4. Add adapter-specific tests: status mapping table, failure mapping (`Transient` vs `Ambiguous` vs
   `Rejected`), unsupported features, timestamp parsing, session expiry.
5. `uv run ruff check`, `uv run mypy bot`, `uv run pytest`.

## 5. Register and document

Add the adapter to the registry (`bot/brokers/registry.py`), list what is **not** implemented in
`docs/brokers/<name>.md`, and add the quick-start entry described in section 1b.
