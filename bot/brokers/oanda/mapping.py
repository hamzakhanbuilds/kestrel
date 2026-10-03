"""Translation between our models and OANDA's v20 REST API (developer.oanda.com/rest-live-v20)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from bot.brokers.base import BrokerOrder, NotSupportedError
from bot.brokers.timeparse import utc_from
from bot.core.currency import is_known_currency
from bot.core.decimals import ZERO, to_decimal
from bot.core.enums import AssetClass, OrderStatus, OrderType, Side, Timeframe, TimeInForce
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.ticks import TickTable

__all__ = [
    "BROKER",
    "GRANULARITY",
    "instrument_key",
    "oanda_name",
    "parse_time",
    "qty_text",
    "spec_from_instrument",
    "symbol_of",
    "tif_for",
    "to_broker_order",
]

BROKER = "oanda"
# CandlestickGranularity values from the v20 primitives page.
GRANULARITY = {
    Timeframe.M1: "M1",
    Timeframe.M5: "M5",
    Timeframe.M15: "M15",
    Timeframe.M30: "M30",
    Timeframe.H1: "H1",
    Timeframe.H4: "H4",
    Timeframe.D1: "D",
    Timeframe.W1: "W",
    Timeframe.MN1: "M",
}
_TIF = {
    TimeInForce.DAY: "GFD",
    TimeInForce.GTC: "GTC",
    TimeInForce.IOC: "IOC",
    TimeInForce.FOK: "FOK",
}


def oanda_name(symbol: str) -> str:
    """``EUR/USD`` -> ``EUR_USD``."""
    return symbol.replace("/", "_")


def symbol_of(name: str) -> str:
    return name.replace("_", "/")


def instrument_key(name: str) -> str:
    return f"FOREX:{symbol_of(name)}"


def parse_time(text: str) -> datetime:
    """RFC3339 with up to 9 fractional digits (Python takes 6).  Requested with
    ``Accept-Datetime-Format: RFC3339`` so the format is explicit, not the account default."""
    text = text.strip().replace("Z", "+00:00")
    if "." in text:
        head, _, rest = text.partition(".")
        digits = ""
        for ch in rest:
            if not ch.isdigit():
                break
            digits += ch
        text = f"{head}.{digits[:6].ljust(6, '0')}{rest[len(digits) :]}"
    return utc_from(datetime.fromisoformat(text))


def qty_text(quantity: Decimal) -> str:
    return format(quantity.normalize(), "f")


def tif_for(order_type: OrderType, tif: TimeInForce) -> str:
    """Market orders must be FOK or IOC; DAY on a resting order is GFD (good for the OANDA day)."""
    if order_type is OrderType.MARKET:
        return "IOC" if tif is TimeInForce.IOC else "FOK"
    if tif not in _TIF:
        raise NotSupportedError(f"OANDA time-in-force {tif.value} is not mapped")
    return _TIF[tif]


def spec_from_instrument(row: dict[str, Any], as_of: Any) -> InstrumentSpec | None:
    """Currency pairs only.  CFDs and metals have no rule pack here and are skipped."""
    if row.get("type") != "CURRENCY":
        return None
    name = str(row["name"])
    base, _, quote = name.partition("_")
    if not is_known_currency(base) or not is_known_currency(quote):
        return None
    try:
        tick = Decimal(1).scaleb(-int(row["displayPrecision"]))
        step = Decimal(1).scaleb(-int(row.get("tradeUnitsPrecision", 0)))
        minimum = to_decimal(row.get("minimumTradeSize") or step)
        maximum = to_decimal(row["maximumOrderUnits"]) if row.get("maximumOrderUnits") else None
    except (KeyError, ValueError, ArithmeticError):
        return None
    inst = Instrument(
        symbol=symbol_of(name), exchange="FOREX", asset_class=AssetClass.FX, currency=quote
    )
    return InstrumentSpec(
        instrument=inst,
        name=f"{base}/{quote}",
        tokens={BROKER: name},
        lot_size=step,
        qty_step=step,
        min_quantity=max(minimum, step),
        freeze_quantity=maximum if maximum and maximum >= step else None,
        tick_table=TickTable.flat(tick),
        allows_fractional=step < 1,
        allows_short=True,
        as_of=as_of,
        source=BROKER,
    )


_STATE = {
    "PENDING": OrderStatus.ACKNOWLEDGED,
    "TRIGGERED": OrderStatus.ACKNOWLEDGED,
    "FILLED": OrderStatus.FILLED,
    "CANCELLED": OrderStatus.CANCELLED,
}
_TYPE = {
    "MARKET": OrderType.MARKET,
    "LIMIT": OrderType.LIMIT,
    "STOP": OrderType.STOP,
    "MARKET_IF_TOUCHED": OrderType.STOP,
}
_TIF_BACK = {"GFD": TimeInForce.DAY, "GTC": TimeInForce.GTC, "IOC": TimeInForce.IOC,
             "FOK": TimeInForce.FOK}  # fmt: skip


def to_broker_order(
    row: dict[str, Any], *, filled: Decimal | None = None, avg_price: Decimal | None = None
) -> BrokerOrder:
    """``filled``/``avg_price`` come from the filling transaction when the caller fetched it."""
    units = to_decimal(row["units"])
    quantity = abs(units)
    state = str(row.get("state"))
    status = _STATE.get(state, OrderStatus.UNKNOWN)
    done = quantity if status is OrderStatus.FILLED and filled is None else (filled or ZERO)
    if status is OrderStatus.CANCELLED and done > 0:
        status = OrderStatus.CANCELLED  # partially filled, then cancelled: filled stays recorded
    ext = row.get("clientExtensions") or {}
    cid = ext.get("id")
    otype = _TYPE.get(str(row.get("type")), OrderType.LIMIT)
    price = to_decimal(row["price"]) if row.get("price") else None
    when = row.get("cancelledTime") or row.get("filledTime") or row.get("createTime")
    return BrokerOrder(
        client_order_id=str(cid) if cid else None,
        client_ref=str(cid) if cid else None,
        broker_order_id=str(row["id"]),
        status=status,
        instrument_key=instrument_key(str(row["instrument"])),
        side=Side.BUY if units > 0 else Side.SELL,
        order_type=otype,
        quantity=quantity,
        filled_quantity=min(done, quantity),
        avg_fill_price=avg_price,
        limit_price=price if otype is OrderType.LIMIT else None,
        stop_price=price if otype is OrderType.STOP else None,
        time_in_force=_TIF_BACK.get(str(row.get("timeInForce"))),
        updated_at=parse_time(str(when)),
        raw_status=state,
    )
