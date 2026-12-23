"""The one door to the LLM: routing, budget, secret check, timeout, usage accounting.

Every AI feature calls :meth:`AiGateway.call`.  It raises typed errors so a feature can degrade:
``AiDisabled`` / ``BudgetExhausted`` (carry on without AI), ``SecretLeakError`` (a bug: nothing was
sent), ``LlmTimeout`` / ``LlmError`` (the call failed).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from decimal import Decimal

from bot.ai.budget import TokenBudget
from bot.ai.client import LlmClient, LlmError, LlmRequest, LlmResponse, LlmTimeout
from bot.ai.config import AiConfig, Role
from bot.ai.safety import Scrubber
from bot.core.clock import Clock

__all__ = ["AiDisabled", "AiGateway", "GatewayResult"]


class AiDisabled(RuntimeError):
    pass


@dataclass(frozen=True)
class GatewayResult:
    text: str
    model: str
    cost_usd: Decimal
    tokens: int


class AiGateway:
    def __init__(
        self,
        client: LlmClient,
        config: AiConfig,
        budget: TokenBudget,
        scrubber: Scrubber,
        clock: Clock,
    ) -> None:
        self.client, self.config, self.budget, self.scrubber, self.clock = (
            client,
            config,
            budget,
            scrubber,
            clock,
        )

    async def call(
        self,
        role: Role,
        system: str,
        user: str,
        *,
        max_tokens: int = 600,
        timeout: float | None = None,
    ) -> GatewayResult:
        if not self.config.enabled:
            raise AiDisabled("the AI layer is switched off")
        day = self.clock.now().date()
        self.budget.check(role, day)
        self.scrubber.check(system, user)  # never send a prompt that contains a secret
        model = self.config.model_for(role)
        request = LlmRequest(model, system, user, max_tokens, effort=self.config.effort.get(role))
        try:
            response: LlmResponse = await asyncio.wait_for(
                self.client.complete(request, timeout=timeout), timeout=timeout
            )
        except TimeoutError as exc:
            raise LlmTimeout(f"no answer within {timeout}s") from exc
        except LlmError:
            raise
        cost = self.budget.record(
            role, response.model or model, response.usage, day, charged=response.cost_usd
        )
        return GatewayResult(response.text, response.model, cost, response.usage.total)
