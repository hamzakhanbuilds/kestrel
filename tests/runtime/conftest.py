"""A runner wired to the OMS test rig: real Risk Engine, real journal, the paper broker."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal as D

import pytest

from bot.core.clock import ClockCheck
from bot.core.enums import Side, Timeframe
from bot.core.market import Bar
from bot.data.freshness import FreshnessGuard
from bot.interfaces.service import StrategySwitchboard
from bot.runtime.context import ContextBuilder
from bot.runtime.runner import StrategyBinding, StrategyRunner
from bot.runtime.state import AccountBook, BarStore, ClockState, QuoteBook
from bot.strategies.base import (
    ExitSignal,
    ParamSpace,
    Requirements,
    Strategy,
    StrategyAction,
    StrategyContext,
)
from tests.oms.conftest import make_rig, rig  # noqa: F401
from tests.oms.rig import ADAPTER, Rig
from tests.risk.harness import NOW

KEY = "XNAS:AAPL"


class Script(Strategy):
    """A strategy that does what the test tells it to, once per bar."""

    id = "script"

    def __init__(self) -> None:
        super().__init__()
        self.actions: list[StrategyAction] = []
        self.boom = False
        self.trail: D | None = None
        self.calls = 0

    @classmethod
    def parameters(cls) -> ParamSpace:
        return {}

    @classmethod
    def requirements(cls) -> Requirements:
        return Requirements(frozenset(), frozenset({Timeframe.D1}))

    def on_bar(self, ctx: StrategyContext, instrument_key: str) -> Sequence[StrategyAction]:
        self.calls += 1
        if self.boom:
            raise RuntimeError("strategy bug")
        out, self.actions = self.actions, []
        return out

    def update_stop(self, ctx: StrategyContext, instrument_key: str) -> D | None:
        return self.trail

    def buy(self, ctx: StrategyContext, stop: str = "180.35") -> StrategyAction:
        return self.make_signal(ctx, KEY, Side.BUY, D(stop), reason="test entry")

    def exit(self) -> StrategyAction:
        return ExitSignal(KEY, "test exit", self.id)


def bar_at(day: int, close: str = "189") -> Bar:
    ts = NOW - timedelta(days=60 - day)
    c = D(close)
    return Bar(
        instrument_key=KEY,
        timeframe=Timeframe.D1,
        open=c,
        high=c + 1,
        low=c - 2,
        close=c,
        volume=D(5_000_000),
        exchange_ts=ts,
        receive_ts=ts,
    )


@dataclass
class Live:
    rig: Rig
    runner: StrategyRunner
    builder: ContextBuilder
    strategy: Script
    bars: BarStore
    quotes: QuoteBook
    accounts: AccountBook
    switchboard: StrategySwitchboard
    day: int = 31

    async def refresh_account(self) -> None:
        summary = await self.rig.broker.account_summary()
        self.accounts.update(ADAPTER, summary, self.rig.h.clock.now())

    def quote(self, bid: str = "189.25", ask: str = "189.30") -> None:
        self.quotes.update(self.rig.set_market(bid, ask))

    async def next_bar(self) -> object:
        self.rig.h.beat(self.rig.h.clock.now())
        self.day += 1
        return await self.runner.on_bar(bar_at(self.day))


@pytest.fixture
async def live(rig: Rig) -> Live:  # noqa: F811
    h = rig.h
    bars, quotes, accounts = BarStore(), QuoteBook(), AccountBook()
    for d in range(1, 32):
        bars.add(bar_at(d, str(D("189") + D(d % 3))))
    builder = ContextBuilder(
        mode=h.mode, system=h.system, oms=rig.manager, registry=h.registry, fx=h.fx, guard=FreshnessGuard(timedelta(seconds=5)),
        clock=h.clock, bars=bars, quotes=quotes, accounts=accounts,
        clock_state=ClockState(ClockCheck(True, D(3), "pool", D(500), "ok"), h.clock.now()),
    )  # fmt: skip
    strategy = Script()
    switchboard = StrategySwitchboard(h.journal)
    runner = StrategyRunner(
        oms=rig.manager, system=h.system, builder=builder, bars=bars, specs=rig.specs,
        bindings=[StrategyBinding(strategy, (KEY,), ADAPTER)], switchboard=switchboard,
    )  # fmt: skip
    rig.manager.exit_gateway, rig.manager.repricer = runner, runner
    await rig.start()
    state = Live(rig, runner, builder, strategy, bars, quotes, accounts, switchboard)
    await state.refresh_account()
    state.quote()
    rig.h.beat(h.clock.now())
    return state
