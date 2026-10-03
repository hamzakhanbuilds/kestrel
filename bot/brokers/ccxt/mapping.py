"""Mapping between CCXT's unified structures and ours.

The exchange is configured with ``exchange.number = str`` so CCXT hands numbers back as decimal
text; everything here parses that text with ``to_decimal`` and never touches a float.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from bot.brokers.base import BrokerOrder
from bot.core.currency import is_known_currency
from bot.core.decimals import ZERO, to_decimal
from bot.core.enums import AssetClass, OrderStatus, OrderType, Side, Timeframe, TimeInForce
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.ticks import TickTable

__all__ = [
    "TIMEFRAMES",
    "dec",
    "instrument_key",
    "qty_text",
    "spec_from_market",
    "tif_param",
    "to_broker_order",
]

BROKER = "ccxt"
TIMEFRAMES = {
    Timeframe.M1: "1m",
    Timeframe.M5: "5m",
    Timeframe.M15: "15m",
    Timeframe.M30: "30m",
    Timeframe.H1: "1h",
    Timeframe.H4: "4h",
    Timeframe.D1: "1d",
    Timeframe.W1: "1w",
}
# CCXT precision modes (ccxt.base.decimal_to_precision): 2 = DECIMAL_PLACES, 3 = SIGNIFICANT_DIGITS,
# 4 = TICK_SIZE.
DECIMAL_PLACES, SIGNIFICANT_DIGITS, TICK_SIZE = 2, 3, 4


def dec(value: Any) -> Decimal | None:
    """Exact Decimal from CCXT's text/number, or ``None`` for missing/unparseable."""
    if value is None or value == "":
        return None
    try:
        return to_decimal(str(value))
    except (ValueError, InvalidOperation, ArithmeticError):
        return None


def qty_text(quantity: Decimal) -> str:
    return format(quantity.normalize(), "f")


def instrument_key(symbol: str) -> str:
    return f"CRYPTO:{symbol}"


def _increment(value: Any, mode: int) -> Decimal | None:
    """A price/amount increment from a market's ``precision`` entry."""
    number = dec(value)
    if number is None or number <= 0:
        return None
    if mode == TICK_SIZE:
        return number
    if mode == DECIMAL_PLACES:
        return Decimal(1).scaleb(-int(number))
    return None  # SIGNIFICANT_DIGITS cannot be expressed as a fixed increment: fail closed


def spec_from_market(market: dict[str, Any], mode: int, as_of: Any) -> InstrumentSpec | None:
    """Spot markets only; anything we cannot describe exactly is skipped, never guessed."""
    if not market.get("spot") or market.get("active") is False:
        return None
    quote = str(market.get("quote") or "").upper()
    symbol = str(market.get("symbol") or "")
    if not symbol or not is_known_currency(quote):
        return None
    precision = market.get("precision") or {}
    tick = _increment(precision.get("price"), mode)
    step = _increment(precision.get("amount"), mode)
    if tick is None or step is None:
        return None
    minimum = dec(((market.get("limits") or {}).get("amount") or {}).get("min"))
    inst = Instrument(
        symbol=symbol, exchange="CRYPTO", asset_class=AssetClass.CRYPTO, currency=quote
    )
    return InstrumentSpec(
        instrument=inst,
        name=f"{market.get('base', '')}/{quote}",
        tokens={BROKER: str(market.get("id", symbol))},
        lot_size=step,
        qty_step=step,
        min_quantity=max(minimum, step) if minimum else step,
        tick_table=TickTable.flat(tick),
        allows_fractional=True,
        allows_short=False,
        is_tradable=True,
        as_of=as_of,
        source=BROKER,
    )


def tif_param(tif: TimeInForce) -> str:
    """CCXT ``timeInForce``.  Crypto venues have no trading day: DAY is sent as GTC and the OMS owns
    the deadline (it cancels at its own time).  GTD is not offered."""
    if tif in (TimeInForce.DAY, TimeInForce.GTC):
        return "GTC"
    if tif in (TimeInForce.IOC, TimeInForce.FOK):
        return tif.value
    raise ValueError(f"time in force {tif.value} is not supported on crypto venues")


def _status(row: dict[str, Any], filled: Decimal, amount: Decimal | None) -> OrderStatus:
    raw = str(row.get("status") or "").lower()
    if raw == "open":
        return OrderStatus.PARTIALLY_FILLED if filled > 0 else OrderStatus.ACKNOWLEDGED
    if raw == "closed":
        return OrderStatus.FILLED if filled > 0 or amount is None else OrderStatus.CANCELLED
    if raw in ("canceled", "cancelled"):
        return OrderStatus.CANCELLED
    if raw == "expired":
        return OrderStatus.EXPIRED
    if raw == "rejected":
        return OrderStatus.REJECTED
    return OrderStatus.UNKNOWN


_TYPES = {
    "market": OrderType.MARKET,
    "limit": OrderType.LIMIT,
    "stop": OrderType.STOP,
    "stop_market": OrderType.STOP,
    "stop_loss": OrderType.STOP,
    "stop_limit": OrderType.STOP_LIMIT,
    "stop_loss_limit": OrderType.STOP_LIMIT,
}
_TIFS = {"GTC": TimeInForce.GTC, "IOC": TimeInForce.IOC, "FOK": TimeInForce.FOK}


def to_broker_order(row: dict[str, Any], *, now: datetime) -> BrokerOrder:
    amount = dec(row.get("amount"))
    filled = dec(row.get("filled")) or ZERO
    if amount is None or amount <= 0:
        raise ValueError(f"order {row.get('id')} has no usable amount")
    ref = row.get("clientOrderId") or None
    ts = row.get("lastUpdateTimestamp") or row.get("timestamp")
    updated = datetime.fromtimestamp(int(ts) / 1000, UTC) if ts else now
    trigger = dec(row.get("triggerPrice") or row.get("stopPrice"))
    otype = _TYPES.get(str(row.get("type") or "").lower(), OrderType.LIMIT)
    if trigger is not None and otype is OrderType.LIMIT:
        otype = OrderType.STOP_LIMIT
    return BrokerOrder(
        client_order_id=str(ref) if ref else None,
        client_ref=str(ref) if ref else None,
        broker_order_id=str(row["id"]),
        status=_status(row, filled, amount),
        instrument_key=instrument_key(str(row["symbol"])),
        side=Side.BUY if str(row.get("side")).lower() == "buy" else Side.SELL,
        order_type=otype,
        quantity=amount,
        filled_quantity=min(filled, amount),
        avg_fill_price=dec(row.get("average")) or (dec(row.get("price")) if filled > 0 else None),
        limit_price=dec(row.get("price"))
        if otype in (OrderType.LIMIT, OrderType.STOP_LIMIT)
        else None,
        stop_price=trigger,
        time_in_force=_TIFS.get(str(row.get("timeInForce") or "").upper()),
        updated_at=updated,
        raw_status=str(row.get("status")),
    )
