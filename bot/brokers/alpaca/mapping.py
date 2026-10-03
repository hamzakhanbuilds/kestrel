"""Translation between our models and Alpaca's Trading API v2 (docs.alpaca.markets)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from bot.brokers.base import BrokerOrder, NotSupportedError
from bot.brokers.timeparse import utc_from
from bot.core.decimals import to_decimal
from bot.core.enums import (
    AssetClass,
    OrderStatus,
    OrderType,
    Side,
    Timeframe,
    TimeInForce,
)
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.ticks import TickTable

BROKER = "alpaca"

_EXCHANGE_MIC = {
    "NASDAQ": "XNAS",
    "NYSE": "XNYS",
    "ARCA": "ARCX",
    "AMEX": "XASE",
    "BATS": "BATS",
    "CRYPTO": "CRYPTO",
}
_ORDER_TYPE = {
    OrderType.MARKET: "market",
    OrderType.LIMIT: "limit",
    OrderType.STOP: "stop",
    OrderType.STOP_LIMIT: "stop_limit",
    OrderType.TRAILING_STOP: "trailing_stop",
}
_ORDER_TYPE_BACK = {v: k for k, v in _ORDER_TYPE.items()}
_TIF = {
    TimeInForce.DAY: "day",
    TimeInForce.GTC: "gtc",
    TimeInForce.IOC: "ioc",
    TimeInForce.FOK: "fok",
}
_TIF_BACK = {v: k for k, v in _TIF.items()}
TIMEFRAMES = {
    Timeframe.M1: "1Min",
    Timeframe.M5: "5Min",
    Timeframe.M15: "15Min",
    Timeframe.M30: "30Min",
    Timeframe.H1: "1Hour",
    Timeframe.H4: "4Hour",
    Timeframe.D1: "1Day",
    Timeframe.W1: "1Week",
    Timeframe.MN1: "1Month",
}

# Alpaca status -> ours (docs list: new, partially_filled, filled, done_for_day, canceled, expired,
# replaced, pending_cancel, pending_replace, accepted, pending_new, accepted_for_bidding, stopped,
# rejected, suspended, calculated, held)
_STATUS = {
    "new": OrderStatus.ACKNOWLEDGED,
    "partially_filled": OrderStatus.PARTIALLY_FILLED,
    "filled": OrderStatus.FILLED,
    "done_for_day": OrderStatus.CANCELLED,
    "canceled": OrderStatus.CANCELLED,
    "replaced": OrderStatus.CANCELLED,  # superseded by ``replaced_by``; callers follow the chain
    "expired": OrderStatus.EXPIRED,
    "rejected": OrderStatus.REJECTED,
    "accepted": OrderStatus.SUBMITTING,
    "pending_new": OrderStatus.SUBMITTING,
    "accepted_for_bidding": OrderStatus.SUBMITTING,
    "held": OrderStatus.SUBMITTING,
    "calculated": OrderStatus.SUBMITTING,
    "stopped": OrderStatus.ACKNOWLEDGED,
    "suspended": OrderStatus.UNKNOWN,
}


def parse_time(text: str) -> datetime:
    """ISO-8601 with ``Z``; Alpaca sends up to 9 fractional digits, Python takes 6."""
    text = text.strip().replace("Z", "+00:00")
    if "." in text:
        head, _, rest = text.partition(".")
        digits = ""
        for ch in rest:  # only the *leading* digits are the fraction; the rest is the zone offset
            if not ch.isdigit():
                break
            digits += ch
        zone = rest[len(digits) :]
        text = f"{head}.{digits[:6].ljust(6, '0')}{zone}"
    return utc_from(datetime.fromisoformat(text))


def order_type_for(order_type: OrderType) -> str:
    return _ORDER_TYPE[order_type]


def tif_for(tif: TimeInForce, *, crypto: bool) -> str:
    if tif not in _TIF:
        raise NotSupportedError(f"Alpaca has no {tif.value} time-in-force")
    if crypto and tif not in (TimeInForce.GTC, TimeInForce.IOC):
        raise NotSupportedError("crypto orders support GTC and IOC only")
    return _TIF[tif]


def qty_text(quantity: Decimal) -> str:
    return format(quantity.normalize(), "f")


def status_for(row: dict[str, Any]) -> OrderStatus:
    status = _STATUS.get(str(row["status"]), OrderStatus.UNKNOWN)
    filled = to_decimal(row.get("filled_qty") or 0)
    if status is OrderStatus.ACKNOWLEDGED and filled > 0:
        return OrderStatus.PARTIALLY_FILLED
    if str(row["status"]) in ("pending_cancel", "pending_replace"):
        return OrderStatus.PARTIALLY_FILLED if filled > 0 else OrderStatus.ACKNOWLEDGED
    return status


def instrument_key(row: dict[str, Any]) -> str:
    """``EXCHANGE:SYMBOL`` for an order/position/asset row.  Crypto symbols are normalised to the
    asset-list form (``BTC/USD``): positions report ``BTCUSD`` without the slash."""
    symbol = str(row["symbol"])
    asset_class = str(row.get("asset_class") or row.get("class") or "")
    if asset_class == "crypto" or "/" in symbol:
        if "/" not in symbol and symbol.endswith("USD"):
            symbol = f"{symbol[:-3]}/USD"
        return f"CRYPTO:{symbol}"
    exchange = _EXCHANGE_MIC.get(str(row.get("exchange", "")).upper(), "XNYS")
    return f"{exchange}:{symbol}"


def to_broker_order(
    row: dict[str, Any], *, client_ref: str | None = None, key: str | None = None
) -> BrokerOrder:
    qty = to_decimal(row["qty"]) if row.get("qty") else Decimal(0)
    filled = to_decimal(row.get("filled_qty") or 0)
    avg = to_decimal(row["filled_avg_price"]) if row.get("filled_avg_price") else None
    status = status_for(row)
    stamp = row.get("updated_at") or row.get("submitted_at") or row.get("created_at")
    return BrokerOrder(
        client_order_id=None,
        client_ref=client_ref
        or (str(row["client_order_id"]) if row.get("client_order_id") else None),
        broker_order_id=str(row["id"]),
        status=status,
        instrument_key=key or instrument_key(row),
        side=Side(str(row["side"]).upper()),
        order_type=_ORDER_TYPE_BACK.get(str(row["type"]), OrderType.MARKET),
        quantity=qty if qty > 0 else max(filled, Decimal("1E-9")),
        filled_quantity=filled,
        avg_fill_price=avg,
        limit_price=to_decimal(row["limit_price"]) if row.get("limit_price") else None,
        stop_price=to_decimal(row["stop_price"]) if row.get("stop_price") else None,
        time_in_force=_TIF_BACK.get(str(row.get("time_in_force", ""))),
        reject_reason=None,
        updated_at=parse_time(str(stamp)),
        raw_status=str(row["status"]),
    )


def spec_from_asset(row: dict[str, Any], as_of: Any) -> InstrumentSpec | None:
    if row.get("status") != "active" or not row.get("tradable"):
        return None
    cls = str(row.get("class") or row.get("asset_class") or "")
    symbol = str(row["symbol"])
    mic = _EXCHANGE_MIC.get(str(row.get("exchange", "")).upper())
    if mic is None:
        return None
    fractional = bool(row.get("fractionable"))
    shortable = bool(row.get("shortable")) and bool(row.get("easy_to_borrow", True))
    tokens = {BROKER: str(row.get("id", symbol))}
    if cls == "us_equity":
        inst = Instrument(
            symbol=symbol, exchange=mic, asset_class=AssetClass.EQUITY, currency="USD"
        )
        step = Decimal("0.000000001") if fractional else Decimal(1)
        return InstrumentSpec(
            instrument=inst,
            name=row.get("name"),
            tokens=tokens,
            lot_size=Decimal(1),
            qty_step=step if fractional else None,
            allows_fractional=fractional,
            allows_short=shortable,
            as_of=as_of,
            source=BROKER,
        )
    if cls == "crypto":
        inst = Instrument(
            symbol=symbol, exchange="CRYPTO", asset_class=AssetClass.CRYPTO, currency="USD"
        )
        step = to_decimal(row.get("min_trade_increment") or "0.000000001")
        tick = to_decimal(row.get("price_increment") or "0.01")
        return InstrumentSpec(
            instrument=inst,
            name=row.get("name"),
            tokens=tokens,
            lot_size=step,
            qty_step=step,
            min_quantity=to_decimal(row.get("min_order_size") or step),
            tick_table=TickTable.flat(tick),
            allows_fractional=True,
            allows_short=False,
            as_of=as_of,
            source=BROKER,
        )
    return None
