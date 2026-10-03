"""Transport for the cTrader Open API: JSON messages over a WebSocket.

The adapter only needs :class:`CtraderConnection`; tests inject a scripted fake.
:class:`WebSocketJsonConnection` is the real implementation.  Documented: the Open API
accepts Protocol Buffers over TCP/WebSocket **and JSON** (no SDK needed) at
``live|demo.ctraderapi.com`` (5035 for TCP).  UNVERIFIED, from memory: the JSON endpoint is
port 5036 and each message is ``{"clientMsgId": str, "payloadType": int, "payload": {...}}``
with replies echoing ``clientMsgId`` and a heartbeat (payload type 51) every ~10 seconds.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any, Protocol

import websockets

from bot.brokers.base import AmbiguousError, TransientError
from bot.core.dataio import parse_json

__all__ = ["CtraderConnection", "Message", "WebSocketJsonConnection"]

Message = tuple[int, dict[str, Any]]  # (payloadType, payload)
HEARTBEAT = 51


class CtraderConnection(Protocol):
    connected: bool

    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    async def request(
        self, payload_type: int, payload: dict[str, Any], *, mutating: bool = False
    ) -> Message:
        """Send one message and return the reply that echoes its ``clientMsgId``.

        Raises ``TransientError`` if it could not be sent, ``AmbiguousError`` if a
        *mutating* request may have reached the server but no reply arrived.
        """
        ...

    def events(self) -> AsyncIterator[Message]:
        """Unsolicited messages (execution and spot events)."""
        ...


class WebSocketJsonConnection:
    def __init__(
        self, url: str, *, request_timeout: float = 10.0, heartbeat_seconds: float = 10.0
    ) -> None:
        self.url = url
        self.connected = False
        self.last_error: Exception | None = None
        self._timeout, self._hb = request_timeout, heartbeat_seconds
        self._ws: Any = None
        self._pending: dict[str, asyncio.Future[Message]] = {}
        self._queue: asyncio.Queue[Message] = asyncio.Queue(maxsize=10_000)
        self._tasks: list[asyncio.Task[None]] = []

    async def connect(self) -> None:
        try:
            self._ws = await websockets.connect(self.url, open_timeout=self._timeout)
        except (OSError, TimeoutError, websockets.WebSocketException) as exc:
            raise TransientError(f"cTrader connect failed: {type(exc).__name__}") from exc
        self.connected = True
        self._tasks = [asyncio.create_task(self._reader()), asyncio.create_task(self._heartbeat())]

    async def close(self) -> None:
        self.connected = False
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._tasks = []
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(TransientError("cTrader connection closed"))
        self._pending.clear()

    async def _reader(self) -> None:
        try:
            async for raw in self._ws:
                msg = parse_json(raw)  # decimals, never floats
                ptype, payload, mid = (
                    int(msg["payloadType"]),
                    msg.get("payload") or {},
                    msg.get("clientMsgId"),
                )
                if mid in self._pending:
                    fut = self._pending.pop(mid)
                    if not fut.done():
                        fut.set_result((ptype, payload))
                elif ptype != HEARTBEAT:
                    with contextlib.suppress(asyncio.QueueFull):
                        self._queue.put_nowait((ptype, payload))
        except Exception as exc:
            self.last_error = exc  # pending callers get AmbiguousError below
        finally:
            self.connected = False
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(AmbiguousError("cTrader connection dropped before a reply"))
            self._pending.clear()

    async def _heartbeat(self) -> None:
        while self.connected:
            await asyncio.sleep(self._hb)
            with contextlib.suppress(Exception):
                await self._ws.send(json.dumps({"payloadType": HEARTBEAT, "payload": {}}))

    async def request(
        self, payload_type: int, payload: dict[str, Any], *, mutating: bool = False
    ) -> Message:
        if not self.connected or self._ws is None:
            raise TransientError("cTrader connection is not open")
        mid = uuid.uuid4().hex
        fut: asyncio.Future[Message] = asyncio.get_running_loop().create_future()
        self._pending[mid] = fut
        try:
            await self._ws.send(
                json.dumps({"clientMsgId": mid, "payloadType": payload_type, "payload": payload})
            )
        except Exception as exc:
            self._pending.pop(mid, None)
            raise TransientError(f"cTrader send failed: {type(exc).__name__}") from exc
        try:
            return await asyncio.wait_for(fut, self._timeout)
        except TimeoutError as exc:
            self._pending.pop(mid, None)
            cls = AmbiguousError if mutating else TransientError
            raise cls("cTrader reply timed out") from exc

    async def events(self) -> AsyncIterator[Message]:
        while self.connected or not self._queue.empty():
            try:
                yield await asyncio.wait_for(self._queue.get(), 1.0)
            except TimeoutError:
                continue
