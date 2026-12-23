"""Practice crypto futures (USDT perpetuals): live public prices, pretend money.

This adapter can only simulate.  It asks an exchange (through CCXT) for **public** market data with no
API key, so it has nothing it could place a real order with, and the registry refuses it in LIVE mode.

How the practice account differs from a real futures account:

* 1x only.  A position can never be worth more than the account, so there is no borrowed money and no
  liquidation.  Long and short both work.
* Every fill pays ``fee_rate`` and market/stop fills slip by ``slippage``.
* Funding is paid or received on open positions at the exchange's published rate and time.
* USDT is counted as 1 US dollar.
* Stops and targets are watched by this program, so they only fill while it is running; after a gap
  they fill at the price then, which can be far worse than the stop.

The account is kept in ``state_file`` so a restart does not lose positions.
"""

from __future__ import annotations

import asyncio
import importlib
import itertools
import json
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from bot.brokers.base import AdapterError, OrderChanges, TransientError
from bot.brokers.ccxt import mapping
from bot.brokers.ccxt.adapter import _map_error, fetch_bars
from bot.brokers.paper import PaperBroker, _Rec
from bot.core.enums import AssetClass, Capability, OrderStatus, Timeframe
from bot.core.extras import missing_extra
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.market import Bar, Quote
from bot.core.money import Money
from bot.core.orders import Fill, OrderAck, OrderRequest
from bot.core.ticks import TickTable

__all__ = ["PerpPracticeBroker"]

_SUFFIX = "-PERP"
_FUNDING_REFRESH = 300  # seconds between looks at the funding rate of a held position


def _perp_spec(market: dict[str, Any], mode: int, as_of: Any) -> InstrumentSpec | None:
    """An active USDT-settled linear perpetual; anything we cannot describe exactly is skipped."""
    if not (market.get("swap") and market.get("linear")) or market.get("active") is False:
        return None
    if market.get("settle") != "USDT" or market.get("quote") != "USDT":
        return None
    precision = market.get("precision") or {}
    tick = mapping._increment(precision.get("price"), mode)
    step = mapping._increment(precision.get("amount"), mode)
    size = mapping.dec(market.get("contractSize")) or Decimal(1)
    base = str(market.get("base") or "")
    if tick is None or step is None or not base or size <= 0:
        return None
    minimum = mapping.dec(((market.get("limits") or {}).get("amount") or {}).get("min"))
    return InstrumentSpec(
        instrument=Instrument(
            symbol=f"{base}/USDT{_SUFFIX}",
            exchange="CRYPTO",
            asset_class=AssetClass.FUTURE,
            currency="USD",
            underlying=base,
        ),
        name=f"{base} perpetual future (USDT)",
        lot_size=step,
        qty_step=step,
        min_quantity=max(minimum, step) if minimum else step,
        multiplier=size,
        tick_table=TickTable.flat(tick),
        allows_fractional=True,
        allows_short=True,
        is_tradable=True,
        as_of=as_of,
        source="ccxt",
    )


