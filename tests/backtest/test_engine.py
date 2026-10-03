from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta
from decimal import Decimal as D

from bot.backtest.engine import BacktestConfig, BacktestEngine, BacktestResult
from bot.core.enums import Side, Timeframe
from bot.core.market import Bar
from bot.markets import RulePackRegistry
from bot.strategies.base import (
    ExitSignal,
    ParamDef,
    ParamSpace,
    Requirements,
    Strategy,
    StrategyAction,
    StrategyContext,
)
from tests.backtest.helpers import SmaCross, daily_bars, spy_spec


class BuyOnce(Strategy):
    """Signals a long on the Nth completed bar (and nothing else); optional fixed target."""

    id = "buy_once"

    def __init__(self, at_bar: int, stop_pct: str = "0.04", target_pct: str | None = None) -> None:
        super().__init__()
        self.at_bar, self.stop_pct, self.target_pct = at_bar, D(stop_pct), target_pct

    @classmethod
    def parameters(cls) -> ParamSpace:
        return {"unused": ParamDef(D(1), D(0), D(2), D(1))}

    @classmethod
    def requirements(cls) -> Requirements:
        return Requirements(frozenset(), frozenset({Timeframe.D1}))

    def on_bar(self, ctx: StrategyContext, instrument_key: str) -> Sequence[StrategyAction]:
        bars = ctx.bars(instrument_key)
        if len(bars) != self.at_bar or ctx.position(instrument_key) != 0:
            return ()
        close = bars[-1].close
        target = close * (1 + D(self.target_pct)) if self.target_pct else None
        return [
            self.make_signal(
                ctx,
                instrument_key,
                Side.BUY,
                close * (1 - self.stop_pct),
                target=target,
                reason="t",
            )
        ]


def run(
    registry: RulePackRegistry, bars: list[Bar], strat: Strategy, **cfg: object
) -> BacktestResult:
    spec = spy_spec()
    engine = BacktestEngine.create(
        registry,
        [spec],
        [lambda: strat],
        BacktestConfig(start_equity=D(100_000), **cfg),  # type: ignore[arg-type]
    )
    return engine.run({spec.key: bars})


def test_smoke_run_executes_trades(registry: RulePackRegistry) -> None:
    spec = spy_spec()
    bars = daily_bars(registry, spec)
    engine = BacktestEngine.create(registry, [spec], [SmaCross], BacktestConfig())
    result = engine.run({spec.key: bars})
    assert result.bars_processed == len(bars)
    assert result.fills
    assert result.unprotected_events == 0
    assert result.decisions_approved >= len(result.trades)


def test_signal_fills_at_next_bar_open_never_the_signal_bar(registry: RulePackRegistry) -> None:
    bars = daily_bars(registry, spy_spec())
    result = run(registry, bars, BuyOnce(at_bar=50))
    entry = next(f for f in result.fills if f.kind == "entry")
    signal_bar, next_bar = bars[49], bars[50]
    assert entry.ts == next_bar.exchange_ts == signal_bar.end_ts
    # filled around the next open, not at the signal bar's close
    assert abs(entry.price - next_bar.open) <= next_bar.open * D("0.01")


def test_no_trade_when_signal_is_on_the_last_bar(registry: RulePackRegistry) -> None:
    bars = daily_bars(registry, spy_spec(), n=60)
    result = run(registry, bars, BuyOnce(at_bar=60))
    assert not result.fills  # nothing can execute after the data ends


def test_stop_covers_filled_quantity_and_exits_flat(registry: RulePackRegistry) -> None:
    bars = daily_bars(registry, spy_spec(), n=300)
    result = run(registry, bars, BuyOnce(at_bar=50, stop_pct="0.04"))
    entry = next(f for f in result.fills if f.kind == "entry")
    exits = [f for f in result.fills if f.kind != "entry"]
    assert exits, "a 2 % stop on a volatile series should be hit or the position marked out"
    assert sum(f.quantity for f in exits) == entry.quantity
    assert result.unprotected_events == 0
    assert len(result.trades) == 1


