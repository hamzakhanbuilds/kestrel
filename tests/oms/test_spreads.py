"""Defined-risk option spreads in the order system (gap G-03).

The invariant every test checks in its own way: **a short option never exists without its long leg**.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from decimal import Decimal as D
from typing import Any

from bot.core.enums import Side
from bot.core.instruments import InstrumentSpec
from bot.core.market import Quote
from bot.risk.options import SpreadLeg, VerticalSpread
from tests.oms.rig import Rig
from tests.risk.harness import ADAPTER, quote_for
from tests.risk.test_components import option

EXPIRY = date(2026, 11, 20)


class Book:
    """A bear call spread on the rig: sell the 190 call at 5.00, buy the 200 call at 2.00
    (credit 3, width 10, maximum loss 7 per share)."""

    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.long, self.short = option("200"), option("190")
        for spec in (self.long, self.short):
            rig.specs[spec.key] = spec
            rig.manager.specs[spec.key] = spec
            rig.broker.specs[spec.key] = spec
        self.quote(self.long, "1.95", "2.00")
        self.quote(self.short, "5.00", "5.05")

    def quote(self, spec: InstrumentSpec, bid: str, ask: str) -> Quote:
        now = self.rig.h.clock.now()
        q = Quote(
            instrument_key=spec.key,
            bid=D(bid),
            ask=D(ask),
            last=D(bid),
            exchange_ts=now,
            receive_ts=now,
        )
        self.rig.broker.set_quote(q)
        self.rig.manager.quotes[spec.key] = q
        return q

    def approvals(self) -> tuple[Any, ...]:
        h = self.rig.h
        spread = VerticalSpread(
            SpreadLeg(self.long, Side.BUY, D("2.00")),
            SpreadLeg(self.short, Side.SELL, D("5.00")),
            "options_spreads",
            "1",
            "test",
        )
        ctxs = []
        for leg in (spread.long_leg, spread.short_leg):
            q = quote_for(leg.spec, last=str(leg.limit_price), spread="0.05")
            ctxs.append(
                h.ctx(
                    leg.spec, quote=q, freshness=h.guard.evaluate(q, h.clock.now()), atr=D(1),
                    options_opt_in=True, accounts=(h.account(equity="1000000"),),
                )
            )  # fmt: skip
        decision = h.engine.evaluate_spread(spread, *ctxs)
        assert decision.approved, decision.reason
        return decision.approved_orders

    async def open(self) -> Any:
        return await self.rig.manager.spreads.open(
            self.approvals(), ADAPTER, width=D(10), expiry=EXPIRY
        )

    def position(self, spec: InstrumentSpec) -> D:
        p = self.rig.manager.store.position(ADAPTER, spec.key)
        return p.quantity if p else D(0)

    def sent(self) -> list[tuple[str, Side]]:
        return [
            (r.request.instrument.key, r.request.side) for r in self.rig.broker._orders.values()
        ]  # noqa: SLF001


async def started(make_rig: Callable[..., Rig]) -> tuple[Rig, Book]:
    rig = make_rig()
    book = Book(rig)
    await rig.start()
    return rig, book


async def test_a_spread_opens_long_leg_first_and_carries_no_per_leg_stop(
    make_rig: Callable[..., Rig],
) -> None:
    rig, book = await started(make_rig)
    record = await book.open()
    assert record is not None and record.status == "open"
    assert record.quantity == 7 and record.credit == D(3) and record.max_loss == D(7)
    assert book.sent() == [(book.long.key, Side.BUY), (book.short.key, Side.SELL)]  # long first
    assert book.position(book.long) == 7 and book.position(book.short) == -7
    assert rig.manager.store.protection(ADAPTER, book.long.key) is None
    assert rig.manager.store.protection(ADAPTER, book.short.key) is None
    assert rig.live_stops() == []  # a stop on one leg could leave the other naked
    await rig.manager.protection.tick()  # the stop watchdog leaves spread legs to the spread guard
    assert book.position(book.short) == -7 and not rig.alerts("oms.unprotected_flatten")


async def test_a_long_leg_that_does_not_fill_aborts_before_anything_is_sold(
    make_rig: Callable[..., Rig],
) -> None:
    rig, book = await started(make_rig)
    book.quote(book.long, "2.10", "2.20")  # the 2.00 limit is not marketable
    record = await book.open()
    assert record is not None and record.status == "aborted"
    assert all(side is Side.BUY for _, side in book.sent())  # the short leg was never sent
    assert book.position(book.short) == 0 and book.position(book.long) == 0


async def test_a_short_leg_that_does_not_fill_sells_the_long_again(
    make_rig: Callable[..., Rig],
) -> None:
    rig, book = await started(make_rig)
    book.quote(book.short, "4.80", "4.90")  # the 5.00 sell limit is not marketable
    record = await book.open()
    assert record is not None and record.status == "aborted"
    assert book.position(book.short) == 0 and book.position(book.long) == 0
    assert book.sent()[0] == (book.long.key, Side.BUY)


async def test_the_guard_closes_at_the_loss_stop_short_leg_first(
    make_rig: Callable[..., Rig],
) -> None:
    rig, book = await started(make_rig)
    record = await book.open()
    assert record is not None
    assert await rig.manager.spreads.check() == []  # nothing to do yet
    book.quote(book.short, "8.50", "8.60")
    book.quote(book.long, "0.50", "0.55")  # closing costs 8.10: a loss of 5.10 >= half of 7
    assert await rig.manager.spreads.check() == [record.group_id]
    closing = book.sent()[2:]
    assert closing == [(book.short.key, Side.BUY), (book.long.key, Side.SELL)]  # short first
    assert book.position(book.short) == 0 and book.position(book.long) == 0
    assert rig.manager.spreads.active() == []


async def test_the_guard_takes_profit_and_closes_before_expiry(
    make_rig: Callable[..., Rig],
) -> None:
    rig, book = await started(make_rig)
    record = await book.open()
    assert record is not None
    book.quote(book.short, "1.40", "1.45")
    book.quote(book.long, "0.20", "0.25")  # closing costs 1.25: 1.75 of the 3.00 credit kept
    assert await rig.manager.spreads.check() == [record.group_id]
    assert rig.manager.spreads.active() == []


async def test_a_spread_is_closed_days_before_expiry(make_rig: Callable[..., Rig]) -> None:
    rig, book = await started(make_rig)
    record = await book.open()
    assert record is not None
    rig.h.at(rig.h.clock.now().replace(month=11, day=16))  # four days before 20 November
    book.quote(book.long, "1.95", "2.00")
    book.quote(book.short, "5.00", "5.05")
    assert await rig.manager.spreads.check() == [record.group_id]
    assert book.position(book.short) == 0


async def test_a_short_that_cannot_be_bought_back_keeps_the_long(
    make_rig: Callable[..., Rig],
) -> None:
    rig, book = await started(make_rig)
    record = await book.open()
    assert record is not None
    rig.gateway.refuse = True  # the buy-back is refused
    assert not await rig.manager.spreads.close(record.group_id, "test")
    assert book.position(book.short) == -7 and book.position(book.long) == 7  # never naked
    assert rig.alerts("oms.spread_close_pending")
    rig.gateway.refuse = False
    await rig.manager.spreads.check()  # retried on the next cycle
    assert book.position(book.short) == 0 and book.position(book.long) == 0


async def test_an_interrupted_open_is_unwound_on_the_next_cycle(
    make_rig: Callable[..., Rig],
) -> None:
    """A crash after the long leg filled, before the short leg was sent."""
    rig, book = await started(make_rig)
    approvals = book.approvals()
    long_ap = next(a for a in approvals if a.request.side is Side.BUY)
    from bot.oms.spreads import SpreadRecord  # noqa: PLC0415

    rig.manager.spreads._save(  # noqa: SLF001 - the record written before the crash
        SpreadRecord(long_ap.group_id or "g", ADAPTER, "options_spreads", book.long.key,
                     book.short.key, "opening", width=D(10), expiry=EXPIRY)
    )  # fmt: skip
    await rig.manager.submit(long_ap, adapter=ADAPTER)
    assert book.position(book.long) == 7
    restarted = rig.restart()
    await restarted.start()
    assert not rig.alerts("oms.unprotected_at_start")  # a spread leg, not a bare position
    await restarted.spreads.check()
    assert book.position(book.long) == 0 and book.position(book.short) == 0


async def test_the_kill_switch_flattens_short_options_before_long_ones(
    make_rig: Callable[..., Rig],
) -> None:
    from bot.oms import OmsKillSwitch  # noqa: PLC0415

    rig, book = await started(make_rig)
    await book.open()
    targets = await OmsKillSwitch(rig.manager).flatten_targets(ADAPTER)
    keys = [t.spec.key for t in targets]
    assert keys.index(book.short.key) < keys.index(book.long.key)


async def test_the_kill_switch_never_sells_a_long_leg_while_its_short_is_open(
    make_rig: Callable[..., Rig],
) -> None:
    from bot.oms import OmsKillSwitch  # noqa: PLC0415

    rig, book = await started(make_rig)
    await book.open()
    sent_before = len(book.sent())
    fake = type("Approved", (), {})()
    fake.request = type("R", (), {"instrument": book.long.instrument})()
    await OmsKillSwitch(rig.manager).submit(fake, ADAPTER)  # type: ignore[arg-type]
    assert len(book.sent()) == sent_before and rig.alerts("oms.spread_long_kept")
    assert book.position(book.long) == 7


async def test_bug_046_a_cycle_during_an_open_does_not_unwind_the_leg_in_flight(
    make_rig: Callable[..., Rig],
) -> None:
    """The OMS cycle calls ``check()`` while ``open()`` is between its legs: the half-open record must
    not be repaired as if a crash had interrupted it."""
    rig, book = await started(make_rig)
    spreads = rig.manager.spreads
    real = spreads._settle  # noqa: SLF001
    calls = 0

    async def settle_then_cycle(adapter: str, cid: str) -> Any:
        nonlocal calls
        order = await real(adapter, cid)
        calls += 1
        if calls == 1:  # the long leg has just filled; the short is not sent yet
            assert await spreads.check() == []
        return order

    spreads._settle = settle_then_cycle  # type: ignore[method-assign]  # noqa: SLF001
    record = await book.open()
    assert record is not None and record.status == "open"
    assert book.position(book.long) == 7 and book.position(book.short) == -7


async def test_bug_046_a_cycle_during_a_close_does_not_close_twice(
    make_rig: Callable[..., Rig],
) -> None:
    rig, book = await started(make_rig)
    record = await book.open()
    assert record is not None
    spreads = rig.manager.spreads
    real = rig.manager.exit_position
    nested: list[list[str]] = []

    async def exit_then_cycle(*a: Any, **kw: Any) -> Any:
        result = await real(*a, **kw)
        if not nested:
            nested.append(await spreads.check())  # a cycle while this close is still running
        return result

    rig.manager.exit_position = exit_then_cycle  # type: ignore[method-assign]
    assert await spreads.close(record.group_id, "test")
    assert nested == [[]]  # the cycle left the closing spread alone
    assert len(book.sent()) == 4  # open: 2 orders, close: 2 orders, none doubled


async def test_bug_048_critical_margin_closes_a_spread_short_leg_first_not_a_lone_long(
    make_rig: Callable[..., Rig],
) -> None:
    from tests.oms.test_margin_monitor import summary  # noqa: PLC0415

    rig, book = await started(make_rig)
    record = await book.open()
    assert record is not None
    opened = len(book.sent())
    key = await rig.manager.margin.check(ADAPTER, summary(rig, "95000", "5000"))
    assert key in (book.short.key, book.long.key)
    closing = book.sent()[opened:]
    assert closing == [
        (book.short.key, Side.BUY),
        (book.long.key, Side.SELL),
    ]  # never the long alone
    assert book.position(book.short) == 0 and book.position(book.long) == 0
    assert rig.manager.spreads.active() == []