@dataclass
class PerpPracticeBroker(PaperBroker):
    name: str = "futures-practice"
    starting_cash: Decimal = Decimal(10_000)
    slippage: Decimal = Decimal("0.0002")
    exchange_id: str = "binanceusdm"  # whose public prices are followed
    fee_rate: Decimal = Decimal("0.0005")  # per fill, of the position's value
    state_file: str = ""  # empty: nothing is kept across restarts
    poll_seconds: float = 2.0
    exchange: Any = None  # tests pass a fake

    def __post_init__(self) -> None:
        super().__post_init__()
        self.paper = True
        self.capabilities = frozenset(
            {Capability.CRYPTO, Capability.FUTURES, Capability.SHORTING, Capability.PAPER}
        )
        self._funding: dict[str, tuple[datetime, Decimal]] = {}  # key -> (due at, rate)
        self._funding_seen: dict[str, datetime] = {}
        self._venue: dict[str, str] = {}  # key -> the exchange's own symbol
        self._load()

    # ------------------------------------------------------------------ public market data
    async def _call(self, method: str, *args: Any) -> Any:
        try:
            return await getattr(self.exchange, method)(*args)
        except AdapterError:
            raise
        except Exception as exc:
            raise _map_error(exc, mutating=False) from exc

    async def connect(self) -> None:
        if self.exchange is None:
            try:
                module = importlib.import_module("ccxt.async_support")
            except ModuleNotFoundError as exc:
                raise AdapterError(missing_extra("crypto", "Crypto exchange support")) from exc
            cls = getattr(module, self.exchange_id, None)
            if cls is None:
                raise AdapterError(f"ccxt has no exchange {self.exchange_id!r}")
            self.exchange = cls({"enableRateLimit": True})  # no key: public data only
            self.exchange.number = str
        await self._call("load_markets")
        mode = int(getattr(self.exchange, "precisionMode", mapping.TICK_SIZE))
        today = self.clock.now().date()
        found = {
            str(m["symbol"]): _perp_spec(m, mode, today) for m in self.exchange.markets.values()
        }
        self.specs = {s.key: s for s in found.values() if s is not None}
        self._venue = {s.key: symbol for symbol, s in found.items() if s is not None}
        lost = sorted(k for k, (q, _) in self._positions.items() if q and k not in self.specs)
        if lost:
            raise AdapterError(f"the practice account holds {', '.join(lost)}, no longer listed")
        self.connected = True

    async def aclose(self) -> None:
        self.connected = False
        if self.exchange is not None and hasattr(self.exchange, "close"):
            await self.exchange.close()

    def _venue_symbol(self, key: str) -> str:
        symbol = self._venue.get(key)
        if symbol is None:
            raise AdapterError(f"{key} is not a USDT perpetual on {self.exchange_id}")
        return symbol

    async def history(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        self._require()
        symbol = self._venue_symbol(inst.key)
        return await fetch_bars(
            self._call, self.clock, inst, symbol=symbol, tf=tf, start=start, end=end
        )

    async def _quotes_for(self, keys: list[str]) -> list[Quote]:
        symbols = {self._venue_symbol(k): k for k in keys}
        tickers = await self._call("fetch_tickers", list(symbols))
        if self.exchange.has.get("fetchBidsAsks"):  # some venues leave bid/ask out of tickers
            for symbol, row in (await self._call("fetch_bids_asks", list(symbols))).items():
                if symbol in tickers:
                    tickers[symbol] = {**tickers[symbol], "bid": row["bid"], "ask": row["ask"]}
        now = self.clock.now()
        out = []
        for symbol, key in symbols.items():
            t = tickers.get(symbol)
            if not t:
                continue
            stamp = t.get("timestamp")
            out.append(
                Quote(
                    instrument_key=key,
                    bid=mapping.dec(t.get("bid")),
                    ask=mapping.dec(t.get("ask")),
                    last=mapping.dec(t.get("last")),
                    exchange_ts=datetime.fromtimestamp(int(stamp) / 1000, UTC) if stamp else now,
                    receive_ts=now,
                )
            )
        return out

    def set_quote(self, quote: Quote) -> None:
        super().set_quote(quote)
        self._quote_q.get_nowait()  # this adapter streams what it polls; nothing reads the queue

    async def stream_quotes(self, instruments: list[Instrument]) -> AsyncIterator[Quote]:
        self._require()
        while self.connected:
            # also whatever is held or resting, or its stop could never fill
            keys = {i.key for i in instruments}
            keys |= {k for k, (q, _) in self._positions.items() if q}
            keys |= {
                r.request.instrument.key
                for r in self._orders.values()
                if r.status in (OrderStatus.ACKNOWLEDGED, OrderStatus.PARTIALLY_FILLED)
            }
            for quote in await self._quotes_for(sorted(keys)):
                self.set_quote(quote)
                yield quote
            await self._apply_funding()
            await asyncio.sleep(self.poll_seconds)
        raise TransientError(f"{self.name} is not connected")

    # ------------------------------------------------------------------ costs
    def estimate_margin(self, req: OrderRequest) -> Money:
        """1x: the whole value of the position is set aside, so there is nothing borrowed to liquidate."""
        key = req.instrument.key
        quote = self.quote(key)
        price = req.limit_price or (quote.reference_price if quote else None)
        if price is None:
            raise ValueError("no price to estimate margin from")
        return self.specs[key].notional(price, req.quantity)

    def _fee(self, qty: Decimal, price: Decimal, spec: InstrumentSpec) -> Money | None:
        return Money(amount=qty * price * spec.multiplier * self.fee_rate, currency=self.currency)

    async def _apply_funding(self) -> None:
        """A positive rate is paid by buyers to sellers; a negative one the other way round."""
        now = self.clock.now()
        for key, (qty, avg) in list(self._positions.items()):
            if not qty:
                self._funding.pop(key, None)
                self._funding_seen.pop(key, None)
                continue
            due = self._funding.get(key)
            if due is not None and now >= due[0]:
                self.cash -= self._position_value(key, qty, avg) * due[1]
                del self._funding[key]
                self._funding_seen.pop(key, None)
                self._save()
            seen = self._funding_seen.get(key)
            if seen is not None and (now - seen).total_seconds() < _FUNDING_REFRESH:
                continue
            row = await self._call("fetch_funding_rate", self._venue_symbol(key))
            rate, at = mapping.dec(row.get("fundingRate")), row.get("fundingTimestamp")
            self._funding_seen[key] = now
            if rate is None or not at:
                continue
            when = datetime.fromtimestamp(int(at) / 1000, UTC)
            if when > now:
                self._funding[key] = (when, rate)
                self._save()

    # ------------------------------------------------------------------ keeping the account
    async def place_order(self, req: OrderRequest) -> OrderAck:
        ack = await super().place_order(req)
        self._save()
        return ack

    async def modify_order(self, broker_order_id: str, changes: OrderChanges) -> OrderAck:
        ack = await super().modify_order(broker_order_id, changes)
        self._save()
        return ack

    async def cancel_order(self, broker_order_id: str) -> None:
        await super().cancel_order(broker_order_id)
        self._save()

    def _apply_fill(self, rec: _Rec, qty: Decimal, price: Decimal) -> None:
        super()._apply_fill(rec, qty, price)
        self._save()

    def _save(self) -> None:
        if not self.state_file:
            return

        def text(v: object) -> str | None:
            return None if v is None else str(v)

        orders = [
            {
                "request": r.request.model_dump(mode="json"),
                "broker_order_id": r.broker_order_id,
                "status": r.status.value,
                "quantity": str(r.quantity),
                "filled": str(r.filled),
                "notional": str(r.notional),
                "limit_price": text(r.limit_price),
                "stop_price": text(r.stop_price),
                "triggered": r.triggered,
                "updated_at": r.updated_at.isoformat() if r.updated_at else None,
            }
            for r in self._orders.values()
        ]
        data = {
            "cash": str(self.cash),
            "positions": {k: [str(q), str(a)] for k, (q, a) in self._positions.items()},
            "funding": {k: [at.isoformat(), str(r)] for k, (at, r) in self._funding.items()},
            "orders": orders,
            "fills": [f.model_dump(mode="json") for f in self._fills],
        }
        path = Path(self.state_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(".tmp")
        partial.write_text(json.dumps(data))
        os.replace(partial, path)

    def _load(self) -> None:
        if not self.state_file or not Path(self.state_file).exists():
            return

        def number(v: str | None) -> Decimal | None:
            return None if v is None else Decimal(v)

        try:
            data = json.loads(Path(self.state_file).read_text())
            self.cash = Decimal(data["cash"])
            self._positions = {
                k: (Decimal(q), Decimal(a)) for k, (q, a) in data["positions"].items()
            }
            self._funding = {
                k: (datetime.fromisoformat(at), Decimal(r))
                for k, (at, r) in data["funding"].items()
            }
            for o in data["orders"]:
                request = OrderRequest.model_validate(o["request"])
                rec = _Rec(
                    request,
                    o["broker_order_id"],
                    quantity=Decimal(o["quantity"]),
                    status=OrderStatus(o["status"]),
                    filled=Decimal(o["filled"]),
                    notional=Decimal(o["notional"]),
                    limit_price=number(o["limit_price"]),
                    stop_price=number(o["stop_price"]),
                    triggered=o["triggered"],
                    updated_at=datetime.fromisoformat(o["updated_at"]) if o["updated_at"] else None,
                )
                self._orders[rec.broker_order_id] = rec
                self._by_client[request.client_order_id] = rec.broker_order_id
            self._fills = [Fill.model_validate(f) for f in data["fills"]]
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
            # never start over silently: that would forget open positions
            raise AdapterError(
                f"cannot read the practice account {self.state_file}: {exc}"
            ) from exc
        self._ids = itertools.count(len(self._orders) + 1)
        self._exec_ids = itertools.count(len(self._fills) + 1)
