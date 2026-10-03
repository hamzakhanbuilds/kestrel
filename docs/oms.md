# Execution / OMS (`bot/oms`)

The only code that talks to broker adapters. Everything below is exercised by `tests/oms/` against the real Risk
Engine, a real journal and the in-memory `PaperBroker` (plus a `FlakyBroker` that fails the way real brokers do).

## Pieces

| Module | Role |
|---|---|
| `manager.py` `OrderManager` | `submit(approved, adapter=...)` (the single entry point), send path, ambiguous-send resolution, fills, parent/child slicing, cancel, exits, chase, start-up |
| `states.py` | the order state machine; an illegal transition raises `IllegalTransitionError` |
| `store.py` | persistence on top of the journal: order metadata, net positions, protection rows (migration 0003) |
| `handle.py` | an adapter as the OMS sees it: circuit breaker, single reconnect owner, heartbeat, auth block, entry block |
| `protection.py` | native/synthetic stops, OCO emulation, trailing, stop-manager heartbeat, watchdog |
| `recovery.py` | start-up recovery, periodic reconciliation, orphan policy, operator resolution |
| `sessions.py` | India MIS square-off, derivatives expiry, broker session/token expiry, IBKR restart window |
| `killswitch.py` | `OmsKillSwitch`: the `KillSwitchOMS` protocol the Task 2 controller drives |
| `faults.py` | crash injection points used by the recovery tests (no-op in production) |

## Rules it enforces

1. **Single entry point.** `submit` calls `RiskSystem.require_approval` (HMAC token, single use, bound to the request).
   No valid token: refused and a CRITICAL alert. A test scans the code base: nothing outside `bot/oms` and `bot/brokers`
   may call `place_order`, `modify_order` or `cancel_order`. Orders the OMS derives itself (slices, protective stops) are
   built from a verified approval and never exceed it.
2. **Write-ahead.** `APPROVED` is persisted, then `SUBMITTING` together with a write-ahead intent in one transaction, then
   the adapter is called, then the outcome is persisted. A crash at any of those points is recovered by *asking the broker*.
3. **Ambiguous send.** `AmbiguousError` → `order_status(client_order_id)` with backoff. Found: adopt it. Absent **twice**:
   the broker never got it, so one resend is safe. Cannot tell: the order stays `UNKNOWN` (intent open, CRITICAL alert)
   and `resolve_unknown_orders` retries each cycle. A blind resend never happens. After a *crash* an unsent order is
   rejected rather than resent (its approval is stale).
4. **Retries.** Exponential backoff with jitter, only for sends that definitely did not reach the broker; rate limits wait
   for `retry_after`; a per-adapter circuit breaker (closed/open/half-open) stops hammering a sick broker; one reconnect
   owner per adapter.
5. **Limit-first.** Market *entries* are refused (`market_entries: reject`); market orders are for exits and the kill
   switch. A stale working entry limit is **re-priced through a fresh Risk Engine approval** (`Repricer`), never by editing
   the approved price.
