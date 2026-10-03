"""A small async REST client shared by the HTTP-based adapters.

* Numbers are parsed into ``Decimal`` (``httpx``'s ``.json()`` would produce floats).
* Every call waits on the per-endpoint token bucket first.
* Failures are mapped to the taxonomy in ``base.py``: a connection that never opened is
  ``TransientError`` (nothing was sent); a timeout/reset *after* sending a mutating request is
  ``AmbiguousError`` (the broker may have processed it).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import timedelta
from decimal import Decimal
from typing import Any

import httpx

from bot.brokers.base import (
    AdapterError,
    AmbiguousError,
    AuthError,
    OrderRejectedError,
    RateLimitError,
    TransientError,
)
from bot.brokers.ratelimit import RateLimiter
from bot.core.dataio import dump_json, parse_json

__all__ = ["ErrorMapper", "RestClient", "Signer"]

ErrorMapper = Callable[[int, Any, str], AdapterError | None]
Signer = Callable[[str, str, str], Mapping[str, str]]  # (method, path, body text) -> extra headers
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


class RestClient:
    def __init__(
        self,
        base_url: str,
        *,
        headers: Callable[[], Mapping[str, str]],
        limiter: RateLimiter,
        error_mapper: ErrorMapper | None = None,
        signer: Signer | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: timedelta = timedelta(seconds=10),
    ) -> None:
        self._headers = headers
        self._limiter = limiter
        self._map = error_mapper
        self._signer = signer
        self._client = httpx.AsyncClient(
            base_url=base_url, transport=transport, timeout=timeout.total_seconds()
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        data: Mapping[str, Any] | None = None,
        json_body: Any = None,
        endpoint: str = "default",
        mutating: bool = False,
        raw: bool = False,
        with_headers: bool = False,
    ) -> Any:
        await self._limiter.acquire(endpoint)
        headers = dict(self._headers())
        text = None if json_body is None else dump_json(json_body)
        if text is not None:
            headers["Content-Type"] = "application/json"
        if self._signer is not None:
            headers.update(self._signer(method, path, text or ""))
        try:
            response = await self._client.request(
                method,
                path,
                params=params,
                data=data,
                content=None if text is None else text.encode(),
                headers=headers,
            )
        except _NOT_SENT as exc:
            raise TransientError(
                f"{method} {path}: could not connect ({type(exc).__name__})"
            ) from exc
        except httpx.TimeoutException as exc:
            cls = AmbiguousError if mutating else TransientError
            raise cls(f"{method} {path}: timed out ({type(exc).__name__})") from exc
        except httpx.TransportError as exc:
            cls = AmbiguousError if mutating else TransientError
            raise cls(
                f"{method} {path}: connection failed mid-request ({type(exc).__name__})"
            ) from exc
        body = self._handle(f"{method} {path}", response, endpoint, mutating=mutating, raw=raw)
        return (body, dict(response.headers)) if with_headers else body

    def _handle(
        self, label: str, response: httpx.Response, endpoint: str, *, mutating: bool, raw: bool
    ) -> Any:
        status = response.status_code
        text = response.text
        body: Any = None
        if not raw or status >= 400:
            try:
                body = parse_json(text) if text.strip() else None
            except ValueError:
                body = None
        if status == 429:
            retry = response.headers.get("Retry-After")
            wait = (
                timedelta(seconds=int(retry)) if retry and retry.isdigit() else timedelta(seconds=1)
            )
            self._limiter.penalize(endpoint, Decimal(wait.total_seconds()))
            raise RateLimitError(f"{label}: rate limited", wait)
        if status >= 400 and self._map is not None:
            mapped = self._map(status, body, text)
            if mapped is not None:
                raise mapped
        if status in (401, 403):
            raise AuthError(f"{label}: not authorised ({status})")
        if status >= 500:
            cls = AmbiguousError if mutating else TransientError
            raise cls(f"{label}: server error {status}")
        if status >= 400:
            raise OrderRejectedError(f"{label}: {status} {text[:200]}", str(status))
        return text if raw else body
