"""The OMS keeps the Risk Engine's settlement-aware cash ledger fed from fills (bug class #18)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal as D
from typing import Any

from bot.core.enums import Mode, OrderType, ProductType, Side, TimeInForce
from bot.core.ids import new_client_order_id
from bot.core.money import Money
from bot.core.orders import AccountSummary, Fill, OrderRequest
from bot.markets import RulePackRegistry
from bot.oms.recovery import reconcile_adapter
from bot.oms.settlement import SettlementTracker
from tests.oms.rig import Rig
from tests.risk.harness import ADAPTER, NOW, aapl

THU = date(2026, 10, 1)  # NOW is Thursday 1 Oct 2026 (US equities settle T+1: Friday 2 Oct)


def usd(x: str) -> Money:
    return Money(amount=D(x), currency="USD")


def summary(cash: str, unsettled: str | None = None) -> AccountSummary:
    return AccountSummary(
        account_id="A1",
        broker=ADAPTER,
        equity=usd("100000"),
        cash=usd(cash),
        margin_used=usd("0"),
        margin_available=usd(cash),
        as_of=NOW,
        unsettled_cash=usd(unsettled) if unsettled is not None else None,
    )


def request(side: Side, product: ProductType = ProductType.CASH) -> OrderRequest:
    return OrderRequest(
        client_order_id=new_client_order_id(Mode.PAPER),
        mode=Mode.PAPER,
        instrument=aapl().instrument,
        side=side,
        order_type=OrderType.LIMIT,
        quantity=D(10),
        limit_price=D("100"),
        product=product,
        time_in_force=TimeInForce.DAY,
        strategy_id="t",
        strategy_version="1",
        created_at=NOW,
    )


def fill(side: Side, qty: str = "10", px: str = "100", fid: str = "f1", **over: Any) -> Fill:
    kw: dict[str, Any] = {
        "fill_id": fid,
        "broker": ADAPTER,
        "client_order_id": "c",
        "broker_order_id": "b",
        "instrument_key": aapl().key,
        "side": side,
        "quantity": D(qty),
        "price": D(px),
        "exchange_ts": NOW,
        "receive_ts": NOW,
    }
    kw.update(over)
    return Fill(**kw)


def tracker(registry: RulePackRegistry) -> tuple[SettlementTracker, list[str]]:
    alerts: list[str] = []
    return SettlementTracker(registry, lambda code, msg: alerts.append(code)), alerts


def test_never_synced_means_no_ledger(registry: RulePackRegistry) -> None:
    t, _ = tracker(registry)
    t.on_fill(ADAPTER, fill(Side.SELL), request(Side.SELL), aapl())
    assert t.ledger(ADAPTER) is None  # the engine then uses the broker's own figures


def test_sale_proceeds_are_only_spendable_from_their_settlement_date(
    registry: RulePackRegistry,
) -> None:
    t, _ = tracker(registry)
    t.sync(ADAPTER, summary("5000"), THU)
    t.on_fill(ADAPTER, fill(Side.SELL), request(Side.SELL), aapl())  # +1,000 settling Friday
    ledger = t.ledger(ADAPTER)
    assert ledger is not None
    assert ledger.available_to_buy(THU).amount == D(5000)
    assert ledger.available_to_buy(THU + timedelta(days=1)).amount == D(6000)


def test_a_buy_counts_at_once(registry: RulePackRegistry) -> None:
    t, _ = tracker(registry)
    t.sync(ADAPTER, summary("5000"), THU)
    t.on_fill(ADAPTER, fill(Side.BUY), request(Side.BUY), aapl())
    ledger = t.ledger(ADAPTER)
    assert ledger is not None and ledger.available_to_buy(THU).amount == D(4000)


def test_sync_without_broker_unsettled_figure_subtracts_our_own_unsettled_sales(
    registry: RulePackRegistry,
) -> None:
    t, _ = tracker(registry)
    t.sync(ADAPTER, summary("5000"), THU)
    t.on_fill(ADAPTER, fill(Side.SELL), request(Side.SELL), aapl())
    t.sync(ADAPTER, summary("6000"), THU)  # the broker's cash already includes the unsettled 1,000
    ledger = t.ledger(ADAPTER)
    assert ledger is not None
    assert ledger.available_to_buy(THU).amount == D(
        5000
    )  # not 6,000: the proceeds have not settled
    assert ledger.available_to_buy(THU + timedelta(days=1)).amount == D(6000)


def test_sync_trusts_the_brokers_unsettled_figure_when_it_has_one(
    registry: RulePackRegistry,
) -> None:
    t, _ = tracker(registry)
    t.sync(ADAPTER, summary("6000", unsettled="1500"), THU)
    ledger = t.ledger(ADAPTER)
    assert ledger is not None and ledger.available_to_buy(THU).amount == D(4500)


def test_margin_products_do_not_move_the_ledger(registry: RulePackRegistry) -> None:
    t, _ = tracker(registry)
    t.sync(ADAPTER, summary("5000"), THU)
    t.on_fill(ADAPTER, fill(Side.BUY), request(Side.BUY, ProductType.MARGIN), aapl())
    ledger = t.ledger(ADAPTER)
    assert ledger is not None and ledger.available_to_buy(THU).amount == D(5000)


def test_what_cannot_be_accounted_for_blocks_cash_buys_until_the_next_sync(
    registry: RulePackRegistry,
) -> None:
    t, alerts = tracker(registry)
    t.sync(ADAPTER, summary("5000"), THU)
    eur = aapl().model_copy(
        update={"instrument": aapl().instrument.model_copy(update={"currency": "EUR"})}
    )
    t.on_fill(ADAPTER, fill(Side.BUY), request(Side.BUY), eur)
    ledger = t.ledger(ADAPTER)
    assert (
        ledger is not None
        and ledger.available_to_buy(THU).amount == 0
        and alerts == ["oms.settlement_ledger"]
    )
    unknown = aapl().model_copy(
        update={"instrument": aapl().instrument.model_copy(update={"exchange": "XNOWHERE"})}
    )
    t.sync(ADAPTER, summary("5000"), THU)
    t.on_fill(ADAPTER, fill(Side.SELL), request(Side.SELL), unknown)
    assert t.ledger(ADAPTER).available_to_buy(THU).amount == 0  # type: ignore[union-attr]
    t.unreadable(ADAPTER, "timeout")
    t.sync(ADAPTER, summary("5000"), THU)
    assert t.ledger(ADAPTER).available_to_buy(THU).amount == D(5000)  # type: ignore[union-attr]


async def test_the_oms_feeds_the_ledger_from_fills_and_reconciliation(
    make_rig: Callable[..., Rig], registry: RulePackRegistry
) -> None:
    rig = make_rig()
    rig.manager = rig.new_manager(registry=registry)
    await rig.start()
    await reconcile_adapter(rig.manager, ADAPTER)  # first sync from the paper broker's account
    assert rig.manager.settlement is not None
    before = rig.manager.settlement.ledger(ADAPTER)
    assert before is not None
    start = before.available_to_buy(THU).amount
    approved = rig.approve()
    await rig.manager.submit(approved, adapter=ADAPTER)
    after = rig.manager.settlement.ledger(ADAPTER)
    assert (
        after is not None and after.available_to_buy(THU).amount < start
    )  # the buy reduced spendable cash
