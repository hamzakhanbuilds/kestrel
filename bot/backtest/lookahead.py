"""Look-ahead detection by truncation invariance (bug class #3).

A strategy that only uses the past must make the same decision at time *t* whether or not data after
*t* exists.  We run the strategy on the full history and again on histories cut at several points,
record every action emitted by ``on_bar``, and require that everything emitted up to each cut is
identical.  Any difference means a decision depended on data that was not yet available — a
look-ahead bug — and the strategy must not be promoted.

This catches any decision that depends on data supplied to the run beyond the current time: a
strategy that pre-loads its dataset and reads ahead, a full-sample normalisation, or an engine bug
that exposes a bar before it completes.  It cannot catch a strategy that reads data from outside the
run (a global, a file, the wall clock) that is the same in every run; strategies must not do that,
and the strategy review checklist (docs/strategies/README.md) says so.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime

from bot.backtest.engine import BacktestConfig, BacktestEngine
from bot.core.instruments import InstrumentSpec
from bot.core.market import Bar
from bot.core.orders import Signal
from bot.markets import RulePackRegistry
from bot.strategies.base import Strategy, StrategyAction, StrategyContext

__all__ = ["LookaheadMismatch", "LookaheadReport", "check_no_lookahead"]

Record = tuple[datetime, str, tuple[str, ...]]


@dataclass(frozen=True)
class LookaheadMismatch:
    cut: datetime
    when: datetime
    instrument_key: str
    full_run: tuple[str, ...]
    truncated_run: tuple[str, ...]


@dataclass(frozen=True)
class LookaheadReport:
    cuts_checked: int
    decisions_compared: int
    mismatches: list[LookaheadMismatch]

    @property
    def passed(self) -> bool:
        return not self.mismatches and self.decisions_compared > 0

    def summary(self) -> str:
        if self.passed:
            return (
                f"PASS: {self.decisions_compared} decisions identical across "
                f"{self.cuts_checked} truncations"
            )
        if not self.decisions_compared:
            return "FAIL: no decisions were compared (the strategy never ran)"
        first = self.mismatches[0]
        return (
            f"FAIL: {len(self.mismatches)} decision(s) changed when later data was removed; first "
            f"at {first.when:%Y-%m-%d %H:%M} for {first.instrument_key}"
        )


def _canon(action: StrategyAction) -> str:
    if isinstance(action, Signal):
        return action.model_dump_json(exclude={"signal_id"})  # ids are random by design
    if is_dataclass(action):
        return repr(sorted(asdict(action).items()))
    return repr(action)


def _recording(factory: Callable[[], Strategy], log: list[Record]) -> Callable[[], Strategy]:
    def make() -> Strategy:
        strategy = factory()
        original = strategy.on_bar

        def on_bar(ctx: StrategyContext, instrument_key: str) -> Sequence[StrategyAction]:
            out = list(original(ctx, instrument_key))
            log.append((ctx.now, instrument_key, tuple(_canon(a) for a in out)))
            return out

        strategy.on_bar = on_bar  # type: ignore[method-assign]
        return strategy

    return make


def _run(
    registry: RulePackRegistry,
    specs: Sequence[InstrumentSpec],
    factories: Sequence[Callable[[], Strategy]],
    config: BacktestConfig,
    bars: Mapping[str, Sequence[Bar]],
) -> list[Record]:
    log: list[Record] = []
    engine = BacktestEngine.create(registry, specs, [_recording(f, log) for f in factories], config)
    engine.run(bars)
    return log


def check_no_lookahead(
    registry: RulePackRegistry,
    specs: Sequence[InstrumentSpec],
    factories: Sequence[Callable[[], Strategy]],
    bars: Mapping[str, Sequence[Bar]],
    *,
    config: BacktestConfig | None = None,
    cut_fractions: Sequence[float] = (0.4, 0.6, 0.8),
) -> LookaheadReport:
    """Compare the strategies' decisions on full data against decisions on truncated data."""
    cfg = config or BacktestConfig()
    full = _run(registry, specs, factories, cfg, bars)
    full_by_key: dict[tuple[datetime, str], tuple[str, ...]] = {(t, k): a for t, k, a in full}
    timeline = sorted({b.end_ts for series in bars.values() for b in series})
    mismatches: list[LookaheadMismatch] = []
    compared = 0
    for fraction in cut_fractions:
        cut = timeline[max(0, min(len(timeline) - 1, int(len(timeline) * fraction)))]
        truncated = {key: [b for b in series if b.end_ts <= cut] for key, series in bars.items()}
        short = _run(registry, specs, factories, cfg, truncated)
        for when, key, actions in short:
            compared += 1
            reference = full_by_key.get((when, key))
            if reference != actions:
                mismatches.append(LookaheadMismatch(cut, when, key, reference or (), actions))
    return LookaheadReport(len(cut_fractions), compared, mismatches)
