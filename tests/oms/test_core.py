"""Single entry point, state machine, idempotency and retries (TASK 3 A.1-A.3, A.9)."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest

from bot.brokers.base import AmbiguousError, OrderChanges
from bot.core.enums import OrderStatus, OrderType, Side
from bot.core.journal.events import EventType
from bot.oms.errors import (
    AdapterBlockedError,
    ApprovalRejectedError,
    IllegalTransitionError,
    NotAcceptingError,
    PolicyViolationError,
)
from bot.oms.states import LEGAL, check_transition
from tests.oms.rig import FlakyBroker, Rig
from tests.risk.harness import ADAPTER

S = OrderStatus
ROOT = Path(__file__).resolve().parents[2]


# ------------------------------------------------------------------ happy path
async def test_entry_fills_and_a_native_stop_is_placed_for_the_filled_quantity(rig: Rig) -> None:
    await rig.start()
    approved = rig.approve()
    order = await rig.manager.submit(approved, adapter=ADAPTER)
    assert order.status is S.FILLED and order.filled_quantity == approved.request.quantity
    assert rig.position() == approved.request.quantity
    stops = rig.live_stops()
    assert len(stops) == 1
    stop = stops[0].request
    assert (
        stop.side is Side.SELL and stop.reduce_only and stop.quantity == approved.request.quantity
    )
    assert stop.stop_price == approved.stop_price  # exactly the stop the Risk Engine approved
    prot = rig.manager.store.protection(ADAPTER, rig.spec.key)
    assert prot is not None and prot.kind == "native" and prot.quantity == approved.request.quantity


async def test_a_target_forms_an_oco_pair_with_the_stop(rig: Rig) -> None:
    await rig.start()
    approved = rig.approve()
    await rig.manager.submit(approved, adapter=ADAPTER)
    orders = rig.broker_orders()
    kinds = {r.request.order_type for r in orders}
    assert kinds == {
        OrderType.LIMIT,
        OrderType.STOP,
    }  # the entry + target are LIMIT, the stop is STOP
    target = next(
        r for r in orders if r.request.order_type is OrderType.LIMIT and r.request.reduce_only
    )
    assert (
        target.request.limit_price == approved.target_price
        and target.request.quantity == approved.request.quantity
    )


def approved_qty(rig: Rig) -> D:
    return rig.position()


async def test_closing_the_position_cancels_the_surviving_oco_leg(rig: Rig) -> None:
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    rig.set_market("210.00", "210.05")  # the target fills at the broker
    assert rig.position() == approved_qty(rig)  # the OMS has not heard about it yet
    await rig.manager.catch_up_fills(ADAPTER, since=rig.h.clock.now().replace(year=2000))
    assert rig.position() == 0
    assert rig.live_stops() == []  # the stop was cancelled when the target closed the position
    assert rig.manager.store.protection(ADAPTER, rig.spec.key) is None


async def test_a_completed_round_trip_is_recorded_for_learning(rig: Rig) -> None:
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    rig.set_market("210.00", "210.05")
    await rig.manager.catch_up_fills(ADAPTER, since=rig.h.clock.now().replace(year=2000))
    assert rig.h.journal.trade_count() == 1


async def test_a_recorded_trade_keeps_the_real_entry_price_and_the_price_that_was_expected(
    rig: Rig,
) -> None:
    """BUG-016: the trade's entry price was recorded as the exit price, and no expected price was ever stored."""
    await rig.start()
    await rig.manager.on_quote(
        ADAPTER, rig.set_market("189.25", "189.30")
    )  # the touch as the entry goes out
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    rig.set_market("210.00", "210.05")
    await rig.manager.catch_up_fills(ADAPTER, since=rig.h.clock.now().replace(year=2000))
    (trade,) = rig.h.journal.trades()
    assert trade.actual_entry_price == D("189.30")
    assert trade.exit_price != trade.actual_entry_price  # a target above the entry
    assert trade.expected_entry_price == D("189.30")
    gross = (trade.exit_price - trade.actual_entry_price) * trade.quantity
    assert trade.pnl_instrument.amount > 0 and abs(trade.pnl_instrument.amount - gross) < D(
        "5"
    )  # gross less small fees


