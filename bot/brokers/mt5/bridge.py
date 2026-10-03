"""The bridge between the bot and a MetaTrader 5 terminal.

MetaTrader 5 has no network API of its own: the official ``MetaTrader5`` Python package talks to a terminal **running on the
same Windows machine** and is not thread-safe.  So a small service (``tools/mt5_bridge.py``) runs next to the terminal and
exposes the package's functions over HTTP; this module is the client.  The protocol is deliberately a thin mirror of the
package: ``POST /call {"method": "...", "args": {...}}`` answered by ``{"ok": true, "result": ...}`` or
``{"ok": false, "error": "..."}``; times are epoch seconds, numbers are JSON numbers (parsed as ``Decimal`` here), named tuples
become objects.  Only the whitelisted methods in :data:`METHODS` exist.  The bridge listens on loopback by default and requires a
bearer token.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Protocol

import httpx

from bot.brokers.base import AdapterError, AuthError, OrderRejectedError, TransientError
from bot.brokers.http import RestClient
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.core.secrets import Secret

__all__ = ["METHODS", "Mt5Bridge", "Mt5HttpBridge"]

METHODS = frozenset(
    {
        "account_info",
        "terminal_info",
        "symbols_get",
        "symbol_info",
        "symbol_info_tick",
        "order_send",
        "positions_get",
        "orders_get",
        "history_orders_get",
        "history_deals_get",
        "copy_rates_range",
    }
)
MUTATING = frozenset({"order_send"})
_LOOPBACK = ("127.0.0.1", "localhost", "[::1]")


class Mt5Bridge(Protocol):
    async def call(self, method: str, **args: Any) -> Any:
        """Call one MetaTrader5 function.  ``TransientError`` = not sent; ``AmbiguousError`` = ``order_send`` may have run."""
        ...

    async def aclose(self) -> None: ...


class Mt5HttpBridge:
    def __init__(
        self,
        base_url: str,
        token: Secret,
        *,
        allow_remote: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
        limiter: RateLimiter | None = None,
    ) -> None:
        host = httpx.URL(base_url).host
        if host not in _LOOPBACK and not allow_remote:
            raise AdapterError(
                f"the MT5 bridge at {host} is not on this machine: it has no encryption; pass allow_remote=True "
                "only over a private network or tunnel"
            )
        self._rest = RestClient(
            base_url.rstrip("/"),
            headers=lambda: {"Authorization": f"Bearer {token.reveal()}"},
            limiter=limiter or RateLimiter({"default": RateSpec(Decimal("20"), 20)}),
            transport=transport,
        )

    async def call(self, method: str, **args: Any) -> Any:
        if method not in METHODS:
            raise AdapterError(f"{method} is not a bridge method")
        res = await self._rest.request(
            "POST", "/call", json_body={"method": method, "args": args}, mutating=method in MUTATING
        )
        if not isinstance(res, dict):
            raise TransientError("the MT5 bridge returned a non-JSON answer")
        if res.get("ok") is True:
            return res.get("result")
        message = str(res.get("error") or "bridge error")
        if "unauthor" in message.lower():
            raise AuthError(message)
        if res.get("kind") == "not_connected":
            raise TransientError(
                message
            )  # the terminal is not connected to its trade server: nothing was sent
        raise OrderRejectedError(message, "BRIDGE") if method in MUTATING else AdapterError(message)

    async def aclose(self) -> None:
        await self._rest.aclose()
