"""Illustrative instrument specs for tests.

These mimic the *shape* of real instrument-master rows (NSE cash, NSE index F&O, MCX, NYSE,
Nasdaq, CME).  The numbers are sample values, NOT authoritative: production code always reads
lot sizes, ticks, freeze quantities and bands from the daily instrument master.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal as D

from bot.core.enums import AssetClass, Mode, OptionType, OrderType, ProductType, Side
from bot.core.ids import new_client_order_id
from bot.core.instruments import Instrument, InstrumentSpec, PriceBand
from bot.core.orders import OrderRequest
from bot.core.ticks import TickTable

NOW = datetime(2026, 10, 1, 4, 30, tzinfo=UTC)  # 10:00 IST, Thursday, NSE open


def nse_equity() -> InstrumentSpec:
    return InstrumentSpec(
        instrument=Instrument(
            symbol="RELIANCE", exchange="XNSE", asset_class=AssetClass.EQUITY, currency="INR"
        ),
        isin="INE002A01018",
        lot_size=D(1),
        tick_table=TickTable.flat("0.05"),
        circuit_pct=D(20),
        allows_short=True,  # shortable intraday via MIS
        tokens={"zerodha": "738561"},
    )


def nifty_future() -> InstrumentSpec:
    return InstrumentSpec(
        instrument=Instrument(
            symbol="NIFTY26OCTFUT",
            exchange="XNSE",
            asset_class=AssetClass.FUTURE,
            currency="INR",
            underlying="NIFTY",
            expiry=date(2026, 10, 27),
        ),
        lot_size=D(75),
        tick_table=TickTable.flat("0.10"),
        freeze_quantity=D(1800),
        price_band=PriceBand(lower=D("22000.00"), upper=D("27000.00")),
        allows_short=True,
    )


def nifty_option() -> InstrumentSpec:
    return InstrumentSpec(
        instrument=Instrument(
            symbol="NIFTY26OCT24500CE",
            exchange="XNSE",
            asset_class=AssetClass.OPTION,
            currency="INR",
            underlying="NIFTY",
            expiry=date(2026, 10, 27),
            strike=D(24500),
            option_type=OptionType.CALL,
        ),
        lot_size=D(75),
        tick_table=TickTable.flat("0.05"),
        freeze_quantity=D(1800),
        allows_short=True,
    )


def mcx_crude() -> InstrumentSpec:
    return InstrumentSpec(
        instrument=Instrument(
            symbol="CRUDEOIL26OCTFUT",
            exchange="XMCX",
            asset_class=AssetClass.FUTURE,
            currency="INR",
            underlying="CRUDEOIL",
            expiry=date(2026, 10, 19),
        ),
        lot_size=D(100),
        multiplier=D(1),
        tick_table=TickTable.flat("1"),
        freeze_quantity=D(5000),
        allows_short=True,
    )


def nyse_equity() -> InstrumentSpec:
    return InstrumentSpec(
        instrument=Instrument(
            symbol="IBM", exchange="XNYS", asset_class=AssetClass.EQUITY, currency="USD"
        ),
        isin="US4592001014",
        lot_size=D(1),
        allows_short=True,
        allows_fractional=True,
        qty_step=D("0.0001"),
    )


def nasdaq_equity() -> InstrumentSpec:
    return InstrumentSpec(
        instrument=Instrument(
            symbol="AAPL", exchange="XNAS", asset_class=AssetClass.EQUITY, currency="USD"
        ),
        lot_size=D(1),
        allows_short=True,
    )


def cme_es() -> InstrumentSpec:
    return InstrumentSpec(
        instrument=Instrument(
            symbol="ESZ6",
            exchange="XCME",
            asset_class=AssetClass.FUTURE,
            currency="USD",
            underlying="ES",
            expiry=date(2026, 12, 18),
        ),
        lot_size=D(1),
        multiplier=D(50),
        tick_table=TickTable.flat("0.25"),
        allows_short=True,
    )


def order(
    spec: InstrumentSpec,
    *,
    side: Side = Side.BUY,
    order_type: OrderType = OrderType.LIMIT,
    quantity: str = "1",
    limit_price: str | None = "100",
    stop_price: str | None = None,
    product: ProductType = ProductType.CASH,
    reduce_only: bool = False,
    mode: Mode = Mode.LIVE,
    account_id: str | None = None,
) -> OrderRequest:
    return OrderRequest(
        client_order_id=new_client_order_id(mode),
        mode=mode,
        instrument=spec.instrument,
        side=side,
        order_type=order_type,
        quantity=D(quantity),
        limit_price=D(limit_price) if limit_price is not None else None,
        stop_price=D(stop_price) if stop_price is not None else None,
        product=product,
        reduce_only=reduce_only,
        strategy_id="test",
        strategy_version="1",
        account_id=account_id,
        created_at=NOW,
    )
