"""Any OpenAI-style ``chat/completions`` service as an :class:`~bot.ai.client.LlmClient`.

For a person who brings their own key: OpenAI itself, or another service or local server that
speaks the same request shape.  One request and no retries: a failed or refused call means no
trade.  The cost of each answer is worked out from the price the person gave at set-up, because
these services do not say what they charged.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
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

__all__ = ["OPENAI_URL", "CompatibleClient"]

OPENAI_URL = "https://api.openai.com/v1"


class CompatibleClient:
    def __init__(
        self,
        api_key: Callable[[], str] | None,
        *,
        base_url: str = OPENAI_URL,
        label: str = "The AI service",
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key, self.label, self._http = api_key, label, http
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._openai = base_url.rstrip("/") == OPENAI_URL

    async def complete(self, request: LlmRequest, *, timeout: float | None = None) -> LlmResponse:
        body: dict[str, Any] = {
            "model": request.model,
            "messages": [
                {"role": "system", "content": request.system},
                {"role": "user", "content": request.user},
            ],
            # OpenAI's own name for the limit; other services still use the older one
            "max_completion_tokens" if self._openai else "max_tokens": request.max_tokens,
        }
        headers = {"Authorization": f"Bearer {self._api_key()}"} if self._api_key else {}
        if self._http is None:
            self._http = httpx.AsyncClient()
        try:
            res = await self._http.post(self._url, json=body, headers=headers, timeout=timeout)
        except httpx.TimeoutException as exc:
            raise LlmTimeout(f"{self.label} did not answer in time", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise LlmError(
                f"{self.label}: {type(exc).__name__}", retryable=True, kind="offline"
            ) from exc
        # the body of an error is only looked at, never repeated: some services echo the key in it
        said = res.text.lower() if res.status_code != 200 else ""
        no_credit = res.status_code == 402 or "insufficient_quota" in said or "credit" in said
        if no_credit:
            raise LlmQuota(f"{self.label}: there is no credit left", retryable=True, kind="billing")
        if res.status_code == 429:
            wait = res.headers.get("Retry-After", "")
            raise LlmQuota(
                f"{self.label}: the request or credit limit is used up",
                retryable=True,
                retry_after=float(wait) if wait.isdigit() else None,
                kind="limit",
            )
        if res.status_code != 200:
            kind = {401: "key", 403: "key", 404: "model"}.get(res.status_code, "")
            raise LlmError(f"{self.label} answered HTTP {res.status_code}", kind=kind)
        try:
            data = res.json()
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
            raise LlmError(f"{self.label} sent an answer that could not be read") from exc
        if finish not in (None, "stop"):
            failed = LlmError(f"{self.label} did not finish its answer ({finish})")
            failed.billed = answered  # the tokens were used, so the cost meter counts them
            raise failed
        return answered

    async def submit_batch(self, items: Sequence[BatchItem]) -> str:
        raise LlmError("batches are not used with this service")

    async def batch_status(self, batch_id: str) -> BatchStatus:
        raise LlmError("batches are not used with this service")

    async def batch_results(self, batch_id: str) -> list[BatchOutcome]:
        raise LlmError("batches are not used with this service")
