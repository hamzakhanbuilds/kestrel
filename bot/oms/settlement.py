"""Settlement-aware cash ledger fed from fills (SPEC bug class #18: trading on unsettled funds).

The Risk Engine's cash check uses a :class:`~bot.risk.ledger.SettlementLedger` when the caller supplies one.  This tracker keeps
one ledger per adapter:

* :meth:`sync` (every reconciliation) restarts it from the broker's account summary.  If the broker reports unsettled cash, that
  is excluded outright.  If it does not, the proceeds of our own sales that have not settled yet are subtracted from the broker's
  cash and re-added as pending credits on their settlement date.  This errs towards *less* buying power.
* :meth:`on_fill` adds each cash-product fill: a buy is a debit that counts at once until the next sync (the broker's cash
  then reflects it); a sale is a credit that only counts from its settlement date (rule pack ``settlement_date``).
* Anything the tracker cannot account for (an unknown settlement date, a fill in another currency) makes that adapter's ledger
  **zero** until the next successful sync, so no cash buy is approved on guesswork.  It also raises an alert.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date

from bot.core.enums import Side
from bot.core.instruments import InstrumentSpec
from bot.core.money import Money
from bot.core.orders import AccountSummary, Fill, OrderRequest
from bot.markets.pack import DataDrivenRulePack
from bot.markets.registry import RulePackRegistry
from bot.risk.ledger import PendingSettlement, SettlementLedger, is_leveraged

__all__ = ["SettlementTracker"]


class SettlementTracker:
    def __init__(
        self, registry: RulePackRegistry, alert: Callable[[str, str], None] | None = None
    ) -> None:
        self._registry = registry
        self._alert = alert or (lambda code, message: None)
        self._ledgers: dict[str, SettlementLedger] = {}
        self._credits: dict[str, list[PendingSettlement]] = {}
        self._broken: dict[str, str] = {}

    def sync(self, adapter: str, summary: AccountSummary, today: date) -> None:
        ccy = summary.cash.currency
        credits = [
            c
            for c in self._credits.get(adapter, [])
            if c.settles_on > today and c.amount.currency == ccy
        ]
        self._credits[adapter] = credits
        if summary.unsettled_cash is not None:
            settled = summary.cash - summary.unsettled_cash
            pending: list[PendingSettlement] = []
        else:
            settled = summary.cash - Money.total((c.amount for c in credits), ccy)
            pending = list(credits)
        self._ledgers[adapter] = SettlementLedger(settled_cash=settled, pending=pending)
        self._broken.pop(adapter, None)

    def on_fill(
        self, adapter: str, fill: Fill, request: OrderRequest, spec: InstrumentSpec
    ) -> None:
        ledger = self._ledgers.get(adapter)
        if ledger is None:
            return  # never synced: the engine falls back to the broker's own figures
        inst = spec.instrument
        pack = self._registry.pack_for_exchange(inst.exchange)
        if not isinstance(pack, DataDrivenRulePack):
            self._break(adapter, f"no rule pack for {inst.exchange}")
            return
        trade_date = pack.local_date(inst.exchange, fill.exchange_ts)
        if is_leveraged(request.product, inst.asset_class, short=request.side is Side.SELL):
            return  # margin products do not move settled cash this way
        if inst.currency != ledger.currency:
            self._break(
                adapter,
                f"fill {fill.fill_id} is in {inst.currency}, the ledger is in {ledger.currency}",
            )
            return
        notional = spec.notional(fill.price, fill.quantity)
        if fill.side is Side.BUY:
            ledger.add_pending(
                PendingSettlement(
                    Money(amount=-notional.amount, currency=ledger.currency),
                    trade_date,
                    fill.fill_id,
                )
            )
            return
        settles = pack.settlement_date(inst.exchange, inst.asset_class, trade_date)
        if settles is None:
            self._break(adapter, f"no settlement date for {inst.key} traded {trade_date}")
            return
        credit = PendingSettlement(notional, settles, fill.fill_id)
        ledger.add_pending(credit)
        self._credits.setdefault(adapter, []).append(credit)

    def unreadable(self, adapter: str, why: str) -> None:
        """The broker's account could not be read: treat the ledger as unreliable."""
        if adapter in self._ledgers:
            self._break(adapter, f"account summary unreadable: {why}")

    def _break(self, adapter: str, why: str) -> None:
        self._broken[adapter] = why
        self._alert(
            "oms.settlement_ledger",
            f"{adapter}: cash ledger unreliable until the next sync ({why}); cash buys blocked",
        )

    def ledger(self, adapter: str) -> SettlementLedger | None:
        """The ledger for the Risk Engine's context; a zero ledger while it is unreliable; ``None`` if never synced."""
        ledger = self._ledgers.get(adapter)
        if ledger is None:
            return None
        if adapter in self._broken:
            return SettlementLedger(settled_cash=Money.zero(ledger.currency))
        return ledger
