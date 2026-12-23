"""What the Hamza desk must not forget over a restart: AI costs, the survival budget, its trades.

Everything is kept in the existing journal.  The survival budget is what the desk may lose in
total, trading losses and AI costs together.  When nothing is left the desk is shut down, and it
stays down until a person resets it with a 2FA code.  Winning trades fill the budget back up to
its starting amount and no further; AI costs are never won back.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from typing import Any

from bot.ai.budget import cost_usd
from bot.ai.client import (
    BatchItem,
    BatchOutcome,
    BatchStatus,
    LlmClient,
    LlmError,
    LlmRequest,
    LlmResponse,
)
from bot.ai.config import AiConfig, ModelPrice
from bot.core.clock import Clock
from bot.core.journal import EventType, Journal

__all__ = ["CostedClient", "DeskLedger", "PricedClient", "money_left", "trade_entries"]

_KEY = "hamza_ledger"


class DeskLedger:
    def __init__(self, journal: Callable[[], Journal], clock: Clock) -> None:
        self._journal, self._clock = journal, clock

    def read(self) -> dict[str, Any]:
        found = self._journal().get_state(_KEY)
        if found is not None:
            return found[0]
        return self.reset()

    def reset(self) -> dict[str, Any]:
        """Start a new life: full budget, no AI costs.  Only a person's 2FA code leads here."""
        state: dict[str, Any] = {
            "since": self._clock.now().isoformat(),
            "cost_usd": "0",
            "calls": 0,
            "tokens": 0,
            "by_model": {},
            "day": "",
            "day_cost_usd": "0",
            "dead": None,
        }
        self._journal().put_state(_KEY, state)
        return state

    @property
    def since(self) -> datetime:
        return datetime.fromisoformat(self.read()["since"])

    def add_cost(self, model: str, tokens: int, usd: Decimal) -> None:
        state = self.read()
        today = self._clock.now().date().isoformat()
        if state["day"] != today:
            state["day"], state["day_cost_usd"] = today, "0"
        entry = state["by_model"].setdefault(model, {"calls": 0, "tokens": 0, "cost_usd": "0"})
        for target in (state, entry):
            target["calls"] += 1
            target["tokens"] += tokens
            target["cost_usd"] = str(Decimal(target["cost_usd"]) + usd)
        state["day_cost_usd"] = str(Decimal(state["day_cost_usd"]) + usd)
        self._journal().put_state(_KEY, state)

    def shut_down(self) -> None:
        state = self.read()
        state["dead"] = {"at": self._clock.now().isoformat()}
        self._journal().put_state(_KEY, state)


def money_left(
    budget: Decimal, results: Iterable[Decimal], ai_cost: Decimal, open_loss: Decimal
) -> Decimal:
    """``results`` are closed trades, oldest first, after fees."""
    left = budget
    for result in results:
        left = min(budget, left + result)
    return left - ai_cost + min(Decimal(0), open_loss)


class CostedClient:
    """Counts every answered AI request and what it cost, for the cost meter."""

    def __init__(self, inner: LlmClient, config: AiConfig, ledger: DeskLedger) -> None:
        self.inner, self.config, self.ledger = inner, config, ledger

    async def complete(self, request: LlmRequest, *, timeout: float | None = None) -> LlmResponse:
        try:
            response = await self.inner.complete(request, timeout=timeout)
        except LlmError as exc:
            if exc.billed is not None:
                self._count(request, exc.billed)
            raise
        self._count(request, response)
        return response

    def _count(self, request: LlmRequest, response: LlmResponse) -> None:
        model = response.model or request.model
        charged = response.cost_usd
        if charged is None:
            price = self.config.prices.get(model) or self.config.price_for(request.model)
            charged = cost_usd(price, response.usage)
        self.ledger.add_cost(model, response.usage.total, charged)

    async def submit_batch(self, items: Sequence[BatchItem]) -> str:
        return await self.inner.submit_batch(items)

    async def batch_status(self, batch_id: str) -> BatchStatus:
        return await self.inner.batch_status(batch_id)

    async def batch_results(self, batch_id: str) -> list[BatchOutcome]:
        return await self.inner.batch_results(batch_id)


class PricedClient:
    """Puts the price on each answer, so a model the price list does not know still costs money
    on the daily cap, the cost meter and the survival budget."""

    def __init__(self, inner: LlmClient, price: ModelPrice) -> None:
        self.inner, self.price = inner, price

    def _priced(self, response: LlmResponse) -> LlmResponse:
        if response.cost_usd is not None:
            return response
        return replace(response, cost_usd=cost_usd(self.price, response.usage))

    async def complete(self, request: LlmRequest, *, timeout: float | None = None) -> LlmResponse:
        try:
            response = await self.inner.complete(request, timeout=timeout)
        except LlmError as exc:
            if exc.billed is not None:
                exc.billed = self._priced(exc.billed)
            raise
        return self._priced(response)

    async def submit_batch(self, items: Sequence[BatchItem]) -> str:
        return await self.inner.submit_batch(items)

    async def batch_status(self, batch_id: str) -> BatchStatus:
        return await self.inner.batch_status(batch_id)

    async def batch_results(self, batch_id: str) -> list[BatchOutcome]:
        return await self.inner.batch_results(batch_id)


def trade_entries(journal: Journal, strategy_id: str) -> list[dict[str, Any]]:
    """Every trade the desk sent, oldest first: the AI's reason and model, and how it ended."""
    entries: list[dict[str, Any]] = []
    for event in journal.events(event_type=EventType.SYSTEM, limit=None):
        data = event.payload
        if data.get("control") != "hamza_trade":
            continue
        entries.append(
            {
                "at": event.ts,
                "instrument": data.get("instrument"),
                "side": data.get("side"),
                "entry": data.get("limit_price"),
                "stop": data.get("stop_price"),
                "target": data.get("target_price"),
                "model": data.get("model"),
                "reason": data.get("reason"),
                "closed_at": None,
                "exit_reason": None,
                "result": None,
            }
        )
    for trade in journal.trades(strategy_id=strategy_id):
        open_ones = [
            e
            for e in entries
            if e["instrument"] == trade.instrument_key
            and e["closed_at"] is None
            and e["at"] <= trade.closed_at
        ]
        if open_ones:
            open_ones[-1].update(
                closed_at=trade.closed_at,
                exit_reason=trade.exit_reason,
                result=trade.pnl_base.amount,
            )
    return entries
