"""Tradovate market data over its WebSocket protocol (quotes and chart history).

Docs read 2026-10-03 (partner.tradovate.com): "Environments" (production market data socket
``wss://md.tradovateapi.com/v1/websocket``, the same for demo and live accounts), "WebSocket connections" (the server opens with
an ``o`` frame; the client authorises with ``authorize\\n<id>\\n\\n<token>``; requests are ``<endpoint>\\n<id>\\n\\n<json body>``;
server messages arrive as ``a[...]`` JSON arrays, responses carry ``s`` (status) and ``i`` (request id), events carry ``e`` and
``d``; the client sends ``[]`` as a heartbeat every 2.5 s and the server drops a connection silent for 15 s; ``h`` frames are
server heartbeats), "Market data request reference" (``md/subscribeQuote`` → ``md`` events with ``quotes[].entries`` Bid, Offer,
Trade, …; ``md/getChart`` with ``chartDescription`` {underlyingType MinuteBar/DailyBar, elementSize, elementSizeUnit
UnderlyingUnits} and ``timeRange`` {asFarAsTimestamp, closestTimestamp, asMuchAsElements} → ``historicalId``/``realtimeId``, then
``chart`` events whose ``charts[].bars`` carry timestamp, open, high, low, close, upVolume, downVolume; a packet ``{id, eoh: true}``
ends the history; ``md/cancelChart``) and the conformance guide (stage 5: market data access, authorising with the access token).

UNVERIFIED: whether a bar's ``timestamp`` is its start or its end.  It is read as the **start**, so a bar counts as complete one bar
length after it: if the stamp is really the end, bars arrive one bar late, never early (no look-ahead).  Market data needs a CME data
subscription on the customer's live Tradovate user.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol

import websockets

from bot.brokers.base import AdapterError, AuthError, NotSupportedError, TransientError
from bot.brokers.timeparse import utc_from
from bot.core.clock import Clock
from bot.core.enums import Timeframe
from bot.core.market import Bar, Quote

__all__ = ["MD_URL", "TradovateMarketData"]

MD_URL = "wss://md.tradovateapi.com/v1/websocket"
HEARTBEAT_SECONDS = 2.5
REPLY_TIMEOUT = 15.0

# timeframe -> (underlyingType, elementSize)
_CHART: dict[Timeframe, tuple[str, int]] = {
    Timeframe.M1: ("MinuteBar", 1),
    Timeframe.M5: ("MinuteBar", 5),
    Timeframe.M15: ("MinuteBar", 15),
    Timeframe.M30: ("MinuteBar", 30),
    Timeframe.H1: ("MinuteBar", 60),
    Timeframe.H4: ("MinuteBar", 240),
    Timeframe.D1: ("DailyBar", 1),
}


class WebSocketLike(Protocol):
    async def send(self, message: str) -> None: ...

    async def recv(self) -> str | bytes: ...

    async def close(self) -> None: ...


WsConnect = Callable[[str], Awaitable[WebSocketLike]]


async def _default_connect(url: str) -> WebSocketLike:
    return await websockets.connect(url)  # type: ignore[no-any-return]


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    return value if isinstance(value, Decimal) else Decimal(str(value))


class _Session:
    """One authorised market-data connection."""

    def __init__(self, ws: WebSocketLike) -> None:
        self.ws = ws
        self._next = 1
        self._beat: asyncio.Task[None] | None = None

    async def open(self, token: str) -> None:
        frame = await asyncio.wait_for(self.ws.recv(), REPLY_TIMEOUT)
        if frame != "o":
            raise TransientError(f"Tradovate market data: unexpected opening frame {frame!r}")
        reply = await self.request("authorize", raw=token)
        if reply.get("s") != 200:
            raise AuthError(f"Tradovate market data refused the token: {reply.get('d')}")
        self._beat = asyncio.create_task(self._heartbeat())

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            await self.ws.send("[]")

    async def close(self) -> None:
        if self._beat is not None:
            self._beat.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._beat
        with contextlib.suppress(Exception):
            await self.ws.close()

    async def send(self, endpoint: str, body: Any = None, *, raw: str | None = None) -> int:
        rid = self._next
        self._next += 1
        payload = raw if raw is not None else ("" if body is None else json.dumps(body))
        await self.ws.send(f"{endpoint}\n{rid}\n\n{payload}")
        return rid

    async def messages(self) -> AsyncIterator[dict[str, Any]]:
        """Every JSON message the server sends (heartbeat frames skipped)."""
        while True:
            frame = await self.ws.recv()
            text = frame.decode() if isinstance(frame, bytes) else frame
            if text in ("o", "h") or not text.startswith("a"):
                if text.startswith("c"):  # close frame
                    raise TransientError(f"Tradovate market data closed the socket: {text}")
                continue
            for item in json.loads(text[1:], parse_float=Decimal):
                if isinstance(item, dict):
                    if item.get("e") == "shutdown":
                        raise TransientError(f"Tradovate market data shutdown: {item.get('d')}")
                    yield item

    async def request(
        self, endpoint: str, body: Any = None, *, raw: str | None = None
    ) -> dict[str, Any]:
        rid = await self.send(endpoint, body, raw=raw)

        async def reply() -> dict[str, Any]:
            async for msg in self.messages():
                if msg.get("i") == rid:
                    return msg
            raise TransientError("Tradovate market data socket ended")

        return await asyncio.wait_for(reply(), REPLY_TIMEOUT)


class TradovateMarketData:
    """Quotes and bars for the Tradovate adapter (each call opens its own authorised socket)."""

    def __init__(
        self,
        token: Callable[[], str],
        *,
        clock: Clock,
        url: str = MD_URL,
        connect: WsConnect | None = None,
    ) -> None:
        self._token, self._url, self._clock = token, url, clock
        self._connect = connect or _default_connect

    async def _session(self) -> _Session:
        try:
            ws = await self._connect(self._url)
        except (OSError, websockets.WebSocketException) as exc:
            raise TransientError(f"Tradovate market data unreachable: {exc}") from exc
        session = _Session(ws)
        try:
            await session.open(self._token())
        except BaseException:
            await session.close()
            raise
        return session

    async def bars(
        self,
        symbol: str,
        key: str,
        tf: Timeframe,
        start: datetime,
        end: datetime,
    ) -> list[Bar]:
        if tf not in _CHART:
            raise NotSupportedError(f"Tradovate charts have no {tf.value} bars in this adapter")
        kind, size = _CHART[tf]
        session = await self._session()
        try:
            reply = await session.request(
                "md/getChart",
                {
                    "symbol": symbol,
                    "chartDescription": {
                        "underlyingType": kind,
                        "elementSize": size,
                        "elementSizeUnit": "UnderlyingUnits",
                        "withHistogram": False,
                    },
                    "timeRange": {
                        "asFarAsTimestamp": start.strftime("%Y-%m-%dT%H:%MZ"),
                        "closestTimestamp": end.strftime("%Y-%m-%dT%H:%MZ"),
                    },
                },
            )
            if reply.get("s") != 200 or not isinstance(reply.get("d"), dict):
                raise AdapterError(f"Tradovate refused the chart for {symbol}: {reply.get('d')}")
            hist = reply["d"].get("historicalId")
            out: dict[datetime, Bar] = {}

            async def collect() -> None:
                async for msg in session.messages():
                    if msg.get("e") != "chart":
                        continue
                    for packet in (msg.get("d") or {}).get("charts", []):
                        if packet.get("id") != hist:
                            continue
                        if packet.get("eoh"):
                            return
                        for raw in packet.get("bars", []):
                            bar = _bar(raw, key, tf)
                            out[bar.exchange_ts] = bar

            await asyncio.wait_for(collect(), REPLY_TIMEOUT * 4)
            with contextlib.suppress(Exception):
                await session.send("md/cancelChart", {"subscriptionId": hist})
            return [out[t] for t in sorted(out)]
        finally:
            await session.close()

    async def quotes(
        self, symbols: Mapping[str, str], contract_keys: Mapping[int, str]
    ) -> AsyncIterator[Quote]:
        """``symbols``: Tradovate contract name -> our instrument key.  Ends with ``TransientError``
        when the socket drops (the caller reconnects)."""
        session = await self._session()
        try:
            for name in symbols:
                reply = await session.request("md/subscribeQuote", {"symbol": name})
                if reply.get("s") != 200:
                    raise AdapterError(f"Tradovate refused quotes for {name}: {reply.get('d')}")
            async for msg in session.messages():
                if msg.get("e") != "md":
                    continue
                for raw in (msg.get("d") or {}).get("quotes", []):
                    key = contract_keys.get(int(raw.get("contractId", -1)))
                    if key is None:
                        continue
                    quote = _quote(raw, key, self._clock.now())
                    if quote is not None:
                        yield quote
            raise TransientError("Tradovate market data socket ended")
        finally:
            await session.close()


def _time(value: Any) -> datetime:
    return utc_from(datetime.fromisoformat(str(value).replace("Z", "+00:00")))


def _bar(raw: Mapping[str, Any], key: str, tf: Timeframe) -> Bar:
    ts = _time(raw["timestamp"])
    up, down = (
        _decimal(raw.get("upVolume")) or Decimal(0),
        _decimal(raw.get("downVolume")) or Decimal(0),
    )
    return Bar(
        instrument_key=key,
        timeframe=tf,
        open=_decimal(raw["open"]),  # type: ignore[arg-type]
        high=_decimal(raw["high"]),  # type: ignore[arg-type]
        low=_decimal(raw["low"]),  # type: ignore[arg-type]
        close=_decimal(raw["close"]),  # type: ignore[arg-type]
        volume=up + down,
        exchange_ts=ts,
        receive_ts=ts + tf.duration,
    )


def _quote(raw: Mapping[str, Any], key: str, received: datetime) -> Quote | None:
    entries = raw.get("entries") or {}

    def price(name: str) -> Decimal | None:
        e = entries.get(name)
        return _decimal(e.get("price")) if isinstance(e, Mapping) else None

    def size(name: str) -> Decimal | None:
        e = entries.get(name)
        return _decimal(e.get("size")) if isinstance(e, Mapping) else None

    bid, ask, last = price("Bid"), price("Offer"), price("Trade")
    if bid is None and ask is None and last is None:
        return None
    ts = _time(raw["timestamp"])
    return Quote(
        instrument_key=key,
        bid=bid,
        ask=ask,
        last=last,
        bid_size=size("Bid"),
        ask_size=size("Offer"),
        last_size=size("Trade"),
        volume=size("TotalTradeVolume"),
        exchange_ts=ts,
        receive_ts=received,
    )
