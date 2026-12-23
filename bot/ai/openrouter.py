"""OpenRouter as an :class:`~bot.ai.client.LlmClient`: the Hamza desk's stand-in brain.

Docs read 2026-12-22 (openrouter.ai/docs): ``POST /api/v1/chat/completions`` with a bearer key;
the response's ``model`` is the model that really answered, which for the ``openrouter/free``
router is a free model picked at random; ``usage.cost`` is what was charged, in US dollars of
credit; 429 is a rate limit (``Retry-After`` in seconds) and 402 is no credit.  Free models may be
run by providers that keep and train on prompts.

One request and no retries: a failed or refused call means no trade.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from bot.ai.client import (
    BatchItem,
    BatchOutcome,
    BatchStatus,
    LlmError,
    LlmQuota,
    LlmRequest,
    LlmResponse,
    LlmTimeout,
    Usage,
)

__all__ = ["FREE_ROUTER", "OpenRouterClient", "is_free"]

_URL = "https://openrouter.ai/api/v1/chat/completions"
FREE_ROUTER = "openrouter/free"
# US dollars per million tokens, used only if a paid answer does not say what it cost.
_GUESS_INPUT, _GUESS_OUTPUT = Decimal(5), Decimal(25)


def is_free(model: str) -> bool:
    return model == FREE_ROUTER or model.endswith(":free")


class OpenRouterClient:
    def __init__(
        self, api_key: Callable[[], str], *, http: httpx.AsyncClient | None = None
    ) -> None:
        self._api_key = api_key
        self._http = http

    async def complete(self, request: LlmRequest, *, timeout: float | None = None) -> LlmResponse:
        free = is_free(request.model)
        body: dict[str, Any] = {
            "model": request.model,
            "messages": [
                {"role": "system", "content": request.system},
                {"role": "user", "content": request.user},
            ],
            "max_tokens": request.max_tokens,
            "response_format": {"type": "json_object"},
        }
        if free:  # a free model may never turn into a charge
            body["provider"] = {"max_price": {"prompt": 0, "completion": 0}}
        if self._http is None:
            self._http = httpx.AsyncClient()
        try:
            res = await self._http.post(
                _URL,
                json=body,
                headers={"Authorization": f"Bearer {self._api_key()}"},
                timeout=timeout,
            )
        except httpx.TimeoutException as exc:
            raise LlmTimeout("OpenRouter did not answer in time", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise LlmError(
                f"OpenRouter: {type(exc).__name__}", retryable=True, kind="offline"
            ) from exc
        try:
            data = res.json()
            error = data.get("error")
        except (ValueError, AttributeError) as exc:
            data, error = {}, None
            if res.status_code == 200:
                raise LlmError("OpenRouter sent an answer that could not be read") from exc
        # some provider errors arrive inside an HTTP 200
        code = (error or {}).get("code") if res.status_code == 200 else res.status_code
        if code == 429:
            wait = res.headers.get("Retry-After", "")
            raise LlmQuota(
                "OpenRouter's request limit is used up",
                retryable=True,
                retry_after=float(wait) if wait.isdigit() else None,
                kind="limit",
            )
        if code == 402:
            raise LlmQuota("OpenRouter has no credit left", retryable=True, kind="billing")
        if res.status_code != 200 or error:
            kind = {401: "key", 403: "key", 404: "model"}.get(int(code or 0), "")
            raise LlmError(f"OpenRouter answered with error {code}", kind=kind)
        try:
            choice = data["choices"][0]
            finish = choice.get("finish_reason")
            text = str(choice["message"]["content"] or "")
            used = data.get("usage") or {}
            usage = Usage(
                input_tokens=int(used.get("prompt_tokens", 0)),
                output_tokens=int(used.get("completion_tokens", 0)),
            )
            answered = LlmResponse(text, str(data.get("model") or request.model), usage, finish)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise LlmError("OpenRouter sent an answer that could not be read") from exc
        answered = replace(answered, cost_usd=_cost(used, usage, free))
        if finish != "stop":
            failed = LlmError(f"OpenRouter did not finish its answer ({finish})")
            failed.billed = answered  # the tokens were used, so the cost meter counts them
            raise failed
        return answered

    async def submit_batch(self, items: Sequence[BatchItem]) -> str:
        raise LlmError("batches are not used with OpenRouter")

    async def batch_status(self, batch_id: str) -> BatchStatus:
        raise LlmError("batches are not used with OpenRouter")

    async def batch_results(self, batch_id: str) -> list[BatchOutcome]:
        raise LlmError("batches are not used with OpenRouter")


def _cost(used: Any, usage: Usage, free: bool) -> Decimal:
    try:
        cost = Decimal(str(used["cost"]))
        if cost.is_finite() and cost >= 0:
            return cost
    except (KeyError, TypeError, InvalidOperation):
        pass
    if free:
        return Decimal(0)
    return (usage.input_tokens * _GUESS_INPUT + usage.output_tokens * _GUESS_OUTPUT) / Decimal(
        1_000_000
    )
