"""Margin monitor (SPEC §8.3 in-trade): CRITICAL margin reduces the largest-risk position first (gap G-09)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D
from typing import Any

from bot.core.enums import Side
from bot.core.money import Money
from bot.core.orders import AccountSummary
from bot.oms.margin import MarginMonitor
from bot.oms.store import ProtectionRow
from tests.oms.rig import Rig
from tests.risk.harness import ADAPTER, aapl


def summary(rig: Rig, used: str, available: str) -> AccountSummary:
    return AccountSummary(
        account_id="acct",
        broker=ADAPTER,
        equity=Money.of("100000", "USD"),
        cash=Money.of("100000", "USD"),
        margin_used=Money.of(used, "USD"),
        margin_available=Money.of(available, "USD"),
        as_of=rig.h.clock.now(),
    )


class Spy:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def __call__(self, adapter: str, key: str, **kw: Any) -> object:
        self.calls.append((adapter, key))
        return object()


def two_positions(rig: Rig) -> tuple[str, str]:
    """AAPL: 100 shares 10 above their stop (risk 1,000); MSFT: 50 shares 40 above (risk 2,000)."""
    msft = aapl(instrument=aapl().instrument.model_copy(update={"symbol": "MSFT"}))
    rig.specs[msft.key] = msft
    rig.manager.specs[msft.key] = msft
    now = rig.h.clock.now()
    store = rig.manager.store
    store.set_position(ADAPTER, rig.spec.key, D(100), D("190"), strategy_id="s", now=now)
    store.set_position(ADAPTER, msft.key, D(50), D("400"), strategy_id="s", now=now)
    for key, qty, stop in ((rig.spec.key, "100", "180"), (msft.key, "50", "360")):
        store.save_protection(
            ProtectionRow(
                adapter=ADAPTER, instrument_key=key, protects=Side.BUY, stop_price=D(stop),
                target_price=None, quantity=D(qty), kind="synthetic", stop_cid=None,
                target_cid=None, strategy_id="s", product="CASH", policy=None, updated_at=now,
            )
        )  # fmt: skip
    return rig.spec.key, msft.key


async def test_normal_and_warning_margin_close_nothing(rig: Rig) -> None:
    two_positions(rig)
    spy = Spy()
    rig.manager.exit_position = spy  # type: ignore[method-assign]
    assert await rig.manager.margin.check(ADAPTER, summary(rig, "10000", "90000")) is None
    assert await rig.manager.margin.check(ADAPTER, summary(rig, "75000", "25000")) is None
    assert spy.calls == []
    assert rig.alerts("oms.margin_warning")  # the warning level is announced, nothing is sold


async def test_critical_margin_closes_the_largest_risk_position_first(rig: Rig) -> None:
    aapl_key, msft_key = two_positions(rig)
    spy = Spy()
    rig.manager.exit_position = spy  # type: ignore[method-assign]
    started = await rig.manager.margin.check(ADAPTER, summary(rig, "95000", "5000"))
    assert started == msft_key  # MSFT risks 2,000 at its stop, AAPL 1,000
    assert spy.calls == [(ADAPTER, msft_key)]
    assert rig.alerts("oms.margin_critical") and rig.alerts("oms.margin_reduce")


async def test_it_waits_for_the_broker_before_the_next_reduction(rig: Rig) -> None:
    aapl_key, msft_key = two_positions(rig)
    spy = Spy()
    rig.manager.exit_position = spy  # type: ignore[method-assign]
    monitor: MarginMonitor = rig.manager.margin
    critical = summary(rig, "95000", "5000")
    await monitor.check(ADAPTER, critical)
    assert await monitor.check(ADAPTER, critical) is None  # still inside the settle time
    assert len(spy.calls) == 1
    rig.h.at(rig.h.clock.now() + monitor.settle + timedelta(seconds=1))
    rig.manager.store.set_position(
        ADAPTER, msft_key, D(0), D(0), strategy_id="s", now=rig.h.clock.now()
    )
    assert await monitor.check(ADAPTER, summary(rig, "95000", "5000")) == aapl_key
    assert spy.calls == [(ADAPTER, msft_key), (ADAPTER, aapl_key)]


async def test_a_critical_account_with_nothing_to_reduce_raises_an_alert(rig: Rig) -> None:
    spy = Spy()
    rig.manager.exit_position = spy  # type: ignore[method-assign]
    assert await rig.manager.margin.check(ADAPTER, summary(rig, "95000", "5000")) is None
    assert spy.calls == [] and rig.alerts("oms.margin_nothing_to_reduce")


async def test_unusable_limits_change_nothing_and_alert(rig: Rig) -> None:
    two_positions(rig)
    spy = Spy()
    rig.manager.exit_position = spy  # type: ignore[method-assign]

    def broken() -> object:
        raise ValueError("signature mismatch")

    rig.manager.risk.effective_limits = broken  # type: ignore[method-assign]
    assert await rig.manager.margin.check(ADAPTER, summary(rig, "99000", "1000")) is None
    assert spy.calls == [] and rig.alerts("oms.margin_unchecked")


async def test_critical_margin_really_closes_the_position_at_the_broker(rig: Rig) -> None:
    await rig.start()
    approved = rig.approve()
    await rig.manager.submit(approved, adapter=ADAPTER)
    assert rig.position() > 0
    await rig.manager.margin.check(ADAPTER, summary(rig, "95000", "5000"))
    assert rig.position() == 0  # closed through the Risk Engine's exit approval
    assert rig.live_stops() == []  # and its protection went with it
