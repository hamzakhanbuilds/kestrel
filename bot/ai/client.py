"""The thin LLM client interface and its Anthropic implementation.

Docs read 2026-10-02 (platform.claude.com): model ids (``claude-haiku-4-5-20251001``,
``claude-sonnet-5-5``, ``claude-opus-5-5``), prompt caching (``cache_control`` on the static system
block; minimum cacheable prompt 512 tokens on Sonnet 5.5/Opus 5.5 and 4,096 on Haiku 4.5), the
effort parameter (``output_config.effort``), and the Message Batches API (50 % discount, custom ids,
``processing_status`` ``ended``, per-request results ``succeeded|errored|canceled|expired``).

Nothing here knows about trading.  Failures are normalised to :class:`LlmError` /
:class:`LlmTimeout` so callers can degrade instead of crashing.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

from bot.core.extras import missing_extra

__all__ = [
    "AnthropicClient",
    "BatchItem",
    "BatchOutcome",
    "BatchStatus",
    "LlmClient",
    "LlmError",
    "LlmQuota",
    "LlmRequest",
    "LlmResponse",
    "LlmTimeout",
    "Usage",
]


class LlmError(RuntimeError):
    """The call failed (network, auth, overload, refusal)."""

    def __init__(self, message: str, *, retryable: bool = False, kind: str = "") -> None:
        """``kind`` says what the owner has to do, where the answer shows it: ``billing`` (no
        credit), ``key``, ``model``, ``limit`` or ``offline``.  Empty when it does not."""
        super().__init__(message)
        self.retryable, self.kind = retryable, kind
        self.billed: LlmResponse | None = None  # tokens used by an answer that then failed


class LlmTimeout(LlmError):
    pass


class LlmQuota(LlmError):
    """The provider's request limit or credit is used up."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        retry_after: float | None = None,
        daily: bool = False,
        kind: str = "",
    ) -> None:
        super().__init__(message, retryable=retryable, kind=kind)
        self.retry_after, self.daily = retry_after, daily


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @property
    def total(self) -> int:
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
        )


@dataclass(frozen=True)
class LlmRequest:
    model: str
    system: str  # static: cached
    user: str  # varies per call
    max_tokens: int
    effort: str | None = None
    cache_system: bool = True


@dataclass(frozen=True)
class LlmResponse:
    text: str
    model: str
    usage: Usage
    stop_reason: str | None = None
    cost_usd: Decimal | None = None  # what the provider says it charged; else priced by model


@dataclass(frozen=True)
class BatchItem:
    custom_id: str
    request: LlmRequest


@dataclass(frozen=True)
class BatchStatus:
    batch_id: str
    ended: bool
    succeeded: int = 0
    failed: int = 0


@dataclass(frozen=True)
class BatchOutcome:
    custom_id: str
    response: LlmResponse | None  # ``None`` for errored/expired/canceled
    error: str | None = None


class LlmClient(Protocol):
    async def complete(
        self, request: LlmRequest, *, timeout: float | None = None
    ) -> LlmResponse: ...

    async def submit_batch(self, items: Sequence[BatchItem]) -> str: ...

    async def batch_status(self, batch_id: str) -> BatchStatus: ...

    async def batch_results(self, batch_id: str) -> list[BatchOutcome]: ...


def _params(request: LlmRequest) -> dict[str, Any]:
    block: dict[str, Any] = {"type": "text", "text": request.system}
    if request.cache_system:
        block["cache_control"] = {"type": "ephemeral"}
    params: dict[str, Any] = {
        "model": request.model,
        "max_tokens": request.max_tokens,
        "system": [block],
        "messages": [{"role": "user", "content": request.user}],
    }
    if request.effort is not None:
        params["output_config"] = {"effort": request.effort}
    return params


def _usage(raw: Any) -> Usage:
    return Usage(
        input_tokens=int(getattr(raw, "input_tokens", 0) or 0),
        output_tokens=int(getattr(raw, "output_tokens", 0) or 0),
        cache_read_tokens=int(getattr(raw, "cache_read_input_tokens", 0) or 0),
        cache_write_tokens=int(getattr(raw, "cache_creation_input_tokens", 0) or 0),
    )


def _text(message: Any) -> str:
    return "".join(b.text for b in message.content if getattr(b, "type", None) == "text")


class AnthropicClient:
    """Anthropic Messages + Batches.  The key comes from ``api_key`` (a callable the caller owns);
    this module never touches the keychain."""

    def __init__(self, api_key: Callable[[], str], *, sdk: Any = None) -> None:
        self._api_key = api_key
        self._sdk = sdk
        self._client: Any = None

    def _get(self) -> Any:
        if self._client is None:
            if self._sdk is None:
                try:
                    import anthropic  # noqa: PLC0415 - heavy import, only when the AI is used
                except ModuleNotFoundError as exc:
                    raise LlmError(missing_extra("ai", "Claude support"), retryable=False) from exc

                self._sdk = anthropic
            self._client = self._sdk.AsyncAnthropic(api_key=self._api_key(), max_retries=0)
        return self._client

    def _wrap(self, exc: Exception) -> LlmError:
        name = type(exc).__name__
        if "Timeout" in name:
            return LlmTimeout(f"{name}: {str(exc)[:200]}", retryable=True)
        retry = any(k in name for k in ("Connection", "RateLimit", "Overloaded", "InternalServer"))
        kinds = {
            "AuthenticationError": "key",
            "PermissionDeniedError": "key",
            "NotFoundError": "model",
            "RateLimitError": "limit",
            "APIConnectionError": "offline",
        }
        kind = "billing" if "credit balance" in str(exc).lower() else kinds.get(name, "")
        return LlmError(f"{name}: {str(exc)[:200]}", retryable=retry, kind=kind)

    async def complete(self, request: LlmRequest, *, timeout: float | None = None) -> LlmResponse:
        try:
            msg = await self._get().messages.create(**_params(request), timeout=timeout)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise self._wrap(exc) from exc
        return LlmResponse(
            _text(msg),
            str(getattr(msg, "model", request.model)),
            _usage(msg.usage),
            getattr(msg, "stop_reason", None),
        )

    async def submit_batch(self, items: Sequence[BatchItem]) -> str:
        try:
            batch = await self._get().messages.batches.create(
                requests=[{"custom_id": i.custom_id, "params": _params(i.request)} for i in items]
            )
        except Exception as exc:
            raise self._wrap(exc) from exc
        return str(batch.id)

    async def batch_status(self, batch_id: str) -> BatchStatus:
        try:
            b = await self._get().messages.batches.retrieve(batch_id)
        except Exception as exc:
            raise self._wrap(exc) from exc
        counts = b.request_counts
        return BatchStatus(
            batch_id,
            ended=str(b.processing_status) == "ended",
            succeeded=int(getattr(counts, "succeeded", 0)),
            failed=sum(int(getattr(counts, k, 0)) for k in ("errored", "canceled", "expired")),
        )

    async def batch_results(self, batch_id: str) -> list[BatchOutcome]:
        out: list[BatchOutcome] = []
        try:
            stream = await self._get().messages.batches.results(batch_id)
            async for entry in stream:
                result = entry.result
                if result.type == "succeeded":
                    msg = result.message
                    out.append(
                        BatchOutcome(
                            entry.custom_id,
                            LlmResponse(_text(msg), str(msg.model), _usage(msg.usage)),
                        )
                    )
                else:
                    out.append(BatchOutcome(entry.custom_id, None, str(result.type)))
        except Exception as exc:
            raise self._wrap(exc) from exc
        return out
