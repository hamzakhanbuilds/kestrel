"""MetaTrader 5 adapter (FX through any MT5 broker), via the bridge in :mod:`bot.brokers.mt5.bridge`.

Docs read 2026-10-02 (mql5.com python_metatrader5: order_send, trade request actions, order properties, trade result).
Confirmed: ``order_send`` takes ``action``, ``magic``, ``order``, ``symbol``, ``volume`` (**lots**), ``price``, ``stoplimit``, ``sl``,
``tp``, ``deviation`` (points), ``type``, ``type_filling``, ``type_time``, ``expiration``, ``comment``, ``position`` and returns
``retcode``, ``deal``, ``order``, ``volume``, ``price``, ``bid``, ``ask``, ``comment``, ``request_id``; trade actions DEAL (market),
PENDING, SLTP, MODIFY, REMOVE, CLOSE_BY; order types BUY/SELL/BUY_LIMIT/SELL_LIMIT/BUY_STOP/SELL_STOP/BUY_STOP_LIMIT/
SELL_STOP_LIMIT; order states STARTED, PLACED, CANCELED, PARTIAL, FILLED, REJECTED, EXPIRED, REQUEST_*; filling types FOK, IOC,
RETURN, BOC; time types GTC, DAY, SPECIFIED, SPECIFIED_DAY; retcodes 10004 requote, 10006 reject, 10014 invalid volume,
10015 invalid price, 10016 invalid stops, 10019 no money.  The numeric constants and the other retcodes below are from the
author's memory of the MetaTrader5 package and UNVERIFIED (docs/brokers/mt5.md).

Mapping choices: quantities are **units** of the base currency (lots × contract size); ``comment`` (31 characters) carries our
reference and ``magic`` identifies this bot's orders; **hedging accounts are refused** (a market sell on a long position would
open a second, opposite position instead of closing it).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from bot.brokers.base import (
    AdapterError,
    AmbiguousError,
    AuthError,
    BrokerOrder,
    HealthStatus,
    NotSupportedError,
    OrderChanges,
    OrderRejectedError,
    RateLimitError,
    TransientError,
)
from bot.brokers.mt5.bridge import Mt5Bridge
from bot.brokers.restbase import RestBrokerAdapter
from bot.core.clock import Clock
from bot.core.decimals import ZERO, to_decimal
from bot.core.enums import (
    AssetClass,
    Capability,
    OrderStatus,
    OrderType,
    ProductType,
    Side,
    Timeframe,
    TimeInForce,
)
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.market import Bar, Quote
from bot.core.money import Money
from bot.core.orders import AccountSummary, Fill, OrderAck, OrderRequest, Position
from bot.core.ticks import TickTable

__all__ = ["Mt5Adapter", "status_for"]

# trade actions / order types / states / filling / time (memory; the names are documented)
ACTION_DEAL, ACTION_PENDING, ACTION_MODIFY, ACTION_REMOVE = 1, 5, 7, 8
(
    T_BUY,
    T_SELL,
    T_BUY_LIMIT,
    T_SELL_LIMIT,
    T_BUY_STOP,
    T_SELL_STOP,
    T_BUY_STOP_LIMIT,
    T_SELL_STOP_LIMIT,
) = range(8)
FILL_FOK, FILL_IOC, FILL_RETURN = 0, 1, 2
SYMBOL_FILL_FOK, SYMBOL_FILL_IOC = 1, 2  # bit flags of SYMBOL_FILLING_MODE
TIME_GTC, TIME_DAY = 0, 1
ST_STARTED, ST_PLACED, ST_CANCELED, ST_PARTIAL, ST_FILLED, ST_REJECTED, ST_EXPIRED = range(7)
MARGIN_HEDGING = 2  # ACCOUNT_MARGIN_MODE_RETAIL_HEDGING
RET_DONE, RET_PLACED, RET_PARTIAL = 10009, 10008, 10010
_AMBIGUOUS = {10012}  # request timed out
_NOT_SENT = {10031, 10032}  # no connection with the trade server / only real accounts
_THROTTLED = {10024}
_MARKET = {OrderType.MARKET}
_TF = {
    Timeframe.M1: 1,
    Timeframe.M5: 5,
    Timeframe.M15: 15,
    Timeframe.M30: 30,
    Timeframe.H1: 16385,
    Timeframe.H4: 16388,
    Timeframe.D1: 16408,
    Timeframe.W1: 32769,
}
COMMENT_LIMIT = 31


def status_for(state: int | None, filled: Decimal) -> OrderStatus:  # noqa: PLR0911
    if state == ST_FILLED:
        return OrderStatus.FILLED
    if state in (ST_CANCELED, ST_EXPIRED):
        return OrderStatus.CANCELLED
    if state == ST_REJECTED:
        return OrderStatus.REJECTED
    if state == ST_STARTED:
        return OrderStatus.SUBMITTING
    if state == ST_PARTIAL:
        return OrderStatus.PARTIALLY_FILLED
    if state == ST_PLACED:
        return OrderStatus.PARTIALLY_FILLED if filled > 0 else OrderStatus.ACKNOWLEDGED
    return OrderStatus.UNKNOWN  # REQUEST_ADD/MODIFY/CANCEL and anything new: ask again, never guess


class Mt5Adapter(RestBrokerAdapter):
    name = "mt5"
    capabilities = frozenset({Capability.FX, Capability.SHORTING})
    max_ref_length = COMMENT_LIMIT

    def __init__(
        self,
        bridge: Mt5Bridge,
        *,
        magic: int,
        symbols: Mapping[str, str] | None = None,
        paper: bool = True,
        deviation_points: int = 10,
        netting_confirmed: bool = False,
        clock: Clock | None = None,
        poll_seconds: float = 1.0,
        guard_duplicates: bool = True,
    ) -> None:
        super().__init__(clock=clock, poll_seconds=poll_seconds, guard_duplicates=guard_duplicates)
        self.paper = paper
        self._bridge, self._magic, self._deviation = bridge, magic, deviation_points
        self._wanted = (
            dict(symbols) if symbols is not None else None
        )  # neutral symbol -> broker symbol name
        self._netting_confirmed = netting_confirmed
        self._by_broker: dict[str, InstrumentSpec] = {}
        self._contract: dict[str, Decimal] = {}
        self._account_login: str = ""

    async def aclose(self) -> None:
        await super().disconnect()
        await self._bridge.aclose()

    # ------------------------------------------------------------------ session
    async def _login(self) -> None:
        info = await self._bridge.call("account_info")
        if not info:
            raise AuthError("the MT5 terminal has no logged-in account")
        mode = info.get("margin_mode")
        if mode is not None and int(mode) == MARGIN_HEDGING:
            raise AuthError(
                "this MT5 account is a HEDGING account: opposite orders would open new positions instead of closing"
            )
        if mode is None and not self._netting_confirmed:
            raise AuthError(
                "cannot tell whether the MT5 account is netting: pass netting_confirmed=True once you have checked"
            )
        if not info.get("trade_allowed", True):
            raise AuthError(
                "trading is not allowed on this MT5 account (investor password or server restriction)"
            )
        self._account_login = str(info.get("login", ""))

    async def _ping(self) -> HealthStatus:
        term = await self._bridge.call("terminal_info")
        ok = bool(term and term.get("connected") and term.get("trade_allowed"))
        detail = (
            "MT5 terminal connected"
            if ok
            else "MT5 terminal disconnected or algorithmic trading disabled"
        )
        return HealthStatus(ok=ok, detail=detail, checked_at=self._clock.now())

    async def _account(self) -> AccountSummary:
        d = await self._bridge.call("account_info")
        ccy = str(d["currency"])
        return AccountSummary(
            account_id=str(d.get("login", self._account_login)),
            broker=self.name,
            equity=Money(amount=to_decimal(d["equity"]), currency=ccy),
            cash=Money(amount=to_decimal(d["balance"]), currency=ccy),
            margin_used=Money(amount=to_decimal(d.get("margin") or 0), currency=ccy),
            margin_available=Money(
                amount=max(ZERO, to_decimal(d.get("margin_free") or 0)), currency=ccy
            ),
            as_of=self._clock.now(),
        )

    # ------------------------------------------------------------------ instruments
    async def _master(self) -> list[InstrumentSpec]:
        names = self._wanted or {s: s for s in await self._fx_names()}
        today, out = self._clock.now().date(), []
        for neutral, broker_name in names.items():
            info = await self._bridge.call("symbol_info", symbol=broker_name)
            if not info:
                raise AdapterError(f"MT5 does not know the symbol {broker_name}")
            contract = to_decimal(info["trade_contract_size"])
            step = to_decimal(info["volume_step"]) * contract
            if step <= 0:
                continue
            tick = to_decimal(info.get("trade_tick_size") or info["point"])
            spec = InstrumentSpec(
                instrument=Instrument(
                    symbol=neutral,
                    exchange="FOREX",
                    asset_class=AssetClass.FX,
                    currency=str(info["currency_profit"]),
                ),
                name=f"{info.get('currency_base', neutral[:3])}/{info['currency_profit']}",
                tokens={"mt5": broker_name},
                lot_size=step,
                qty_step=step,
                min_quantity=max(to_decimal(info["volume_min"]) * contract, step),
                freeze_quantity=to_decimal(info["volume_max"]) * contract
                if info.get("volume_max")
                else None,
                tick_table=TickTable.flat(format(tick, "f")) if tick > 0 else None,
                allows_short=True,
                allows_fractional=step < 1,
                as_of=today,
                source=self.name,
            )
            out.append(spec)
            self._contract[broker_name] = contract
        self._by_broker = {s.tokens["mt5"]: s for s in out}
        return out

    async def _fx_names(self) -> list[str]:
        rows = await self._bridge.call("symbols_get", group="*")
        rows = [r for r in rows or [] if str(r.get("path", "Forex")).lower().startswith("forex")]
        return [
            str(r["name"])
            for r in rows
            if len(str(r["name"])) == 6 and str(r["name"]).isalpha() and str(r["name"]).isupper()
        ]

    # ------------------------------------------------------------------ positions / orders
    async def _positions(self) -> list[Position]:
        net: dict[
            str, tuple[Decimal, Decimal]
        ] = {}  # broker symbol -> (signed units, cost of the larger side)
        for p in await self._bridge.call("positions_get") or []:
            sym = str(p["symbol"])
            units = to_decimal(p["volume"]) * self._contract.get(sym, Decimal(1))
            signed = units if int(p["type"]) == T_BUY else -units
            q, cost = net.get(sym, (ZERO, ZERO))
            net[sym] = (q + signed, cost + units * to_decimal(p["price_open"]))
        out: list[Position] = []
        for sym, (qty, cost) in net.items():
            if qty == 0:
                continue
            spec = self._by_broker.get(sym)
            if spec is None:
                raise AdapterError(
                    f"position in {sym} is not in the configured symbols; refresh the master"
                )
            out.append(
                Position(
                    instrument=spec.instrument,
                    quantity=qty,
                    avg_price=cost / abs(qty),
                    mark_price=None,
                    product=ProductType.MARGIN,
                    broker=self.name,
                    account_id=self._account_login,
                    updated_at=self._clock.now(),
                )
            )
        return out

    def _to_order(self, o: Mapping[str, Any], *, pending: bool) -> BrokerOrder:
        sym = str(o["symbol"])
        contract = self._contract.get(sym, Decimal(1))
        initial = to_decimal(o["volume_initial"]) * contract
        current = to_decimal(o.get("volume_current") or 0) * contract
        filled = (
            max(ZERO, initial - current)
            if pending
            else initial - current
            if int(o.get("state", ST_FILLED)) != ST_FILLED
            else initial
        )
        spec = self._by_broker.get(sym)
        otype_code = int(o["type"])
        buy = otype_code in (T_BUY, T_BUY_LIMIT, T_BUY_STOP, T_BUY_STOP_LIMIT)
        if otype_code in (T_BUY, T_SELL):
            otype = OrderType.MARKET
        elif otype_code in (T_BUY_LIMIT, T_SELL_LIMIT):
            otype = OrderType.LIMIT
        elif otype_code in (T_BUY_STOP, T_SELL_STOP):
            otype = OrderType.STOP
        else:
            otype = OrderType.STOP_LIMIT
        price_open = to_decimal(o["price_open"]) if o.get("price_open") else None
        comment = str(o["comment"]) if o.get("comment") else None
        ref = comment if comment and int(o.get("magic", self._magic)) == self._magic else None
        state = int(o["state"]) if o.get("state") is not None else None
        return BrokerOrder(
            client_order_id=ref,
            client_ref=ref,
            broker_order_id=str(o["ticket"]),
            status=status_for(state, filled),
            instrument_key=spec.key if spec else f"UNKNOWN:{sym}",
            side=Side.BUY if buy else Side.SELL,
            order_type=otype,
            quantity=initial,
            filled_quantity=min(filled, initial),
            avg_fill_price=to_decimal(o["price_current"])
            if filled > 0 and not pending and o.get("price_current")
            else None,
            limit_price=(
                to_decimal(o["price_stoplimit"])
                if otype is OrderType.STOP_LIMIT and o.get("price_stoplimit")
                else price_open
            )
            if otype in (OrderType.LIMIT, OrderType.STOP_LIMIT)
            else None,
            stop_price=price_open if otype in (OrderType.STOP, OrderType.STOP_LIMIT) else None,
            time_in_force=TimeInForce.DAY
            if int(o.get("type_time", TIME_GTC)) == TIME_DAY
            else TimeInForce.GTC,
            reject_reason=None,
            updated_at=datetime.fromtimestamp(int(o.get("time_setup_msc") or 0) / 1000, UTC)
            if o.get("time_setup_msc")
            else self._clock.now(),
            raw_status=str(o.get("state")),
        )

    async def _open_orders(self) -> list[BrokerOrder]:
        rows = await self._bridge.call("orders_get") or []
        return [
            self._to_order({**r, "state": r.get("state", ST_PLACED)}, pending=True)
            for r in rows
            if int(r.get("magic", self._magic)) == self._magic
        ]

    async def _order_by_ref(self, ref: str) -> BrokerOrder | None:
        for r in await self._bridge.call("orders_get") or []:
            if r.get("comment") == ref and int(r.get("magic", self._magic)) == self._magic:
                return self._to_order({**r, "state": r.get("state", ST_PLACED)}, pending=True)
        end = int(self._clock.now().timestamp()) + 3600
        start = end - 3 * 86400
        for r in await self._bridge.call("history_orders_get", date_from=start, date_to=end) or []:
            if r.get("comment") == ref and int(r.get("magic", self._magic)) == self._magic:
                return self._to_order(r, pending=False)
        return None

    def _validate(self, req: OrderRequest) -> None:
        if req.order_type not in (
            OrderType.MARKET,
            OrderType.LIMIT,
            OrderType.STOP,
            OrderType.STOP_LIMIT,
        ):
            raise OrderRejectedError(
                f"order type {req.order_type.value} is not mapped for MT5", "UNSUPPORTED"
            )
        pending = req.order_type not in _MARKET
        if pending and req.time_in_force not in (TimeInForce.GTC, TimeInForce.DAY):
            raise OrderRejectedError("pending MT5 orders support GTC and DAY only", "UNSUPPORTED")
        if not pending and req.time_in_force not in (
            TimeInForce.IOC,
            TimeInForce.FOK,
            TimeInForce.GTC,
            TimeInForce.DAY,
        ):
            raise OrderRejectedError(
                "time in force not mapped for MT5 market orders", "UNSUPPORTED"
            )
        spec = self._specs.get(req.instrument.key)
        if spec is None:
            raise OrderRejectedError(
                f"{req.instrument.key} is not in the configured symbols", "UNKNOWN"
            )
        if req.quantity % spec.quantity_step != 0:
            raise OrderRejectedError(
                f"quantity must be a multiple of {spec.quantity_step} units", "BAD_VOLUME"
            )

    @staticmethod
    def _px(symbol: Mapping[str, Any], price: Decimal) -> str:
        """A price rounded to the symbol's digits (the terminal rejects other precisions)."""
        return format(price.quantize(Decimal(1).scaleb(-int(symbol["digits"]))), "f")

    @staticmethod
    def _filling(symbol: dict[str, Any], tif: TimeInForce) -> int:
        """Pick a filling type the symbol allows (``filling_mode`` bit flags): IOC/FOK as asked, else the first supported."""
        mode = int(symbol.get("filling_mode", 0))
        wanted = FILL_FOK if tif is TimeInForce.FOK else FILL_IOC
        flag = SYMBOL_FILL_FOK if wanted == FILL_FOK else SYMBOL_FILL_IOC
        if mode & flag:
            return wanted
        if mode & SYMBOL_FILL_IOC:
            return FILL_IOC
        if mode & SYMBOL_FILL_FOK:
            return FILL_FOK
        return FILL_RETURN

    async def _place(self, req: OrderRequest, ref: str) -> OrderAck:
        spec = self._specs[req.instrument.key]
        broker_name = spec.tokens["mt5"]
        info = await self._bridge.call("symbol_info", symbol=broker_name)
        if not info:
            raise TransientError("symbol info unavailable")
        lots = req.quantity / self._contract[broker_name]
        buy = req.side is Side.BUY
        request: dict[str, Any] = {
            "symbol": broker_name,
            "volume": format(lots, "f"),
            "magic": self._magic,
            "comment": ref,
            "deviation": self._deviation,
        }
        tick = await self._bridge.call("symbol_info_tick", symbol=broker_name)
        market_price = to_decimal(tick["ask"] if buy else tick["bid"]) if tick else None
        cap = req.limit_price if req.order_type is OrderType.LIMIT else None
        crossed = (
            cap is not None
            and market_price is not None
            and (cap >= market_price if buy else cap <= market_price)
        )
        as_deal = req.order_type is OrderType.MARKET or crossed
        if as_deal:
            # MT5 refuses a limit order that is not passive, so a marketable limit becomes a market deal whose
            # deviation allowance stops exactly at the limit price (slippage can never go past it).
            if market_price is None:
                raise TransientError("no tick for the symbol: not sent")
            deviation = self._deviation
            if cap is not None:
                points = ((cap - market_price) if buy else (market_price - cap)) // to_decimal(
                    info["point"]
                )
                deviation = max(0, int(points))
            tif = req.time_in_force if req.time_in_force is TimeInForce.FOK else TimeInForce.IOC
            request.update(
                action=ACTION_DEAL,
                type=T_BUY if buy else T_SELL,
                price=self._px(info, market_price),
                deviation=deviation,
                type_filling=self._filling(info, tif),
                type_time=TIME_GTC,
            )
        else:
            code = {
                OrderType.LIMIT: (T_BUY_LIMIT, T_SELL_LIMIT),
                OrderType.STOP: (T_BUY_STOP, T_SELL_STOP),
                OrderType.STOP_LIMIT: (T_BUY_STOP_LIMIT, T_SELL_STOP_LIMIT),
            }[req.order_type][0 if buy else 1]
            request.update(
                action=ACTION_PENDING,
                type=code,
                type_filling=FILL_RETURN,
                type_time=TIME_DAY if req.time_in_force is TimeInForce.DAY else TIME_GTC,
            )
            if req.order_type is OrderType.LIMIT and req.limit_price is not None:
                request["price"] = self._px(info, req.limit_price)
            elif req.order_type is OrderType.STOP and req.stop_price is not None:
                request["price"] = self._px(info, req.stop_price)
            elif (
                req.order_type is OrderType.STOP_LIMIT
                and req.stop_price is not None
                and req.limit_price is not None
            ):
                request["price"], request["stoplimit"] = (
                    self._px(info, req.stop_price),
                    self._px(info, req.limit_price),
                )
        res = await self._send(request)
        code_ = int(res["retcode"])
        order_ticket = res.get("order")
        if not (order_ticket or res.get("deal")):
            raise AmbiguousError("MT5 answered without an order ticket: the order may exist")
        return OrderAck(
            client_order_id=req.client_order_id,
            broker_order_id=str(order_ticket or res.get("deal")),
            status=OrderStatus.FILLED
            if code_ == RET_DONE and as_deal
            else OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _send(self, request: dict[str, Any]) -> dict[str, Any]:
        res = await self._bridge.call("order_send", request=request)
        if not isinstance(res, dict) or "retcode" not in res:
            raise AmbiguousError("MT5 order_send returned no result: the order may exist")
        code = int(res["retcode"])
        if code in (RET_DONE, RET_PLACED, RET_PARTIAL):
            return res
        text = str(res.get("comment") or "")
        if code in _AMBIGUOUS:
            raise AmbiguousError(
                f"MT5 retcode {code} ({text}): the request timed out, the order may exist"
            )
        if code in _NOT_SENT:
            raise TransientError(f"MT5 retcode {code} ({text}): not executed")
        if code in _THROTTLED:
            raise RateLimitError(f"MT5 retcode {code} ({text})", timedelta(seconds=1))
        raise OrderRejectedError(f"MT5 retcode {code}: {text}", str(code))

    async def _modify(self, broker_order_id: str, changes: OrderChanges) -> OrderAck:
        row = next(
            (
                r
                for r in await self._bridge.call("orders_get") or []
                if str(r["ticket"]) == broker_order_id
            ),
            None,
        )
        if row is None:
            raise OrderRejectedError("order is not pending", "404")
        request: dict[str, Any] = {
            "action": ACTION_MODIFY,
            "order": int(broker_order_id),
            "symbol": row["symbol"],
            "type_time": row.get("type_time", TIME_GTC),
            "type_filling": row.get("type_filling", FILL_RETURN),
            "price": str(row["price_open"]),
            "sl": str(row.get("sl", 0)),
            "tp": str(row.get("tp", 0)),
        }
        otype = int(row["type"])
        if otype in (T_BUY_STOP_LIMIT, T_SELL_STOP_LIMIT):
            request["stoplimit"] = (
                format(changes.limit_price, "f")
                if changes.limit_price is not None
                else str(row.get("price_stoplimit", 0))
            )
            if changes.stop_price is not None:
                request["price"] = format(changes.stop_price, "f")
        elif otype in (T_BUY_STOP, T_SELL_STOP):
            if changes.stop_price is not None:
                request["price"] = format(changes.stop_price, "f")
        elif changes.limit_price is not None:
            request["price"] = format(changes.limit_price, "f")
        if changes.quantity is not None:
            raise NotSupportedError(
                "MT5 cannot change a pending order's volume: cancel and re-place"
            )
        await self._send(request)
        return OrderAck(
            client_order_id="",
            broker_order_id=broker_order_id,
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _cancel(self, broker_order_id: str) -> None:
        await self._send({"action": ACTION_REMOVE, "order": int(broker_order_id)})

    async def _fills(self, since: datetime) -> list[Fill]:
        end = int(self._clock.now().timestamp()) + 3600
        deals = (
            await self._bridge.call(
                "history_deals_get", date_from=int(since.timestamp()), date_to=end
            )
            or []
        )
        out: list[Fill] = []
        for d in deals:
            if (
                int(d.get("type", -1)) not in (T_BUY, T_SELL)
                or int(d.get("magic", self._magic)) != self._magic
            ):
                continue  # balance operations and other robots' deals
            spec = self._by_broker.get(str(d["symbol"]))
            if spec is None:
                continue
            contract = self._contract.get(str(d["symbol"]), Decimal(1))
            out.append(
                Fill(
                    fill_id=str(d["ticket"]),
                    broker=self.name,
                    client_order_id=str(d["comment"]) if d.get("comment") else None,
                    broker_order_id=str(d["order"]),
                    instrument_key=spec.key,
                    side=Side.BUY if int(d["type"]) == T_BUY else Side.SELL,
                    quantity=to_decimal(d["volume"]) * contract,
                    price=to_decimal(d["price"]),
                    exchange_ts=datetime.fromtimestamp(int(d["time_msc"]) / 1000, UTC),
                    receive_ts=self._clock.now(),
                )
            )
        return out

    # ------------------------------------------------------------------ data
    async def _quotes(self, instruments: Sequence[Instrument]) -> list[Quote]:
        out, now = [], self._clock.now()
        for inst in instruments:
            spec = self._specs.get(inst.key)
            if spec is None:
                continue
            tick = await self._bridge.call("symbol_info_tick", symbol=spec.tokens["mt5"])
            if not tick or not tick.get("bid") or not tick.get("ask"):
                continue
            out.append(
                Quote(
                    instrument_key=spec.key,
                    bid=to_decimal(tick["bid"]),
                    ask=to_decimal(tick["ask"]),
                    last=to_decimal(tick["last"]) if tick.get("last") else None,
                    bid_size=None,
                    ask_size=None,
                    exchange_ts=datetime.fromtimestamp(int(tick["time_msc"]) / 1000, UTC)
                    if tick.get("time_msc")
                    else now,
                    receive_ts=now,
                )
            )
        return out

    async def _bars(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        code = _TF.get(tf)
        if code is None:
            raise AdapterError(f"MT5 rates do not offer {tf.value} bars here")
        rows = await self._bridge.call(
            "copy_rates_range",
            symbol=self._specs[inst.key].tokens["mt5"],
            timeframe=code,
            date_from=int(start.timestamp()),
            date_to=int(end.timestamp()),
        )
        now = self._clock.now()
        return [
            Bar(
                instrument_key=inst.key,
                timeframe=tf,
                open=to_decimal(r["open"]),
                high=to_decimal(r["high"]),
                low=to_decimal(r["low"]),
                close=to_decimal(r["close"]),
                volume=to_decimal(r.get("tick_volume") or 0),
                exchange_ts=datetime.fromtimestamp(int(r["time"]), UTC),
                receive_ts=now,
            )
            for r in rows or []
        ]