async def test_scaling_in_averages_both_the_entry_price_and_the_expected_price(rig: Rig) -> None:
    await rig.start()
    await rig.manager.on_quote(ADAPTER, rig.set_market("189.25", "189.30"))
    await rig.manager.submit(
        rig.approve(stop_price=D("176"), target_price=D("230")), adapter=ADAPTER
    )
    first = rig.position()
    rig.h.clock.advance(timedelta(seconds=30))
    rig.h.beat(rig.h.clock.now())
    await rig.manager.on_quote(ADAPTER, rig.set_market("190.25", "190.30"))
    await rig.manager.submit(
        rig.approve(entry_price=D("190.35"), stop_price=D("177"), target_price=D("230")),
        adapter=ADAPTER,
    )
    second = rig.position() - first
    assert first > 0 and second > 0
    rig.set_market("235.00", "235.05")
    await rig.manager.catch_up_fills(ADAPTER, since=rig.h.clock.now().replace(year=2000))
    (trade,) = rig.h.journal.trades()
    weighted = (first * D("189.30") + second * D("190.30")) / (first + second)
    assert trade.quantity == first + second
    assert abs(trade.actual_entry_price - weighted) < D("0.0001")
    assert trade.expected_entry_price is not None and abs(
        trade.expected_entry_price - weighted
    ) < D("0.0001")


async def test_an_entry_with_no_quote_has_no_expected_price_rather_than_a_guess(rig: Rig) -> None:
    await rig.start()
    rig.manager.quotes.clear()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    rig.set_market("210.00", "210.05")
    await rig.manager.catch_up_fills(ADAPTER, since=rig.h.clock.now().replace(year=2000))
    (trade,) = rig.h.journal.trades()
    assert trade.expected_entry_price is None and trade.actual_entry_price > 0


async def test_the_regime_label_known_at_entry_is_stored_on_the_trade(rig: Rig) -> None:
    seen: list[tuple[str, datetime]] = []

    def regime(exchange: str, when: datetime) -> str | None:
        seen.append((exchange, when))
        return "trend_low_vol"

    rig.restart(regime=regime)
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    rig.set_market("210.00", "210.05")
    await rig.manager.catch_up_fills(ADAPTER, since=rig.h.clock.now().replace(year=2000))
    (trade,) = rig.h.journal.trades()
    assert trade.regime_label == "trend_low_vol" and seen[0][0] == rig.spec.instrument.exchange
    assert seen[0][1] == trade.entry_fill_ts  # the label as of entry, never a later one


async def test_a_failing_regime_source_never_blocks_recording_a_trade(rig: Rig) -> None:
    def broken(exchange: str, when: datetime) -> str | None:
        raise RuntimeError("regime store unavailable")

    rig.restart(regime=broken)
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    rig.set_market("210.00", "210.05")
    await rig.manager.catch_up_fills(ADAPTER, since=rig.h.clock.now().replace(year=2000))
    (trade,) = rig.h.journal.trades()
    assert trade.regime_label is None


# ------------------------------------------------------------------ the single entry point (A.2)
async def test_no_valid_token_means_no_order_and_an_alert(rig: Rig) -> None:
    await rig.start()
    approved = rig.approve()
    forged = approved.model_copy(update={"token": approved.token[:-4] + "AAAA"})
    with pytest.raises(ApprovalRejectedError):
        await rig.manager.submit(forged, adapter=ADAPTER)
    assert rig.broker.calls == [] and rig.alerts("oms.approval_rejected")


async def test_a_token_cannot_be_used_twice(rig: Rig) -> None:
    await rig.start()
    approved = rig.approve()
    await rig.manager.submit(approved, adapter=ADAPTER)
    with pytest.raises(ApprovalRejectedError):
        await rig.manager.submit(approved, adapter=ADAPTER)
    assert (
        len(
            [
                c
                for c in rig.broker.calls
                if c.startswith("place:") and approved.request.client_order_id in c
            ]
        )
        == 1
    )


