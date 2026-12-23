"""The backtest gate: LIVE trading stays shut until the model that would trade has passed one.

The run uses the event-driven backtester, so the same Risk Engine sizes and vetoes every idea.
An AI model may already know prices from before its training data ends, so a run over those dates
proves nothing: only bars after the model's training cutoff are used, and without a cutoff there
is no run.  Passing shows the rules held up on those bars.  It does not predict profit.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from bot.ai.proposer import MAX_BARS, ProposalInput
from bot.ai.schemas import ProposalOutput
from bot.backtest.engine import BacktestConfig, BacktestResult
from bot.backtest.metrics import drawdown_series
from bot.backtest.walkforward import run_backtest
from bot.core.enums import Side, Timeframe
from bot.core.instruments import InstrumentSpec
from bot.core.market import Bar
from bot.markets import RulePackRegistry
from bot.strategies.base import (
    Requirements,
    Strategy,
    StrategyAction,
    StrategyContext,
)

__all__ = ["MAX_DRAWDOWN_PCT", "MIN_TRADES", "VALID_FOR", "GateStore", "run_gate"]

MIN_TRADES = 20
MAX_DRAWDOWN_PCT = Decimal(10)
MAX_ERROR_SHARE = Decimal("0.05")
VALID_FOR = timedelta(days=30)
_WARMUP = 20  # bars of history before the first question

Ask = Callable[[ProposalInput], Awaitable[ProposalOutput]]


class GateStore:
    """The last result for each model, in a file, so paper and live both see it."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def all(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def save(self, result: Mapping[str, Any]) -> None:
        data = self.all()
        data[result["model"]] = dict(result)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
        temporary.replace(self.path)

    def problem(self, model: str, instruments: Sequence[str], now: datetime) -> str | None:
        """Why ``model`` may not trade real money yet; ``None`` when its run still counts."""
        result = self.all().get(model)
        if not isinstance(result, dict):
            return f"{model} has no backtest yet. Run `bot desk-backtest` first"
        try:
            if result["passed"] is not True:
                return f"the last backtest of {model} did not pass"
            if not set(instruments) <= set(result["instruments"]):
                return f"the backtest of {model} did not cover every instrument on this desk"
            if now - datetime.fromisoformat(result["at"]) > VALID_FOR:
                return f"the backtest of {model} is more than {VALID_FOR.days} days old"
        except (KeyError, TypeError, ValueError):
            return f"the backtest record of {model} cannot be read"
        return None


class _AiStrategy(Strategy):
    id = "ai_hamza"

    def __init__(
        self,
        ask: Callable[[ProposalInput], ProposalOutput | None],
        every: int,
        limit: int,
        timeframe: Timeframe,
    ) -> None:
        super().__init__()
        self._ask, self._every, self._limit, self._timeframe = ask, every, limit, timeframe
        self._seen: dict[str, int] = {}
        self.decisions = self.errors = 0

    @classmethod
    def parameters(cls) -> dict[str, Any]:
        return {}

    @classmethod
    def requirements(cls) -> Requirements:
        return Requirements(exchanges=frozenset(), timeframes=frozenset(Timeframe))

    def on_bar(self, ctx: StrategyContext, instrument_key: str) -> Sequence[StrategyAction]:
        seen = self._seen.get(instrument_key, 0)
        self._seen[instrument_key] = seen + 1
        if seen < _WARMUP or seen % self._every or ctx.position(instrument_key) != 0:
            return ()
        if self.decisions >= self._limit:
            return ()
        bars = ctx.bars(instrument_key, MAX_BARS)
        close = bars[-1].close
        self.decisions += 1
        out = self._ask(ProposalInput(instrument_key, close, close, close, bars))
        if out is None:
            self.errors += 1
            return ()
        if out.action != "propose" or out.stop is None or out.entry is None:
            return ()
        return (
            self.make_signal(
                ctx,
                instrument_key,
                Side.BUY if out.side == "buy" else Side.SELL,
                out.stop,
                target=out.target,
                entry=out.entry,
                reason=out.reason,
            ),
        )


async def run_gate(
    *,
    ask: Ask,
    model: str,
    registry: RulePackRegistry,
    specs: Sequence[InstrumentSpec],
    bars: Mapping[str, Sequence[Bar]],
    cutoff: date,
    timeframe: Timeframe,
    config: BacktestConfig,
    now: datetime,
    every: int = 4,
    max_decisions: int = 200,
    pause: float = 0.0,
) -> dict[str, Any]:
    """Replay the bars after ``cutoff`` through the model and judge the outcome."""
    start = datetime.combine(cutoff + timedelta(days=1), datetime.min.time(), UTC)
    fresh = {k: [b for b in v if b.exchange_ts >= start] for k, v in bars.items()}
    fresh = {k: v for k, v in fresh.items() if len(v) > _WARMUP}
    if not fresh:
        raise ValueError(f"there are not enough bars after {cutoff} to test {model}")
    loop = asyncio.get_running_loop()

    async def one(inp: ProposalInput) -> ProposalOutput:
        if pause:
            await asyncio.sleep(pause)  # the free tier also limits requests per minute
        return await ask(inp)

    def from_engine_thread(inp: ProposalInput) -> ProposalOutput | None:
        try:
            return asyncio.run_coroutine_threadsafe(one(inp), loop).result()
        except Exception:  # no answer, a bad answer, no quota: counted, never guessed
            return None

    strategy = _AiStrategy(from_engine_thread, every, max_decisions, timeframe)
    used = [s for s in specs if s.key in fresh]
    result = await asyncio.to_thread(
        run_backtest, registry, used, lambda: strategy, fresh, replace(config)
    )
    return _judge(result, model, sorted(fresh), strategy, now)


def _judge(
    result: BacktestResult,
    model: str,
    instruments: list[str],
    strategy: _AiStrategy,
    now: datetime,
) -> dict[str, Any]:
    net = result.end_equity - result.start_equity
    drawdown = max(drawdown_series(result.equity_curve), default=Decimal(0)) * 100
    reasons = []
    if len(result.trades) < MIN_TRADES:
        reasons.append(f"only {len(result.trades)} trades, {MIN_TRADES} are needed")
    if net <= 0:
        reasons.append("it did not make money after fees")
    if drawdown > MAX_DRAWDOWN_PCT:
        reasons.append(f"it fell {drawdown:.1f}% from its peak, {MAX_DRAWDOWN_PCT}% is the most")
    if strategy.decisions and strategy.errors > strategy.decisions * MAX_ERROR_SHARE:
        reasons.append(f"the AI failed to answer {strategy.errors} of {strategy.decisions} times")
    return {
        "model": model,
        "at": now.isoformat(),
        "instruments": instruments,
        "start": result.start.isoformat(),
        "end": result.end.isoformat(),
        "decisions": strategy.decisions,
        "errors": strategy.errors,
        "trades": len(result.trades),
        "net": f"{net:.2f}",
        "currency": result.base_currency,
        "max_drawdown_pct": f"{drawdown:.2f}",
        "passed": not reasons,
        "reasons": reasons,
    }
