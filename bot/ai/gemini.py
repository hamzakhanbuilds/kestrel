"""Google's Gemini as an :class:`~bot.ai.client.LlmClient`, for the Hamza desk's brain.

Docs read 2026-12-22 (ai.google.dev): ``POST v1beta/models/{model}:generateContent`` with the key in
the ``x-goog-api-key`` header; ``generationConfig.thinkingConfig.thinkingLevel`` on Gemini 3 models;
``maxOutputTokens`` includes thinking.  On the free tier Google may use prompts and answers to
improve its products, so only market data is ever sent.

No retries here: a failed or refused call means no trade.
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

__all__ = ["GeminiClient", "LlmQuota"]

_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


class GeminiClient:
    def __init__(
        self, api_key: Callable[[], str], *, http: httpx.AsyncClient | None = None
    ) -> None:
        self._api_key = api_key
        self._http = http

    async def complete(self, request: LlmRequest, *, timeout: float | None = None) -> LlmResponse:
        config: dict[str, Any] = {
            "maxOutputTokens": request.max_tokens,
            "responseMimeType": "application/json",
        }
        if request.effort and request.model.startswith("gemini-3"):
            config["thinkingConfig"] = {"thinkingLevel": request.effort}
        body = {
            "systemInstruction": {"parts": [{"text": request.system}]},
            "contents": [{"role": "user", "parts": [{"text": request.user}]}],
            "generationConfig": config,
        }
        if self._http is None:
            self._http = httpx.AsyncClient()
        try:
            res = await self._http.post(
                _URL.format(model=request.model),
                json=body,
                headers={"x-goog-api-key": self._api_key()},
                timeout=timeout,
            )
        except httpx.TimeoutException as exc:
            raise LlmTimeout("Gemini did not answer in time", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise LlmError(f"Gemini: {type(exc).__name__}", retryable=True, kind="offline") from exc
        if res.status_code == 429:
            # Google names the limit that was hit; a per-day one lasts until midnight Pacific
            raise LlmQuota(
                "Gemini quota used up", retryable=True, daily="PerDay" in res.text, kind="limit"
            )
        if res.status_code != 200:
            kind = {401: "key", 403: "key", 404: "model"}.get(res.status_code, "")
            if res.status_code == 400 and "API_KEY_INVALID" in res.text:
                kind = "key"
            raise LlmError(f"Gemini answered HTTP {res.status_code}", kind=kind)
        try:
            data = res.json()
            candidate = data["candidates"][0]
            finish = candidate.get("finishReason")
            text = "".join(
                p.get("text", "") for p in candidate["content"]["parts"] if not p.get("thought")
            )
            used = data.get("usageMetadata", {})
            usage = Usage(
                input_tokens=int(used.get("promptTokenCount", 0)),
                output_tokens=int(used.get("candidatesTokenCount", 0))
                + int(used.get("thoughtsTokenCount", 0)),
            )
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise LlmError("Gemini sent an answer that could not be read") from exc
        if finish != "STOP":
            raise LlmError(f"Gemini did not finish its answer ({finish})")
        return LlmResponse(text, str(data.get("modelVersion") or request.model), usage, finish)

    async def submit_batch(self, items: Sequence[BatchItem]) -> str:
        raise LlmError("batches are not used with Gemini")

    async def batch_status(self, batch_id: str) -> BatchStatus:
        raise LlmError("batches are not used with Gemini")

    async def batch_results(self, batch_id: str) -> list[BatchOutcome]:
        raise LlmError("batches are not used with Gemini")