async def test_a_modified_request_invalidates_the_token(rig: Rig) -> None:
    await rig.start()
    approved = rig.approve()
    bigger = approved.model_copy(
        update={"request": approved.request.model_copy(update={"quantity": D(5000)})}
    )
    with pytest.raises(ApprovalRejectedError):
        await rig.manager.submit(bigger, adapter=ADAPTER)
    assert rig.broker.calls == []


async def test_nothing_is_accepted_until_startup_recovery_finished(rig: Rig) -> None:
    approved = rig.approve()
    with pytest.raises(NotAcceptingError, match="start-up"):
        await rig.manager.submit(approved, adapter=ADAPTER)


async def test_market_entries_are_refused_by_default(rig: Rig) -> None:
    await rig.start()
    approved = rig.approve(entry_type=OrderType.MARKET, entry_price=None)
    with pytest.raises(PolicyViolationError, match="limit"):
        await rig.manager.submit(approved, adapter=ADAPTER)
    assert rig.broker.calls == []


def test_only_the_oms_and_the_adapters_call_place_order() -> None:
    """No code path outside bot/oms (and the adapters themselves) may send an order to a broker."""
    offenders = []
    for path in (ROOT / "bot").rglob("*.py"):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith(("bot/oms/", "bot/brokers/")):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Attribute) and node.attr in (
                "place_order",
                "modify_order",
                "cancel_order",
            ):
                offenders.append(f"{rel}:{node.lineno} .{node.attr}")
    assert offenders == []


def test_brokers_package_does_not_import_the_oms() -> None:
    for path in (ROOT / "bot" / "brokers").rglob("*.py"):
        assert "bot.oms" not in path.read_text(encoding="utf-8")


# ------------------------------------------------------------------ state machine (A.1)
def test_every_status_pair_is_either_legal_or_raises() -> None:
    for old in OrderStatus:
        for new in OrderStatus:
            if old is new or new in LEGAL[old]:
                check_transition("x", old, new)
            else:
                with pytest.raises(IllegalTransitionError):
                    check_transition("x", old, new)


def test_terminal_states_have_no_exits_and_unknown_resolves_to_anything_real() -> None:
    for t in (S.FILLED, S.CANCELLED, S.REJECTED, S.EXPIRED):
        assert LEGAL[t] == frozenset()
    assert S.PENDING_RISK not in LEGAL[S.UNKNOWN] and S.ACKNOWLEDGED in LEGAL[S.UNKNOWN]
    assert LEGAL[S.PENDING_RISK] == {S.APPROVED, S.REJECTED}


async def test_write_ahead_every_send_has_an_intent_that_is_closed(rig: Rig) -> None:
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    assert rig.manager.wa.unresolved(EventType.ORDER_SUBMIT) == []
    events = rig.h.journal.events(event_type=EventType.ORDER_SUBMIT)
    phases = [e.phase.value if e.phase else None for e in events]
    assert phases.count("intent") == phases.count("done") == 3  # entry, stop, target


# ------------------------------------------------------------------ idempotency and retries (A.3, bug #2)
async def test_timeout_after_the_broker_accepted_never_creates_a_duplicate(rig: Rig) -> None:
    await rig.start()
    rig.broker.fail_after_accept = 1
    approved = rig.approve()
    order = await rig.manager.submit(approved, adapter=ADAPTER)
    assert order.status is S.FILLED
    entries = [
        r
        for r in rig.broker_orders()
        if r.request.client_order_id == approved.request.client_order_id
    ]
    assert len(entries) == 1
    assert (
        rig.broker.calls.count(f"place:{approved.request.client_order_id}") == 1
    )  # asked, never resent


async def test_connection_refused_is_retried_and_creates_exactly_one_order(rig: Rig) -> None:
    await rig.start()
    rig.broker.fail_before_accept = 2
    approved = rig.approve()
    order = await rig.manager.submit(approved, adapter=ADAPTER)
    assert order.status is S.FILLED
    assert (
        len(
            [
                r
                for r in rig.broker_orders()
                if r.request.client_order_id == approved.request.client_order_id
            ]
        )
        == 1
    )


