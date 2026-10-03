"""Kill switch: freeze/flatten across adapters within 5 s (mocked latency), idempotent,
persisted before side effects, fallback for sessions that refuse market orders, 2FA re-arm."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from bot.core.enums import OrderType, ProductType
from bot.core.instruments import InstrumentSpec
from bot.markets import MarketState
from bot.risk.keys import StaticKeyProvider
from bot.risk.killswitch import FlattenTarget, KillSwitchStateHolder
from bot.risk.state import MemoryStateStore
from bot.risk.switch_state import KillSwitchState
from bot.risk.tokens import ApprovedOrder
from bot.risk.twofactor import TotpVerifier, totp_at
from tests.risk.harness import ADAPTER, NOW, Harness, aapl, quote_for
from tests.samples import nifty_future, nse_equity


class MockOMS:
    """Adapters with simulated latency; records every call."""

    def __init__(
        self,
        targets: dict[str, list[FlattenTarget]],
        latency: float = 0.3,
        fail: set[str] | None = None,
    ):
        self._targets = targets
        self.latency = latency
        self.fail = fail or set()
        self.cancelled: list[str] = []
        self.submitted: list[ApprovedOrder] = []

    def adapters(self) -> Sequence[str]:
        return list(self._targets)

    async def cancel_all_orders(self, adapter: str) -> int:
        await asyncio.sleep(self.latency)
        if adapter in self.fail:
            raise ConnectionError("broker unreachable")
        self.cancelled.append(adapter)
        return 3

    async def flatten_targets(self, adapter: str) -> list[FlattenTarget]:
        await asyncio.sleep(self.latency)
        return list(self._targets[adapter])

    async def submit(self, approved: ApprovedOrder, adapter: str) -> None:
        await asyncio.sleep(self.latency)
        self.submitted.append(approved)
        # once flattened, the broker reports no position
        self._targets[approved.request.instrument.exchange] = []  # type: ignore[index]


def target(spec: InstrumentSpec, qty: str, adapter: str = ADAPTER, **kw: object) -> FlattenTarget:
    market = kw.pop("market", MarketState(as_of=NOW))
    return FlattenTarget(
        adapter=adapter,
        spec=spec,
        position_quantity=D(qty),
        product=kw.pop("product", ProductType.CASH),
        market=market,
        **kw,
    )  # type: ignore[arg-type]


def many_adapters(n: int = 6) -> dict[str, list[FlattenTarget]]:
    out: dict[str, list[FlattenTarget]] = {}
    for i in range(n):
        specs = [
            aapl().model_copy(
                update={"instrument": aapl().instrument.model_copy(update={"symbol": f"S{i}{j}"})}
            )
            for j in range(3)
        ]
        out[f"broker{i}"] = [
            target(s, str(10 * (j + 1)) if j % 2 == 0 else f"-{10 * (j + 1)}", f"broker{i}")
            for j, s in enumerate(specs)
        ]
    return out


async def test_freeze_blocks_new_orders_and_is_idempotent(h: Harness) -> None:
    oms = MockOMS(many_adapters())
    ctl = h.system.kill_switch(oms, h.clock)
    report = await ctl.freeze("manual", "dashboard")
    assert report.state is KillSwitchState.FROZEN and sorted(oms.cancelled) == sorted(
        oms.adapters()
    )
    assert (
        not h.evaluate().approved
        and "kill switch is frozen" in h.evaluate(h.signal(strategy_id="x")).reason
    )
    again = await ctl.freeze("manual again", "telegram")
    assert again.state is KillSwitchState.FROZEN


async def test_flatten_all_adapters_within_five_seconds(h: Harness) -> None:
    targets = many_adapters(6)
    oms = MockOMS(targets, latency=0.3)
    ctl = h.system.kill_switch(oms, h.clock)
    started = time.monotonic()
    report = await ctl.flatten("drawdown", "cli")
    elapsed = time.monotonic() - started
    assert elapsed < 5, elapsed
    assert report.state is KillSwitchState.FLATTENED and report.complete
    assert len(report.submitted) == 18 and len(oms.submitted) == 18
    for approved in oms.submitted:
        assert approved.request.reduce_only and approved.request.order_type is OrderType.MARKET
        assert h.system.verify_approval(
            approved, h.clock.now()
        ).ok  # every flatten order is a real approval
    sells = [a for a in oms.submitted if a.request.side.value == "SELL"]
    assert len(sells) == 12  # 2 long positions per adapter -> SELL; 1 short -> BUY


async def test_flatten_is_persisted_before_side_effects(h: Harness) -> None:
    store = h.store
    oms = MockOMS(many_adapters(1), latency=0.05)

    seen: list[str] = []
    original = oms.cancel_all_orders

    async def spy(adapter: str) -> int:
        seen.append(KillSwitchStateHolder(store).state.value)  # what a restart would see
        return await original(adapter)

    oms.cancel_all_orders = spy  # type: ignore[method-assign]
    await h.system.kill_switch(oms, h.clock).flatten("t", "t")
    assert seen == ["flattening"]
    assert KillSwitchStateHolder(store).state is KillSwitchState.FLATTENED  # survives restart


async def test_failures_and_budget_overrun_leave_it_incomplete(h: Harness) -> None:
    oms = MockOMS(many_adapters(2), latency=0.05, fail={"broker1"})
    report = await h.system.kill_switch(oms, h.clock).flatten("t", "t")
    assert report.state is KillSwitchState.FLATTEN_INCOMPLETE and "cancel:broker1" in report.errors
    slow = MockOMS(many_adapters(2), latency=2)
    report = await h.system.kill_switch(slow, h.clock, budget=timedelta(seconds=1)).flatten(
        "t", "t"
    )
    assert report.state is KillSwitchState.FLATTEN_INCOMPLETE and "flatten" in report.errors
    assert "kill_switch.flatten" in h.system.alerts.codes()  # type: ignore[attr-defined]


async def test_market_orders_refused_in_preopen_fall_back_to_marketable_limit(h: Harness) -> None:
    when = datetime(2026, 10, 1, 3, 35, tzinfo=UTC)  # 09:05 IST: NSE pre-open accepts LIMIT only
    h.at(when)
    spec = nse_equity()
    state = MarketState(as_of=when, prev_close=D(2500))
    oms = MockOMS(
        {
            ADAPTER: [
                target(
                    spec,
                    "40",
                    market=state,
                    product=ProductType.CNC,
                    quote=quote_for(spec, last="2500.00", at=when),
                )
            ]
        },
        latency=0.01,
    )
    report = await h.system.kill_switch(oms, h.clock).flatten("t", "t")
    assert report.complete, report
    order = oms.submitted[0].request
    assert order.order_type is OrderType.LIMIT and order.limit_price == D(
        "2000.00"
    )  # circuit lower band


async def test_position_that_cannot_be_closed_now_is_reported(h: Harness) -> None:
    weekend = datetime(2026, 10, 3, 15, tzinfo=UTC)
    h.at(weekend)
    oms = MockOMS(
        {ADAPTER: [target(aapl(), "10", market=MarketState(as_of=weekend))]}, latency=0.01
    )
    report = await h.system.kill_switch(oms, h.clock).flatten("t", "t")
    assert report.state is KillSwitchState.FLATTEN_INCOMPLETE and report.pending


async def test_freeze_quantity_positions_are_flagged_for_slicing(h: Harness) -> None:
    when = datetime(2026, 10, 1, 5, 0, tzinfo=UTC)
    h.at(when)
    oms = MockOMS(
        {
            ADAPTER: [
                target(
                    nifty_future(),
                    "-3600",
                    market=MarketState(as_of=when),
                    product=ProductType.NRML,
                )
            ]
        },
        latency=0.01,
    )
    await h.system.kill_switch(oms, h.clock).flatten("t", "t")
    assert oms.submitted[0].requires_slicing and oms.submitted[0].request.quantity == D(3600)


async def test_rearm_requires_2fa(h: Harness) -> None:
    oms = MockOMS(many_adapters(1), latency=0.01)
    ctl = h.system.kill_switch(oms, h.clock)
    await ctl.freeze("t", "t")
    secret = b"2" * 32
    verifier = TotpVerifier(StaticKeyProvider(secret))
    assert not ctl.rearm("ops", "123456", verifier)
    assert ctl.state is KillSwitchState.FROZEN
    assert ctl.rearm("ops", totp_at(secret, h.clock.now()), verifier)
    assert ctl.state is KillSwitchState.ARMED and ctl.rearm("ops", "", verifier)
    assert h.evaluate(h.signal(strategy_id="after")).approved
    assert [e["state"] for e in h.system.kill_holder.history][-3:] == [
        "freezing",
        "frozen",
        "armed",
    ]


def test_state_persists_across_restart() -> None:
    store = MemoryStateStore()
    KillSwitchStateHolder(store).set(KillSwitchState.FROZEN, reason="r", source="s", at="t")
    assert KillSwitchStateHolder(store).state is KillSwitchState.FROZEN
    store.fail_writes = True
    holder = KillSwitchStateHolder(store)
    with pytest.raises(Exception):  # noqa: B017 - persisting first: failure leaves state unchanged
        holder.set(KillSwitchState.ARMED, reason="r", source="s", at="t")
    assert holder.state is KillSwitchState.FROZEN


def test_flatten_targets_unused_now_constant() -> None:
    assert NOW.tzinfo is UTC and datetime(2026, 1, 1, tzinfo=UTC) < NOW
