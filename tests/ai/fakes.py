"""A scripted LLM client and builders for the AI tests."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any

from bot.ai.budget import MemoryUsageStore, TokenBudget
from bot.ai.client import (
    BatchItem,
    BatchOutcome,
    BatchStatus,
    LlmError,
    LlmRequest,
    LlmResponse,
    Usage,
)
from bot.ai.commands import (
    Command,
    NaturalLanguageControl,
    Universe,
)
from bot.ai.config import AiConfig
from bot.ai.gateway import AiGateway
from bot.ai.lessons import LessonStore
from bot.ai.reviewer import ReviewInput, TradeReviewer
from bot.ai.safety import Scrubber
from bot.core.clock import FixedClock
from bot.core.enums import Side
from bot.core.journal.records import TradeRecord
from bot.core.money import Money

NOW = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)

Script = str | Exception | Callable[[LlmRequest], str]


class FakeLlm:
    """Replies from a script; records every request so tests can inspect what would be sent."""

    def __init__(self, *script: Script, usage: Usage | None = None) -> None:
        self.script = list(script)
        self.requests: list[LlmRequest] = []
        self.usage = usage or Usage(input_tokens=1500, output_tokens=80)
        self.delay = 0.0
        self.batches: dict[str, list[BatchItem]] = {}
        self.batch_replies: dict[str, str] = {}

    async def complete(self, request: LlmRequest, *, timeout: float | None = None) -> LlmResponse:
        self.requests.append(request)
        if self.delay:
            await asyncio.sleep(self.delay)
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, Exception):
            raise item
        text = item(request) if callable(item) else item
        return LlmResponse(text, request.model, self.usage)

    async def submit_batch(self, items: Sequence[BatchItem]) -> str:
        bid = f"batch-{len(self.batches) + 1}"
        self.batches[bid] = list(items)
        return bid

    async def batch_status(self, batch_id: str) -> BatchStatus:
        return BatchStatus(batch_id, ended=True, succeeded=len(self.batches[batch_id]))

    async def batch_results(self, batch_id: str) -> list[BatchOutcome]:
        reply = self.batch_replies.get(batch_id, "{}")
        return [
            BatchOutcome(i.custom_id, LlmResponse(reply, i.request.model, self.usage))
            for i in self.batches[batch_id]
        ]


def review_json(decision: str = "approve", confidence: str = "0.8", **extra: Any) -> str:
    body: dict[str, Any] = {"decision": decision, "confidence": confidence,
                            "thesis": "Setup matches the regime and the stop is at the invalidation.",
                            "invalidation": "A close back below the breakout level."}  # fmt: skip
    body.update(extra)
    return json.dumps(body)


class Executor:
    def __init__(self) -> None:
        self.executed: list[tuple[Command, str]] = []

    async def execute(self, command: Command, user_id: str) -> str:
        self.executed.append((command, user_id))
        return f"done: {type(command).__name__}"


def make_gateway(
    llm: FakeLlm, *, clock: FixedClock | None = None, **cfg: Any
) -> tuple[AiGateway, AiConfig, MemoryUsageStore]:
    base: dict[str, Any] = {"enabled": True, "review_strategies": frozenset({"orb", "trend"})}
    base.update(cfg)
    config = AiConfig(**base)
    store = MemoryUsageStore()
    gateway = AiGateway(
        llm, config, TokenBudget(config, store), Scrubber(), clock or FixedClock(NOW)
    )
    return gateway, config, store


def make_reviewer(llm: FakeLlm, **cfg: Any) -> tuple[TradeReviewer, LessonStore, AiGateway]:
    gateway, _, _ = make_gateway(llm, **cfg)
    lessons = LessonStore()
    return TradeReviewer(gateway, lessons), lessons, gateway


def make_control(
    llm: FakeLlm, clock: FixedClock | None = None
) -> tuple[NaturalLanguageControl, Executor, FixedClock]:
    clock = clock or FixedClock(NOW)
    gateway, _, _ = make_gateway(llm, clock=clock)
    ex = Executor()
    return (
        NaturalLanguageControl(gateway, ex, new_token=iter(f"tok{i}" for i in range(100)).__next__),
        ex,
        clock,
    )


WORLD = Universe(
    strategies=frozenset({"trend", "orb"}),
    held_instruments=frozenset({"XNAS:AAPL"}),
    instruments=frozenset({"XNAS:AAPL", "XNAS:MSFT"}),
)


def review_input(**over: Any) -> ReviewInput:
    base: dict[str, Any] = {
        "strategy_id": "orb", "strategy_version": "1.0", "instrument_key": "XNAS:AAPL", "market": "XNAS",
        "regime": "trend_low_vol", "side": "BUY", "entry_type": "MARKET", "stop_distance_pct": D("3.8"),
        "reward_risk": D("2.1"), "features": {"adx": "28", "atr_pct": "1.4"},
        "exposure": {"gross_x": "0.4", "instrument_pct": "0"},
    }  # fmt: skip
    base.update(over)
    return ReviewInput(**base)


def trade_record(**over: Any) -> TradeRecord:
    t0 = NOW - timedelta(hours=3)
    base: dict[str, Any] = {
        "strategy_id": "orb", "strategy_version": "1.0", "instrument_key": "XNAS:AAPL", "market": "XNAS",
        "regime_label": "trend_low_vol", "side": Side.BUY, "quantity": D(10), "signal_ts": t0,
        "order_ts": t0 + timedelta(seconds=1), "entry_fill_ts": t0 + timedelta(seconds=2),
        "closed_at": t0 + timedelta(hours=1), "actual_entry_price": D("100.05"), "exit_price": D("97.5"),
        "costs": Money.of("1.2", "USD"), "holding_seconds": 3600, "exit_reason": "stop",
        "pnl_instrument": Money.of("-26.7", "USD"), "pnl_base": Money.of("-26.7", "USD"),
    }  # fmt: skip
    base.update(over)
    return TradeRecord(**base)


def raise_llm(msg: str = "boom") -> LlmError:
    return LlmError(msg)
