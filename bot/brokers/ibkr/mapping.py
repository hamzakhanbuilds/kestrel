"""Translation between our models and ib_async objects.

ib_async returns prices as Python floats (IB's wire format is double).  This is the one place where
floats enter the system: :func:`dec` converts through ``repr`` (shortest round-trip form, so 189.35
becomes exactly ``Decimal("189.35")``) and maps IB's "unset" markers (NaN, -1, 1.797e308) to None.
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from ib_async import Contract, Crypto, Forex, Future, Option, Stock

from bot.brokers.base import NotSupportedError
from bot.brokers.wire import wire_number
from bot.core.enums import (
    AssetClass,
    OptionType,
    OrderStatus,
    OrderType,
    Side,
    Timeframe,
    TimeInForce,
)
from bot.core.instruments import Instrument
from bot.core.ticks import TickBand, TickTable

BROKER = "ibkr"
_UNSET = 1.7976931348623157e308

# MIC <-> IB primary exchange.  Packs only exist for the MICs below, so unknown venues fail closed.
_MIC_TO_IB = {
    "XNAS": "NASDAQ",
    "XNYS": "NYSE",
    "ARCX": "ARCA",
    "XASE": "AMEX",
    "BATS": "BATS",
    "XLON": "LSE",
    "XETR": "IBIS",
    "XPAR": "SBF",
    "XTKS": "TSEJ",
    "XHKG": "SEHK",
    "XASX": "ASX",
    "XTSE": "TSE",
    "XSES": "SGX",
    "XNSE": "NSE",
    "XBOM": "BSE",
}
_IB_TO_MIC = {v: k for k, v in _MIC_TO_IB.items()} | {
    "ISLAND": "XNAS",
    "GLOBEX": "XCME",
    "CME": "XCME",
}  # SMART is a router, never an identity
_FUT_EXCHANGE = {"XCME": "CME", "XNSE": "NSE", "XHKG": "HKFE"}
_BAR_SIZE = {
    Timeframe.S1: "1 secs",
    Timeframe.M1: "1 min",
    Timeframe.M5: "5 mins",
    Timeframe.M15: "15 mins",
    Timeframe.M30: "30 mins",
    Timeframe.H1: "1 hour",
    Timeframe.H4: "4 hours",
    Timeframe.D1: "1 day",
    Timeframe.W1: "1 week",
    Timeframe.MN1: "1 month",
}
# Conservative request spans per bar size (IB caps the duration per bar size; verify on paper).
SPAN_DAYS = {
    Timeframe.S1: 0,
    Timeframe.M1: 1,
    Timeframe.M5: 7,
    Timeframe.M15: 14,
    Timeframe.M30: 30,
    Timeframe.H1: 30,
    Timeframe.H4: 90,
    Timeframe.D1: 365,
    Timeframe.W1: 365,
    Timeframe.MN1: 365,
}

_STATUS = {
    "PendingSubmit": OrderStatus.SUBMITTING,
    "ApiPending": OrderStatus.SUBMITTING,
    "PreSubmitted": OrderStatus.ACKNOWLEDGED,
    "Submitted": OrderStatus.ACKNOWLEDGED,
    "PendingCancel": OrderStatus.ACKNOWLEDGED,
    "ApiUpdate": OrderStatus.ACKNOWLEDGED,
    "Cancelled": OrderStatus.CANCELLED,
    "ApiCancelled": OrderStatus.CANCELLED,
    "Filled": OrderStatus.FILLED,
    "Inactive": OrderStatus.REJECTED,
    "ValidationError": OrderStatus.REJECTED,
}
_ORDER_TYPE = {
    OrderType.MARKET: "MKT",
    OrderType.LIMIT: "LMT",
    OrderType.STOP: "STP",
    OrderType.STOP_LIMIT: "STP LMT",
    OrderType.TRAILING_STOP: "TRAIL",
}
_ORDER_TYPE_BACK = {v: k for k, v in _ORDER_TYPE.items()}
_TIF = {
    TimeInForce.DAY: "DAY",
    TimeInForce.GTC: "GTC",
    TimeInForce.IOC: "IOC",
    TimeInForce.FOK: "FOK",
}
_TIF_BACK = {v: k for k, v in _TIF.items()}


def dec(value: Any) -> Decimal | None:
    """float/int/str from IB -> exact Decimal; ``None`` for unset/invalid markers."""
    if value is None:
        return None
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value) or value in (_UNSET, -1.0):
            return None
        return Decimal(repr(value))
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    return Decimal(str(value))


def status_for(status: str, filled: Decimal, remaining: Decimal) -> OrderStatus:
    mapped = _STATUS.get(status, OrderStatus.UNKNOWN)
    if mapped is OrderStatus.ACKNOWLEDGED and filled > 0 and remaining > 0:
        return OrderStatus.PARTIALLY_FILLED
    return mapped


def order_type_for(order_type: OrderType) -> str:
    return _ORDER_TYPE[order_type]


def order_type_back(ib_type: str) -> OrderType:
    return _ORDER_TYPE_BACK.get(ib_type, OrderType.MARKET)


def tif_for(tif: TimeInForce) -> str:
    if tif not in _TIF:
        raise NotSupportedError(
            f"IBKR time-in-force {tif.value} is not mapped (GTD needs goodTillDate)"
        )
    return _TIF[tif]


def tif_back(ib_tif: str) -> TimeInForce | None:
    return _TIF_BACK.get(ib_tif)


def bar_size(tf: Timeframe) -> str:
    return _BAR_SIZE[tf]


def contract_for(inst: Instrument, multiplier: Decimal = Decimal(1)) -> Contract:
    """Our instrument -> an unqualified IB contract (qualify before use to get the conId)."""
    ac = inst.asset_class
    if ac in (AssetClass.EQUITY, AssetClass.ETF):
        primary = _MIC_TO_IB.get(inst.exchange)
        if primary is None:
            raise NotSupportedError(f"no IBKR primary exchange known for {inst.exchange}")
        return Stock(inst.symbol, "SMART", inst.currency, primaryExchange=primary)
    if ac is AssetClass.FUTURE:
        assert inst.expiry is not None
        return Future(
            inst.underlying or inst.symbol,
            inst.expiry.strftime("%Y%m%d"),
            _FUT_EXCHANGE.get(inst.exchange, "SMART"),
            multiplier=format(multiplier, "f"),
            currency=inst.currency,
        )
    if ac is AssetClass.OPTION:
        assert inst.expiry is not None and inst.strike is not None and inst.option_type is not None
        return Option(
            inst.underlying or inst.symbol,
            inst.expiry.strftime("%Y%m%d"),
            wire_number(inst.strike),
            "C" if inst.option_type is OptionType.CALL else "P",
            "SMART",
            format(multiplier, "f"),
            inst.currency,
        )
    if ac is AssetClass.FX:
        return Forex(inst.symbol.replace("/", ""))
    if ac is AssetClass.CRYPTO:
        return Crypto(inst.symbol.split("/")[0], "PAXOS", inst.currency)
    raise NotSupportedError(f"IBKR mapping for {ac.value} is not implemented")


def mic_for(contract: Contract) -> str | None:
    return _IB_TO_MIC.get(contract.primaryExchange or "") or _IB_TO_MIC.get(contract.exchange or "")


def instrument_for(contract: Contract) -> Instrument:
    """IB contract -> our Instrument.  Raises ``NotSupportedError`` for venues without a rule pack
    (we never guess an identity)."""
    sec = contract.secType
    mic = mic_for(contract)
    if sec == "STK":
        if mic is None:
            raise NotSupportedError(
                f"unknown IB exchange {contract.primaryExchange or contract.exchange!r}"
            )
        return Instrument(
            symbol=contract.symbol,
            exchange=mic,
            asset_class=AssetClass.EQUITY,
            currency=contract.currency,
        )
    if sec in ("FUT", "OPT"):
        mic = mic or _IB_TO_MIC.get(contract.exchange or "")
        if mic is None:
            raise NotSupportedError(f"unknown IB exchange {contract.exchange!r}")
        raw = contract.lastTradeDateOrContractMonth
        expiry = datetime.strptime(raw[:8], "%Y%m%d").date() if len(raw) >= 8 else None  # noqa: DTZ007
        symbol = contract.localSymbol or contract.symbol
        if sec == "FUT":
            return Instrument(
                symbol=symbol,
                exchange=mic,
                asset_class=AssetClass.FUTURE,
                currency=contract.currency,
                underlying=contract.symbol,
                expiry=expiry,
            )
        return Instrument(
            symbol=symbol.replace(" ", ""),
            exchange=mic,
            asset_class=AssetClass.OPTION,
            currency=contract.currency,
            underlying=contract.symbol,
            expiry=expiry,
            strike=dec(contract.strike),
            option_type=OptionType.CALL if contract.right in ("C", "CALL") else OptionType.PUT,
        )
    if sec == "CASH":
        return Instrument(
            symbol=f"{contract.symbol}/{contract.currency}",
            exchange="FOREX",
            asset_class=AssetClass.FX,
            currency=contract.currency,
        )
    if sec == "CRYPTO":
        return Instrument(
            symbol=f"{contract.symbol}/{contract.currency}",
            exchange="CRYPTO",
            asset_class=AssetClass.CRYPTO,
            currency=contract.currency,
        )
    raise NotSupportedError(f"IB security type {sec!r} is not supported")


def tick_table_from_rule(
    increments: list[Any] | None, min_tick: Decimal | None
) -> TickTable | None:
    """Price-dependent ticks from an IB market rule; falls back to the flat ``minTick``."""
    if increments:
        pairs = sorted(
            ((dec(i.lowEdge), dec(i.increment)) for i in increments),
            key=lambda p: p[0] or Decimal(0),
        )
        try:
            return TickTable(
                bands=tuple(
                    TickBand(lower=lo, tick=inc) for lo, inc in pairs if lo is not None and inc
                )
            )
        except ValueError:
            pass  # boundaries not aligned to their ticks: use the flat tick rather than guess
    return TickTable.flat(min_tick) if min_tick else None


def utc(value: Any) -> datetime:
    """IB datetimes are tz-aware UTC with ``formatDate=2``; dates become midnight UTC."""
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    raise ValueError(f"unsupported IB time value {value!r}")


def side_for(ib_side: str) -> Side:
    return Side.BUY if ib_side.upper() in ("BOT", "BUY") else Side.SELL