def test_stop_gap_fills_at_open_not_at_trigger(registry: RulePackRegistry) -> None:
    bars = daily_bars(registry, spy_spec(), n=400)
    for at_bar in (50, 80, 110, 140, 170, 200, 230):
        result = run(registry, bars, BuyOnce(at_bar=at_bar, stop_pct="0.04"))
        stops = [f for f in result.fills if f.kind == "stop"]
        if stops:
            break
    else:
        raise AssertionError("no stop was hit in any run; the series should be volatile enough")
    stop = stops[0]
    entry = next(f for f in result.fills if f.kind == "entry")
    bar = next(b for b in bars if b.exchange_ts == stop.ts)
    trigger = entry.price * D("0.96")  # approx: the stop is 4 % under the signal close
    assert stop.price <= bar.open  # a sell stop never fills above the open
    assert stop.price < trigger * D("1.05")
    assert stop.price >= bar.low - D("0.05")  # and never below the bar's low (plus slippage)


def test_fill_prices_are_on_the_tick_grid(registry: RulePackRegistry) -> None:
    bars = daily_bars(registry, spy_spec(), n=300)
    result = run(registry, bars, SmaCross())
    assert result.fills
    for f in result.fills:
        assert f.price % D("0.01") == 0, f


def test_deterministic(registry: RulePackRegistry) -> None:
    bars = daily_bars(registry, spy_spec())
    first = run(registry, bars, SmaCross())
    second = run(registry, bars, SmaCross())
    assert first.equity_curve == second.equity_curve
    assert [f.price for f in first.fills] == [f.price for f in second.fills]


def test_exit_signal_closes_position(registry: RulePackRegistry) -> None:
    class Flip(BuyOnce):
        def on_bar(self, ctx: StrategyContext, instrument_key: str) -> Sequence[StrategyAction]:
            if (
                len(ctx.bars(instrument_key)) == self.at_bar + 10
                and ctx.position(instrument_key) > 0
            ):
                return [ExitSignal(instrument_key, "time", self.id)]
            return super().on_bar(ctx, instrument_key)

    bars = daily_bars(registry, spy_spec(), n=200)
    result = run(registry, bars, Flip(at_bar=50, stop_pct="0.05"))
    assert any(f.kind == "exit" for f in result.fills) or any(
        f.kind == "stop" for f in result.fills
    )
    assert result.trades and result.trades[0].closed_at > result.trades[0].opened_at


def test_risk_engine_rejection_is_counted_not_bypassed(registry: RulePackRegistry) -> None:
    bars = daily_bars(registry, spy_spec())
    result = run(registry, bars, BuyOnce(at_bar=50, stop_pct="0.6"))  # absurdly wide stop
    assert not result.fills
    assert result.rejections
    assert result.decisions_approved == 0


def test_costs_are_charged(registry: RulePackRegistry) -> None:
    bars = daily_bars(registry, spy_spec(), n=300)
    result = run(registry, bars, BuyOnce(at_bar=50))
    assert result.costs.slippage > 0
    assert result.costs.commissions_and_taxes > 0
    assert result.start + timedelta(0) < result.end


class _ExitBefore(BuyOnce):
    """Asks to exit on the bar that precedes a known stop fill."""

    def __init__(self, exit_at: int, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.exit_at = exit_at

    def on_bar(self, ctx: StrategyContext, instrument_key: str) -> Sequence[StrategyAction]:
        if len(ctx.bars(instrument_key)) == self.exit_at and ctx.position(instrument_key) > 0:
            return [ExitSignal(instrument_key, "same-open exit", self.id)]
        return super().on_bar(ctx, instrument_key)


def test_exit_after_a_stop_gap_never_opens_the_opposite_position(
    registry: RulePackRegistry,
) -> None:
    """Regression: a queued exit and a stop firing at the same open must not double-close."""
    bars = daily_bars(registry, spy_spec(), n=400)
    for at_bar in (50, 80, 110, 140, 170, 200, 230):
        stop_run = run(registry, bars, BuyOnce(at_bar=at_bar, stop_pct="0.04"))
        stop = next((f for f in stop_run.fills if f.kind == "stop"), None)
        if stop is None:
            continue
        stop_bar = next(i for i, b in enumerate(bars) if b.exchange_ts == stop.ts)

        result = run(registry, bars, _ExitBefore(stop_bar, at_bar=at_bar, stop_pct="0.04"))
        positions = D(0)
        for f in result.fills:
            positions += f.quantity if f.side is Side.BUY else -f.quantity
            assert positions >= 0, "the book went short: an exit double-closed the position"
        assert positions == 0
        return
    raise AssertionError("no stop fired; cannot construct the scenario")
