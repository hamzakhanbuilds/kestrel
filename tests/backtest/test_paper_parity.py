"""Backtest versus paper: the same strategy on the same bars must trade the same way, within a documented tolerance.

The backtester fills a signal at the next bar's open with a cost model; the live pipeline (runner, Risk Engine, OMS, protective stops,
paper broker) sends a marketable limit at the quote available when the bar completes.  The two share the strategy, the Risk Engine's
sizing and the rule pack, so the *decisions* must match exactly; prices differ by the spread, the entry buffer and how a stop fills
inside a bar, so those are compared within stated tolerances (``docs/backtest-vs-paper.md``).
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D

from bot.backtest.engine import BacktestConfig, BacktestEngine
from bot.core.clock import ClockCheck
from bot.core.enums import Side
from bot.data.freshness import FreshnessGuard
from bot.interfaces.service import StrategySwitchboard
from bot.markets import RulePackRegistry
from bot.runtime.context import ContextBuilder
from bot.runtime.runner import StrategyBinding, StrategyRunner
from bot.runtime.state import AccountBook, BarStore, ClockState, QuoteBook
from tests.backtest.helpers import SmaCross, daily_bars
from tests.oms.conftest import make_rig  # noqa: F401
from tests.oms.rig import ADAPTER, Rig

# The documented tolerances (docs/backtest-vs-paper.md)
ENTRY_DAY_MATCH = D(
    "0.75"
)  # share of backtest entries also made on the same bar; every miss must be explained
ENTRY_PRICE_TOLERANCE_BPS = D(25)  # spread + the 10 bp entry buffer + tick rounding
EXIT_PRICE_TOLERANCE_BPS = D(
    60
)  # a stop that fills inside a bar can differ by more than an entry does
QUANTITY_TOLERANCE = D(
    "0.15"
)  # equity differs slightly through different fills: sizes may differ a little


async def paper_run(rig: Rig, bars: list, notes: dict[str, list[str]]) -> list:  # type: ignore[type-arg]
    h = rig.h
    store, quotes, accounts = BarStore(), QuoteBook(), AccountBook()
    builder = ContextBuilder(
        mode=h.mode, system=h.system, oms=rig.manager, registry=h.registry, fx=h.fx, guard=FreshnessGuard(timedelta(seconds=5)),
        clock=h.clock, bars=store, quotes=quotes, accounts=accounts,
        clock_state=ClockState(ClockCheck(True, D(3), "pool", D(500), "ok"), h.clock.now()),
    )  # fmt: skip
    runner = StrategyRunner(
        oms=rig.manager, system=h.system, builder=builder, bars=store, specs=rig.specs,
        bindings=[StrategyBinding(SmaCross(), (rig.spec.key,), ADAPTER)], switchboard=StrategySwitchboard(h.journal),
    )  # fmt: skip
    rig.manager.exit_gateway, rig.manager.repricer = runner, runner
    await rig.start()
    since = h.clock.now()

    def market(price: D) -> None:
        half = price * D("0.0001")  # a 2 bp spread
        quotes.update(rig.set_market(str(price - half), str(price + half), str(price), rig.spec))

    for i, bar in enumerate(bars):
        # the order goes out two hours into the next session (after the no-trade window, inside the continuous session)
        h.clock.set((bars[i + 1] if i + 1 < len(bars) else bar).exchange_ts + timedelta(hours=2))
        h.beat(h.clock.now())
        market(bar.close)
        accounts.update(ADAPTER, await rig.broker.account_summary(), h.clock.now())
        market(
            bars[i + 1].open if i + 1 < len(bars) else bar.close
        )  # what the market looks like as the order goes out
        report = await runner.on_bar(bar)
        if report.rejected or report.errors:
            day = (bars[i + 1] if i + 1 < len(bars) else bar).exchange_ts.date().isoformat()
            notes.setdefault(day, []).extend([*report.rejected, *report.errors])
        if i + 1 < len(bars):  # the next session: its low, then its high, then its close
            nxt = bars[i + 1]
            for price in (nxt.low, nxt.high, nxt.close):
                market(price)
            await rig.manager.catch_up_fills(ADAPTER, since=since)
    return h.journal.trades()


async def test_the_paper_pipeline_trades_like_the_backtester_on_the_same_bars(
    make_rig,
    registry: RulePackRegistry,  # type: ignore[no-untyped-def]  # noqa: F811
) -> None:
    rig = make_rig()
    bars = daily_bars(registry, rig.spec, n=330, seed=11)
    backtest = BacktestEngine.create(
        registry, [rig.spec], [SmaCross], BacktestConfig(start_equity=D(100_000))
    )
    expected = [
        t for t in backtest.run({rig.spec.key: bars}).trades if t.exit_reason != "end_of_data"
    ]  # the paper run leaves its last position open
    assert len(expected) >= 3, "the fixture must exercise several round trips"

    notes: dict[str, list[str]] = {}
    actual = await paper_run(rig, bars, notes)
    assert actual, "the paper pipeline made no trades"

    # decisions: the same signals reach the same outcome
    by_day = {t.entry_fill_ts.date(): t for t in actual}
    matched = [
        (e, by_day.get(e.opened_at.date())) for e in expected
    ]  # both fill in the session after the signal bar
    share = D(sum(1 for _, a in matched if a is not None)) / D(len(expected))
    listing = "\n".join(
        [
            f"backtest {e.opened_at:%Y-%m-%d} -> {e.closed_at:%Y-%m-%d} qty {e.quantity} @ {e.entry_price}/{e.exit_price} {e.exit_reason}"
            for e in expected
        ]
        + [
            f"paper    {a.entry_fill_ts:%Y-%m-%d} -> {a.closed_at:%Y-%m-%d} qty {a.quantity} @ {a.actual_entry_price}/{a.exit_price} {a.exit_reason}"
            for a in actual
        ]
    )
    assert share >= ENTRY_DAY_MATCH, (
        f"only {share:.0%} of backtest entries have a paper entry on the same bar\n{listing}\nrejections:\n"
        + "\n".join(notes)
    )

    # every entry the paper run did not make has a recorded reason on that very day (never a silent divergence):
    # the backtester decides at the signal bar's close, the live pipeline at the real price after the gap, so a stop that was
    # within five ATRs of the close can be farther than that from the real entry and the Risk Engine refuses it
    for e, a in matched:
        if a is None:
            reasons = notes.get(e.opened_at.date().isoformat(), [])
            assert any(r.startswith("stop:") and "ATR" in r for r in reasons), (
                e.opened_at,
                reasons,
            )

    # prices and sizes
    for e, a in matched:
        if a is None:
            continue
        entry_bps = abs(a.actual_entry_price - e.entry_price) / e.entry_price * 10_000
        exit_bps = abs(a.exit_price - e.exit_price) / e.exit_price * 10_000
        assert entry_bps <= ENTRY_PRICE_TOLERANCE_BPS, f"entry differs by {entry_bps:.1f} bps"
        assert exit_bps <= EXIT_PRICE_TOLERANCE_BPS, f"exit differs by {exit_bps:.1f} bps"
        assert a.side is Side.BUY and e.side is Side.BUY
        assert abs(a.quantity - e.quantity) / e.quantity <= QUANTITY_TOLERANCE, (
            a.quantity,
            e.quantity,
        )
