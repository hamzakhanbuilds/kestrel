"""The trade journal records whole round trips with full attribution (SPEC §7.1; gap G-06).

Regression tests for BUG-034 (entry commission missing from costs), BUG-035 (signal and order times
taken from the closing order), BUG-036 (P&L ignored the price divisor), BUG-039 (partial exits were
left out of the trade) and BUG-040 (the consecutive-loss breaker was never fed by the running bot).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal as D
from typing import Any

from bot.core.money import Money
from bot.core.orders import Fill
from tests.oms.rig import Rig
from tests.risk.harness import ADAPTER, aapl


async def feed(rig: Rig, fee: str | None = None) -> list[Fill]:
    """Deliver the broker's fills the OMS has not seen yet, each with ``fee`` USD commission."""
    delivered: list[Fill] = []
    for fill in list(rig.broker._fills):  # noqa: SLF001
        priced = fill.model_copy(update={"fees": Money.of(fee, "USD")}) if fee else fill
        if await rig.manager.on_fill(ADAPTER, priced):  # a fill already booked is ignored
            delivered.append(priced)
    return delivered


async def opened(rig: Rig, *, attribution: dict[str, str] | None = None, fee: str = "1.00") -> Any:
    await rig.start()
    rig.hold_fills = True
    await rig.manager.on_quote(ADAPTER, rig.set_market("189.25", "189.30"))  # the touch at entry
    approved = rig.approve()
    await rig.manager.submit(approved, adapter=ADAPTER, attribution=attribution)
    await feed(rig, fee)
    assert rig.position() > 0
    return approved


async def close(rig: Rig, *, fraction: D = D(1), fee: str = "1.50") -> None:
    await rig.manager.exit_position(ADAPTER, rig.spec.key, reason="test", fraction=fraction)
    await feed(rig, fee)


async def test_costs_include_the_entry_commission_and_times_come_from_the_entry(
    rig: Rig,
) -> None:
    signal_ts = rig.h.clock.now() - timedelta(seconds=90)
    approved = await opened(
        rig,
        attribution={
            "signal_ts": signal_ts.isoformat(),
            "parameters_hash": "p" * 64,
            "ai_verdict": "approve",
            "ai_thesis": "breakout on volume",
        },
    )
    rig.h.at(rig.h.clock.now() + timedelta(hours=2))
    rig.set_market("190.25", "190.30")
    await close(rig)
    trades = rig.h.journal.trades()
    assert len(trades) == 1
    t = trades[0]
    entry_fills = 1
    assert t.costs.amount == D("1.00") * entry_fills + D("1.50")  # BUG-034: the entry fee counts
    gross = (t.exit_price - t.actual_entry_price) * t.quantity
    assert t.pnl_base.amount == gross - t.costs.amount
    assert t.signal_ts == signal_ts  # BUG-035: the entry's signal, not the closing order
    assert t.order_ts == approved.request.created_at
    assert t.parameters_hash == "p" * 64
    assert (t.ai_verdict, t.ai_thesis) == ("approve", "breakout on volume")
    assert t.slippage is not None and t.expected_entry_price is not None
    assert t.mae is not None and t.mfe is not None and t.mfe >= 0 and t.mae >= 0


async def test_partial_exits_are_part_of_the_round_trip(rig: Rig) -> None:
    await opened(rig)
    held = rig.position()
    rig.set_market("191.25", "191.30")
    await close(rig, fraction=D("0.5"))
    assert rig.h.journal.trades() == []  # still open: no trade yet
    rig.set_market("189.25", "189.30")
    await close(rig)
    trades = rig.h.journal.trades()
    assert len(trades) == 1 and trades[0].quantity == held  # BUG-039: both exits, one trade
    assert trades[0].costs.amount == D("1.00") + D("1.50") + D("1.50")


async def test_the_quantity_extremes_give_mae_and_mfe(rig: Rig) -> None:
    await opened(rig)
    for bid, ask in (("185.00", "185.05"), ("195.00", "195.05")):
        q = rig.set_market(bid, ask)
        await rig.manager.on_quote(ADAPTER, q)
    rig.set_market("190.00", "190.05")
    await close(rig)
    t = rig.h.journal.trades()[0]
    # extremes are the reference (last) prices seen while the long was open
    assert t.mae == t.actual_entry_price - D("185.05")
    assert t.mfe == D("195.05") - t.actual_entry_price


async def test_pence_quoted_pnl_is_divided_by_the_price_divisor(
    make_rig: Callable[..., Rig],
) -> None:
    """BUG-036: an LSE stock in pence; a 10p move on 100 shares is GBP-equivalent 10, not 1,000."""
    rig = make_rig(spec=aapl(price_divisor=D(100)))
    await opened(rig, fee="0")
    entry = rig.manager.store.position(ADAPTER, rig.spec.key)
    assert entry is not None
    rig.set_market(str(entry.avg_price + 10), str(entry.avg_price + D("10.05")))
    await close(rig, fee="0")
    t = rig.h.journal.trades()[0]
    expected = (t.exit_price - t.actual_entry_price) * t.quantity / 100
    assert t.pnl_instrument.amount == expected


async def test_consecutive_losing_round_trips_pause_the_strategy(rig: Rig) -> None:
    """BUG-040: the running bot now feeds every closed round trip to the consecutive-loss breaker."""
    await rig.start()
    rig.hold_fills = True
    limit = rig.h.system.effective_limits().consecutive_loss_limit
    for _ in range(limit):
        rig.h.at(rig.h.clock.now() + timedelta(seconds=30))  # past the duplicate-order window
        rig.set_market("189.25", "189.30")
        await rig.manager.submit(rig.approve(), adapter=ADAPTER)
        await feed(rig, "1.00")
        rig.set_market("188.00", "188.05")
        await close(rig)
    day = rig.h.clock.now().date()
    assert "trend" in rig.h.system.breaker_state(day).paused_strategies
    assert rig.alerts("oms.strategy_paused")