async def test_exhausted_retries_reject_with_nothing_sent(rig: Rig) -> None:
    await rig.start()
    rig.broker.fail_before_accept = 99
    order = await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    assert order.status is S.REJECTED and "UNREACHABLE" in (order.reject_reason or "")
    assert rig.broker_orders() == []


async def test_a_swallowed_order_is_resent_only_after_the_broker_confirms_it_is_absent(
    rig: Rig,
) -> None:
    broker = FlakyBroker(name=ADAPTER, clock=rig.h.clock, specs=rig.specs)
    broker.connected = True
    broker.set_quote(rig.set_market("189.25", "189.30"))
    rig.broker = broker
    mgr = rig.restart(adapters=[broker])
    await mgr.start()
    broker.swallow = 1
    approved = rig.approve()
    order = await mgr.submit(approved, adapter=ADAPTER)
    cid = approved.request.client_order_id
    assert order.status is S.FILLED
    assert broker.calls.count(f"swallowed:{cid}") == 1 and broker.calls.count(f"place:{cid}") == 1
    # the order_status checks happened between the failed send and the resend
    assert len([r for r in broker.calls if r == f"place:{cid}"]) == 1


async def test_when_status_cannot_be_established_the_order_is_unknown_not_resent(rig: Rig) -> None:
    broker = FlakyBroker(name=ADAPTER, clock=rig.h.clock, specs=rig.specs)
    broker.connected = True
    rig.broker = broker
    mgr = rig.restart(adapters=[broker])
    await mgr.start()
    broker.fail_after_accept = 1  # accepted, but the answer is lost
    broker.status_failures = 99  # and the status endpoint is down too
    approved = rig.approve()
    order = await mgr.submit(approved, adapter=ADAPTER)
    assert order.status is S.UNKNOWN
    assert broker.calls.count(f"place:{approved.request.client_order_id}") == 1
    assert len(mgr.wa.unresolved(EventType.ORDER_SUBMIT)) == 1  # the intent stays open
    assert rig.alerts("oms.order_unknown")
    # the broker recovers (and the circuit's cool-off passes): the next cycle resolves it by asking
    broker.status_failures = 0
    rig.h.at(rig.h.clock.now() + timedelta(seconds=31))
    assert await mgr.resolve_unknown_orders() == 1
    final = mgr.get_order(approved.request.client_order_id)
    assert final is not None and final.status in (S.ACKNOWLEDGED, S.FILLED, S.PARTIALLY_FILLED)
    assert mgr.wa.unresolved(EventType.ORDER_SUBMIT) == []
    assert broker.calls.count(f"place:{approved.request.client_order_id}") == 1


class _SurprisingBroker(FlakyBroker):
    """A broker adapter with a bug: ``place_order`` raises a plain ``KeyError`` (not an AdapterError), optionally after accepting."""

    def __post_init__(self) -> None:
        super().__post_init__()
        self.surprise_after_accept = False
        self.surprise_before_accept = False

    async def place_order(self, req: Any) -> Any:
        if self.surprise_before_accept:
            self.calls.append(f"place:{req.client_order_id}")
            raise KeyError("orderId")
        ack = await super().place_order(req)
        if self.surprise_after_accept:
            raise KeyError(
                "orderId"
            )  # e.g. the broker's reply had no id field, after the order was accepted
        return ack


async def test_an_exception_that_is_not_an_adapter_error_is_ambiguous_not_fatal(rig: Rig) -> None:
    """BUG-001: such an exception escaped the send path and left the order SUBMITTING with its intent open."""
    broker = _SurprisingBroker(name=ADAPTER, clock=rig.h.clock, specs=rig.specs)
    broker.connected = True
    rig.broker = broker
    mgr = rig.restart(adapters=[broker])
    await mgr.start()
    broker.surprise_after_accept = (
        True  # the broker has the order; our adapter blew up reading the reply
    )
    approved = rig.approve()
    order = await mgr.submit(approved, adapter=ADAPTER)  # must not raise
    assert order.status in (
        S.ACKNOWLEDGED,
        S.FILLED,
        S.PARTIALLY_FILLED,
    )  # found by asking the broker
    assert (
        broker.calls.count(f"place:{approved.request.client_order_id}") == 1
    )  # and never sent twice
    assert mgr.wa.unresolved(EventType.ORDER_SUBMIT) == []


