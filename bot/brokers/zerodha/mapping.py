"""Translation between our models and Kite Connect's (docs: kite.trade/docs/connect/v3)."""

from __future__ import annotations

import csv
import io
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

from bot.brokers.base import BrokerOrder, NotSupportedError
from bot.brokers.zerodha.session import parse_kite_time
from bot.core.decimals import to_decimal
from bot.core.enums import (
    AssetClass,
    OptionType,
    OrderStatus,
    OrderType,
    ProductType,
    Side,
    TimeInForce,
)
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.ticks import TickTable

TAG_LENGTH = 20
BROKER = "zerodha"

# exchange MIC + asset class -> Kite exchange segment
_CASH = {"XNSE": "NSE", "XBOM": "BSE"}
_DERIV = {"XNSE": "NFO", "XBOM": "BFO"}
_CURRENCY = {"XNSE": "CDS", "XBOM": "BCD"}
_REVERSE_MIC = {
    "NSE": "XNSE",
    "NFO": "XNSE",
    "CDS": "XNSE",
    "BSE": "XBOM",
    "BFO": "XBOM",
    "BCD": "XBOM",
    "MCX": "XMCX",
}

_ORDER_TYPE = {
    OrderType.MARKET: "MARKET",
    OrderType.LIMIT: "LIMIT",
    OrderType.STOP: "SL-M",
    OrderType.STOP_LIMIT: "SL",
}
_ORDER_TYPE_BACK = {
    "MARKET": OrderType.MARKET,
    "LIMIT": OrderType.LIMIT,
    "SL-M": OrderType.STOP,
    "SL": OrderType.STOP_LIMIT,
}
_TIF = {TimeInForce.DAY: "DAY", TimeInForce.IOC: "IOC"}
_TIF_BACK = {"DAY": TimeInForce.DAY, "IOC": TimeInForce.IOC}
_PRODUCT = {ProductType.CNC: "CNC", ProductType.MIS: "MIS", ProductType.NRML: "NRML"}

# Kite statuses (docs): OPEN, COMPLETE, CANCELLED, REJECTED + interim states.
_INTERIM = {"PUT ORDER REQ RECEIVED", "VALIDATION PENDING", "OPEN PENDING"}
_WORKING = {
    "OPEN",
    "TRIGGER PENDING",
    "MODIFY VALIDATION PENDING",
    "MODIFY PENDING",
    "CANCEL PENDING",
    "AMO REQ RECEIVED",
}


def client_ref(client_order_id: str) -> str:
    """Kite's ``tag`` is alphanumeric, max 20 characters; a client order id is 28.

    ``<mode letter><last 19 ULID characters>``: the last 19 characters are 3 low-order time
    characters plus all 16 random characters (80 bits), so collisions are negligible.
    """
    ulid = client_order_id.split("-", 1)[-1]
    if not ulid.isalnum() or len(ulid) < TAG_LENGTH - 1:
        raise NotSupportedError(f"cannot derive a Kite tag from {client_order_id!r}")
    return client_order_id[0].upper() + ulid[-(TAG_LENGTH - 1) :]


def exchange_for(instrument: Instrument, currency_underlyings: frozenset[str]) -> str:
    mic = instrument.exchange
    if mic == "XMCX":
        return "MCX"
    if instrument.asset_class.is_derivative:
        if instrument.underlying and instrument.underlying in currency_underlyings:
            return _CURRENCY[mic]
        return _DERIV[mic]
    if mic not in _CASH:
        raise NotSupportedError(f"Zerodha does not trade on {mic}")
    return _CASH[mic]


def order_type_for(order_type: OrderType) -> str:
    if order_type not in _ORDER_TYPE:
        raise NotSupportedError(f"Kite has no {order_type.value} order type; the OMS emulates it")
    return _ORDER_TYPE[order_type]


def tif_for(tif: TimeInForce) -> str:
    if tif not in _TIF:
        raise NotSupportedError(f"Kite supports DAY and IOC validity only (not {tif.value})")
    return _TIF[tif]


def product_for(product: ProductType) -> str:
    if product not in _PRODUCT:
        raise NotSupportedError(
            f"product {product.value} does not exist on Zerodha (use CNC/MIS/NRML)"
        )
    return _PRODUCT[product]


def status_for(kite_status: str, filled: Decimal, quantity: Decimal) -> OrderStatus:
    status = kite_status.upper()
    if status == "COMPLETE":
        return OrderStatus.FILLED
    if status == "CANCELLED":
        return (
            OrderStatus.CANCELLED
        )  # a part-filled order that is cancelled keeps its filled quantity
    if status == "REJECTED":
        return OrderStatus.REJECTED
    if status in _INTERIM:
        return OrderStatus.SUBMITTING
    if status in _WORKING:
        return OrderStatus.PARTIALLY_FILLED if 0 < filled < quantity else OrderStatus.ACKNOWLEDGED
    return OrderStatus.UNKNOWN


