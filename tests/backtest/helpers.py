"""Shared builders for backtest tests."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal as D

from bot.backtest.synthetic import SyntheticConfig, bar_starts, generate_series
from bot.core.decimals import RoundDirection
from bot.core.enums import AssetClass, Side, Timeframe
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.market import Bar
from bot.core.orders import Signal
from bot.markets import RulePackRegistry
from bot.markets.pack import DataDrivenRulePack
from bot.strategies.base import (
    ParamDef,
    ParamSpace,
    Requirements,
    Strategy,
    StrategyAction,
    StrategyContext,
)
from bot.strategies.indicators import sma

START = datetime(2024, 1, 2, tzinfo=UTC)


def spy_spec() -> InstrumentSpec:
    return InstrumentSpec(
        instrument=Instrument(
            symbol="SPY", exchange="XNAS", asset_class=AssetClass.EQUITY, currency="USD"
        ),
        lot_size=D(1),
        allows_short=True,
    )


def daily_bars(
    registry: RulePackRegistry, spec: InstrumentSpec, n: int = 400, seed: int = 7
) -> list[Bar]:
    pack = registry.pack_for_exchange(spec.instrument.exchange)
    assert isinstance(pack, DataDrivenRulePack)
    starts = bar_starts(
        pack, spec.instrument.exchange, spec.instrument.asset_class, Timeframe.D1, START, count=n
    )
    return generate_series(spec.key, starts, Timeframe.D1, SyntheticConfig(seed=seed)).bars


class SmaCross(Strategy):
    """Long when the fast SMA is above the slow one; exit when it falls below.  Test fixture."""

    id = "test_sma_cross"

    @classmethod
    def parameters(cls) -> ParamSpace:
        return {
            "fast": ParamDef(D(10), D(3), D(30), D(1)),
            "slow": ParamDef(D(40), D(20), D(120), D(5)),
            "stop_pct": ParamDef(D("0.05"), D("0.01"), D("0.2"), D("0.01")),
        }

    @classmethod
    def requirements(cls) -> Requirements:
        return Requirements(frozenset(), frozenset({Timeframe.D1}), min_history_bars=120)

    def on_bar(self, ctx: StrategyContext, instrument_key: str) -> Sequence[StrategyAction]:
        bars = ctx.bars(instrument_key, self.pi("slow") + 2)
        if len(bars) < self.pi("slow") + 1:
            return ()
        closes = [b.close for b in bars]
        fast, slow = sma(closes, self.pi("fast")), sma(closes, self.pi("slow"))
        if fast is None or slow is None:
            return ()
        held = ctx.position(instrument_key)
        if held == 0 and fast > slow:
            stop = closes[-1] * (1 - self.p("stop_pct"))
            return [self.make_signal(ctx, instrument_key, Side.BUY, stop, reason="fast>slow")]
        if held > 0 and fast < slow:
            from bot.strategies.base import ExitSignal

            return [ExitSignal(instrument_key, "fast<slow", self.id)]
        return ()


__all__ = ["RoundDirection", "Signal", "SmaCross", "daily_bars", "spy_spec"]