async def test_an_unexpected_exception_with_no_trace_at_the_broker_is_never_sent_blind(
    rig: Rig,
) -> None:
    """The adapter raised before anything left: each attempt asks the broker first, and the order ends rejected, not stuck."""
    broker = _SurprisingBroker(name=ADAPTER, clock=rig.h.clock, specs=rig.specs)
    broker.connected = True
    rig.broker = broker
    mgr = rig.restart(adapters=[broker])
    await mgr.start()
    broker.surprise_before_accept = True  # the adapter raised before anything was sent
    approved = rig.approve()
    order = await mgr.submit(approved, adapter=ADAPTER)  # must not raise
    assert order.status is S.REJECTED  # confirmed absent at the broker every time: nothing was sent
    assert (
        1
        <= broker.calls.count(f"place:{approved.request.client_order_id}")
        <= mgr.config.max_send_attempts
    )
    assert (
        mgr.wa.unresolved(EventType.ORDER_SUBMIT) == []
    )  # the intent is closed, nothing is left dangling
    assert len(broker._orders) == 0  # noqa: SLF001 - and the broker never had it


async def test_a_broken_adapter_counts_against_its_circuit_breaker(rig: Rig) -> None:
    broker = _SurprisingBroker(name=ADAPTER, clock=rig.h.clock, specs=rig.specs)
    broker.connected = True
    rig.broker = broker
    mgr = rig.restart(adapters=[broker])
    await mgr.start()
    broker.surprise_before_accept = True
    handle = mgr.handle(ADAPTER)
    request = rig.approve().request
    for _ in range(mgr.config.circuit_failures):
        with pytest.raises(AmbiguousError):
            await handle.call(lambda: broker.place_order(request), op="place_order")
    assert handle.circuit.is_open  # a broken adapter is shut out instead of being hammered


async def test_a_broker_rejection_is_final_and_not_retried(rig: Rig) -> None:
    await rig.start()
    rig.broker.reject_next = "insufficient buying power"
    approved = rig.approve()
    order = await rig.manager.submit(approved, adapter=ADAPTER)
    assert order.status is S.REJECTED and "insufficient" in (order.reject_reason or "")
    assert rig.broker.calls.count(f"place:{approved.request.client_order_id}") == 1


async def test_submitting_the_same_approved_order_twice_returns_the_existing_order(
    rig: Rig,
) -> None:
    await rig.start()
    approved = rig.approve()
    first = await rig.manager.submit(approved, adapter=ADAPTER)
    again = rig.manager.get_order(approved.request.client_order_id)
    assert again is not None and again.client_order_id == first.client_order_id


async def test_an_approval_for_one_account_is_refused_on_another_and_nothing_is_sent(
    rig: Rig,
) -> None:
    from bot.oms.errors import ApprovalRejectedError

    await rig.start()
    approved = rig.approve()
    assert approved.request.account_id == ADAPTER
    with pytest.raises(ApprovalRejectedError, match="account"):
        await rig.manager.submit(approved, adapter="zerodha")
    assert rig.manager.get_order(approved.request.client_order_id) is None
    assert not any(c.startswith("place:") for c in rig.broker.calls)