def to_broker_order(row: dict[str, object]) -> BrokerOrder:
    qty = to_decimal(row["quantity"])
    filled = to_decimal(row.get("filled_quantity") or 0)
    avg = (
        to_decimal(row["average_price"]) if row.get("average_price") not in (None, 0, "0") else None
    )
    price = to_decimal(row["price"]) if row.get("price") not in (None, 0, "0") else None
    trigger = (
        to_decimal(row["trigger_price"]) if row.get("trigger_price") not in (None, 0, "0") else None
    )
    exchange = str(row["exchange"])
    tag = row.get("tag")
    stamp = str(row.get("exchange_timestamp") or row.get("order_timestamp"))
    rejected = str(row["status"]).upper() == "REJECTED"
    reason = str(row["status_message"]) if rejected and row.get("status_message") else None
    return BrokerOrder(
        client_order_id=None,  # the tag is shortened; the OMS joins on client_ref
        client_ref=str(tag) if tag else None,
        broker_order_id=str(row["order_id"]),
        status=status_for(str(row["status"]), filled, qty),
        instrument_key=f"{_REVERSE_MIC.get(exchange, exchange)}:{row['tradingsymbol']}",
        side=Side(str(row["transaction_type"]).upper()),
        order_type=_ORDER_TYPE_BACK.get(str(row["order_type"]), OrderType.MARKET),
        quantity=qty,
        filled_quantity=filled,
        avg_fill_price=avg,
        limit_price=price,
        stop_price=trigger,
        time_in_force=_TIF_BACK.get(str(row.get("validity", "DAY"))),
        reject_reason=reason,
        updated_at=parse_kite_time(stamp),
        raw_status=str(row["status"]),
    )


def parse_instruments(csv_text: str, as_of: date) -> list[InstrumentSpec]:
    """Parse the ``/instruments`` dump: lot sizes, ticks and expiries come from here."""
    specs: list[InstrumentSpec] = []
    for row in csv.DictReader(io.StringIO(csv_text)):
        spec = _spec_from_row(row, as_of)
        if spec is not None:
            specs.append(spec)
    return specs


def _spec_from_row(row: dict[str, str], as_of: date) -> InstrumentSpec | None:
    exchange = row.get("exchange", "")
    itype = row.get("instrument_type", "")
    mic = _REVERSE_MIC.get(exchange)
    if mic is None or not row.get("tradingsymbol"):
        return None
    tick = row.get("tick_size", "")
    try:
        tick_table = TickTable.flat(tick) if tick and Decimal(tick) > 0 else None
        lot = to_decimal(row.get("lot_size") or "1")
    except (ValueError, InvalidOperation):
        return None
    if lot <= 0:
        return None
    common: dict[str, object] = {
        "name": row.get("name") or None,
        "lot_size": lot,
        "tick_table": tick_table,
        "tokens": {BROKER: row.get("instrument_token", "")},
        "as_of": as_of,
        "source": BROKER,
        "allows_short": True,
    }
    symbol = row["tradingsymbol"]
    expiry = date.fromisoformat(row["expiry"]) if row.get("expiry") else None
    segment = row.get("segment", "")
    underlying = row.get("name") or None
    if itype == "EQ" and exchange in ("NSE", "BSE") and not segment.startswith("INDICES"):
        inst = Instrument(
            symbol=symbol, exchange=mic, asset_class=AssetClass.EQUITY, currency="INR"
        )
    elif itype == "FUT" and expiry is not None:
        inst = Instrument(
            symbol=symbol,
            exchange=mic,
            asset_class=AssetClass.FUTURE,
            currency="INR",
            underlying=underlying,
            expiry=expiry,
        )
    elif itype in ("CE", "PE") and expiry is not None and row.get("strike"):
        inst = Instrument(
            symbol=symbol,
            exchange=mic,
            asset_class=AssetClass.OPTION,
            currency="INR",
            underlying=underlying,
            expiry=expiry,
            strike=to_decimal(row["strike"]),
            option_type=OptionType.CALL if itype == "CE" else OptionType.PUT,
        )
    else:
        return None
    return InstrumentSpec(instrument=inst, **common)  # type: ignore[arg-type]


def candle_bar_fields(
    candle: list[object],
) -> tuple[datetime, Decimal, Decimal, Decimal, Decimal, Decimal]:
    stamp = parse_kite_time(str(candle[0]))
    o, h, lo, c, v = (to_decimal(x) for x in candle[1:6])
    return stamp.astimezone(UTC), o, h, lo, c, v