6. **Slicing (bug #8).** Above the freeze quantity the approved parent becomes children (whole lots), each with its own
   client id and `parent_client_order_id`. The parent is never sent; its state is *derived* from its children (and stays
   working while slices remain). A rejected slice halts the rest. One protective stop covers the total position.
7. **Protective stops (bug #9, #11).** After every fill the stop is resized to the current position (modify, or cancel +
   replace) and registered in `ProtectiveStopRegistry`; the target and stop are an OCO pair (the survivor is cancelled
   when the position closes). Where the broker cannot hold a stop the stop is *synthetic*: the OMS watches quotes and sends
   a Risk-Engine-approved exit; trailing stops never loosen. The stop manager beats a heartbeat; if it goes silent the
   watchdog flattens positions guarded by synthetic stops. The protection (stop, target, kind) is persisted, and rebuilt
   from the entry order's approved stop if a crash lost it.
8. **Reduce-only discipline.** Exits, flatten orders and protective orders must be on the closing side and no larger
   than the position that exists *now*; a leftover exit after a stop closed the position is refused (the double-close
   the backtester found).
9. **Per-instrument lock (bug #24).** Submit, fill handling, cancel and protection run under one lock per
   (adapter, instrument): two strategies cannot interleave on an instrument. Derived work (the stop placed after a fill)
   runs under the same lock without re-acquiring it; callers of `exit_position` must **not** hold it.
10. **Fills.** `on_fill` is idempotent (dedupe by `(broker, fill_id)` checked first, then inside the transaction); the fill,
    the order update and the net position are one transaction. A late fill on a cancelled order still counts for the
    position. An over-fill raises a CRITICAL alert and flags reconciliation. Fills missed while disconnected are recovered
    from the adapter's execution history (`executions_since`) after every submit and every reconciliation.
11. **Reconciliation (bug #10).** Every `reconcile_interval` (default 45 s): recover fills, sync order states, handle
    **orphans** (orders at the broker we do not know: cancelled by default or adopted), compare positions. Any difference
    sets the adapter's reconciliation flag (the Risk Engine then refuses entries on it, and so does the OMS), records the
    details for the resolution screen (`RECONCILIATION` event), and alerts. `accept_broker_position` is the operator's
    resolution. A scheduled broker restart (IBKR) is waited out, not flagged (bug #16). A broker that could not be
    reached is flagged too, but that flag only means "could not compare": reduce-only exits stay possible, and an exit
    also passes the circuit breaker's cool-off (an authentication block still stops it). A real difference blocks exits
    as well (DECISIONS 93).
12. **Start-up (bug #10, #11).** Per adapter: reconnect, load the instrument master, rebuild indexes, resolve unfinished
    intents, reject approved-but-unsent orders, recover fills, reconcile, rebuild protection for every open position
    (a position with no recoverable stop is flattened) and only then accept signals (`ready`). Restarting twice changes nothing.
13. **Sessions (bug #15, #17, #21).** MIS positions are exited `mis_exit_buffer` (10 min) before the broker's square-off
    (rule pack time, per-broker override); derivatives close `expiry_close_days` before expiry, India **stock** F&O
    `physical_settlement_close_days` (2) before; broker session expiry alerts at 1 h and 15 min, then blocks *new entries*
    (exits and broker-native stops stay alive).
14. **Kill switch.** Freeze cancels every open order **except protective stops and targets** (a frozen account must not be
    left with naked positions; `cancel_protective_on_freeze` changes that), then Flatten removes the stops it supersedes and
    sends approved FLATTEN orders (sliced if needed). Measured: 6 adapters × 3 positions at 0.3 s broker latency completes in
    well under 5 s (`test_kill_switch_finishes_inside_five_seconds_across_six_adapters`).

## Wiring it (done in `bot/runtime/app.py`)

```python
oms = OrderManager(
    risk=system,
    journal=journal,
    adapters=[...],
    clock=clock,
    config=OmsConfig(),
    exit_gateway=my_runner_exit_gateway,
    repricer=my_repricer,
)
report = await oms.start()  # nothing is accepted before this returns ready
controller = system.kill_switch(OmsKillSwitch(oms), clock)
asyncio.create_task(run_forever(oms))  # resolve unknown, reconcile, stop audit, watchdog, chase
# per adapter: async for fill in adapter.stream_fills(): await oms.on_fill(adapter.name, fill)
#              async for quote in adapter.stream_quotes(...): await oms.on_quote(adapter.name, quote)
```

In the product the strategy runner (`bot/runtime/runner.py`) supplies an `ExitGateway` (it builds the Risk Engine context and returns `evaluate_exit`'s approval for
reduce-only exits) and, for chase, a `Repricer`. `SessionWatcher(oms, registry).tick()` belongs in the same loop.

## Known tensions and gaps

* The Risk Engine refuses *exits* while any heartbeat is missing or the adapter is halted by a reconciliation mismatch
  (Task 2 decision #30). So a synthetic stop that triggers during a mismatch cannot exit until the operator resolves it;
  the OMS alerts CRITICAL (`oms.exit_refused`). Native stops at the broker are unaffected. The stop-manager watchdog beats
  its own heartbeat before flattening for the same reason.
* Position truth is the fill stream plus execution-history recovery; an adapter without `executions_since` (not all have
  it) relies on the stream and the periodic position comparison.
* Fills for orders the OMS did not place (manual trades in the same account) are recorded as unattributed events and
  show up as position mismatches: by design the adapter halts until an operator accepts or flattens.
* Journal calls are synchronous (SQLite, local); a PostgreSQL deployment should move them to a worker thread.
* Only `PaperBroker` and fakes have exercised the OMS; no real broker has. Expect surprises with real status vocabularies.