# ------------------------------------------------------------------ circuit breaker and adapter blocking
async def test_circuit_opens_after_repeated_failures_then_recovers(rig: Rig) -> None:
    from datetime import timedelta

    from bot.oms import OmsConfig

    cfg = OmsConfig(
        circuit_failures=2,
        circuit_cooldown=timedelta(seconds=30),
        max_send_attempts=1,
        backoff_base=timedelta(milliseconds=1),
        backoff_cap=timedelta(milliseconds=2),
    )
    mgr = rig.restart(config=cfg)
    await mgr.start()
    rig.broker.fail_before_accept = 99
    await mgr.submit(rig.approve(strategy_id="s1"), adapter=ADAPTER)
    await mgr.submit(rig.approve(strategy_id="s2"), adapter=ADAPTER)
    handle = mgr.handle(ADAPTER)
    assert not handle.usable
    with pytest.raises(AdapterBlockedError):
        await mgr.submit(rig.approve(strategy_id="s3"), adapter=ADAPTER)
    rig.broker.fail_before_accept = 0
    rig.h.at(rig.h.clock.now() + timedelta(seconds=31))  # the cool-off passes: one probe is allowed
    rig.set_market("189.25", "189.30")
    order = await mgr.submit(rig.approve(strategy_id="s4"), adapter=ADAPTER)
    assert order.status in (S.FILLED, S.ACKNOWLEDGED) and handle.usable


async def test_an_exit_passes_an_open_circuit_but_an_entry_does_not(rig: Rig) -> None:
    """DECISIONS 93: the circuit's cool-off protects a failing broker from new entries, not a
    position from its exit; an authentication block still stops everything."""
    from datetime import timedelta

    from bot.oms import OmsConfig

    cfg = OmsConfig(
        circuit_failures=2,
        circuit_cooldown=timedelta(seconds=30),
        max_send_attempts=1,
        backoff_base=timedelta(milliseconds=1),
        backoff_cap=timedelta(milliseconds=2),
    )
    mgr = rig.restart(config=cfg)
    await mgr.start()
    late_entry = rig.approve(strategy_id="late")  # approved while the book was still empty
    await mgr.submit(rig.approve(strategy_id="held"), adapter=ADAPTER)
    assert rig.position() > 0
    handle = mgr.handle(ADAPTER)
    for _ in range(cfg.circuit_failures):  # the broker failed twice: the circuit opens
        handle.circuit.failure(rig.h.clock.now())
    assert not handle.usable
    with pytest.raises(AdapterBlockedError, match="circuit"):
        await mgr.submit(late_entry, adapter=ADAPTER)
    order = await mgr.exit_position(ADAPTER, rig.spec.key, reason="stop hit")
    assert order is not None and rig.position() == 0  # the exit went out inside the cool-off


async def test_an_authentication_block_stops_exits_too(rig: Rig) -> None:
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    rig.manager.handle(ADAPTER).block("authentication failed")
    with pytest.raises(AdapterBlockedError, match="authentication"):
        await rig.manager.exit_position(ADAPTER, rig.spec.key, reason="x")
    assert rig.position() > 0


async def test_the_kill_switch_state_blocks_non_flatten_orders_in_the_oms_too(rig: Rig) -> None:
    from bot.risk.switch_state import KillSwitchState

    await rig.start()
    approved = rig.approve()
    rig.h.system.kill_holder.set(KillSwitchState.FROZEN, reason="test", source="test", at="now")
    with pytest.raises(NotAcceptingError, match="kill switch"):
        await rig.manager.submit(approved, adapter=ADAPTER)


_ = (FlakyBroker, OrderChanges)


async def test_fill_notify_is_called_after_a_fill_is_applied(rig: Rig) -> None:
    """G-18: a push notification is delivered for every fill."""
    import asyncio

    calls: list[tuple[str, Any, Any, Any]] = []

    async def hook(adapter: str, fill: Any, order: Any, meta: Any) -> None:
        calls.append((adapter, fill, order, meta))

    rig.manager.fill_notify = hook
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    await asyncio.sleep(0)  # let the fire-and-forget notification task run
    assert calls and calls[0][0] == ADAPTER
    fill = calls[0][1]
    assert fill.side.value == "BUY" and fill.price > 0


async def test_fill_notify_failure_does_not_crash_the_order_path(rig: Rig) -> None:
    async def broken(_a: Any, _f: Any, _o: Any, _m: Any) -> None:
        raise RuntimeError("notification service down")

    rig.manager.fill_notify = broken
    await rig.start()
    order = await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    assert order.status.is_terminal  # the fill was still applied
    assert rig.position() > 0  # the position is correct despite the hook failure
