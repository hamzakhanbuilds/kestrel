"""Portfolio accounting for the backtester: positions, cash, equity, costs and round-trip trades.

Everything is exact ``Decimal``.  Cash and equity are in the base currency; positions and P&L are
tracked in each instrument's own currency and converted with the FX service at fill time.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from bot.core.decimals import ZERO
from bot.core.enums import Side
from bot.core.instruments import InstrumentSpec
from bot.core.money import Money
from bot.data.fx import FXService

__all__ = ["ClosedTrade", "CostBreakdown", "Portfolio", "PositionState"]


@dataclass
class CostBreakdown:
    commissions_and_taxes: Decimal = ZERO  # fee-model total, base currency
    slippage: Decimal = ZERO  # adverse price move vs the reference price, base currency
    fills_without_fee_data: int = 0

    @property
    def total(self) -> Decimal:
        return self.commissions_and_taxes + self.slippage


@dataclass
class PositionState:
    instrument_key: str
    quantity: Decimal = ZERO  # signed
    side: Side = Side.BUY  # direction the position was opened in
    avg_price: Decimal = ZERO
    strategy_id: str = ""
    opened_at: datetime | None = None
    entry_notional_base: Decimal = ZERO
    max_qty: Decimal = ZERO
    realized_instr: Decimal = ZERO
    realized_base: Decimal = ZERO
    costs_base: Decimal = ZERO
    slippage_base: Decimal = ZERO
    entry_reference: Decimal | None = None
    best_price: Decimal | None = None  # most favourable mark since entry (for MFE)
    worst_price: Decimal | None = None  # most adverse mark (for MAE)
    exit_value: Decimal = ZERO  # sum of qty x price of closing fills
    exit_qty: Decimal = ZERO


@dataclass(frozen=True)
class ClosedTrade:
    instrument_key: str
    strategy_id: str
    side: Side
    opened_at: datetime
    closed_at: datetime
    quantity: Decimal
    entry_price: Decimal
    exit_price: Decimal
    pnl_instrument: Decimal  # gross of costs, instrument currency
    pnl_base: Decimal  # net of commissions/taxes, base currency
    costs_base: Decimal
    slippage_base: Decimal
    exit_reason: str
    mae: Decimal  # max adverse excursion per unit (price terms)
    mfe: Decimal  # max favourable excursion per unit
    bars_held: int
    currency: str

    @property
    def is_win(self) -> bool:
        return self.pnl_base > 0


@dataclass
class Portfolio:
    base_currency: str
    cash: Decimal
    fx: FXService
    positions: dict[str, PositionState] = field(default_factory=dict)
    trades: list[ClosedTrade] = field(default_factory=list)
    costs: CostBreakdown = field(default_factory=CostBreakdown)
    _bars_held: dict[str, int] = field(default_factory=dict)

    # ------------------------------------------------------------------ valuation
    def _fx(self, currency: str) -> Decimal:
        return self.fx.rate(currency, self.base_currency)

    @staticmethod
    def _value(spec: InstrumentSpec, price: Decimal, qty: Decimal) -> Decimal:
        return qty * price * spec.multiplier / spec.price_divisor  # instrument currency

    def equity(self, marks: dict[str, Decimal], specs: dict[str, InstrumentSpec]) -> Decimal:
        total = self.cash
        for key, pos in self.positions.items():
            if pos.quantity == 0:
                continue
            spec = specs[key]
            value = self._value(spec, marks.get(key, pos.avg_price), pos.quantity)
            total += value * self._fx(spec.instrument.currency)
        return total

    def gross_notional_base(
        self, marks: dict[str, Decimal], specs: dict[str, InstrumentSpec]
    ) -> Decimal:
        total = ZERO
        for key, pos in self.positions.items():
            if pos.quantity:
                spec = specs[key]
                total += abs(
                    self._value(spec, marks.get(key, pos.avg_price), pos.quantity)
                ) * self._fx(spec.instrument.currency)
        return total

    # ------------------------------------------------------------------ marking
    def mark(self, key: str, high: Decimal, low: Decimal) -> None:
        """Update MAE/MFE with a bar's range for an open position."""
        pos = self.positions.get(key)
        if pos is None or pos.quantity == 0:
            return
        self._bars_held[key] = self._bars_held.get(key, 0) + 1
        long = pos.quantity > 0
        best, worst = (high, low) if long else (low, high)
        pos.best_price = (
            best
            if pos.best_price is None
            else (max(pos.best_price, best) if long else min(pos.best_price, best))
        )
        pos.worst_price = (
            worst
            if pos.worst_price is None
            else (min(pos.worst_price, worst) if long else max(pos.worst_price, worst))
        )

    # ------------------------------------------------------------------ fills
    def apply_fill(  # noqa: PLR0917 - an execution has many natural attributes
        self,
        spec: InstrumentSpec,
        side: Side,
        qty: Decimal,
        price: Decimal,
        fee_base: Decimal,
        when: datetime,
        *,
        strategy_id: str,
        reference_price: Decimal | None,
        exit_reason: str,
        missing_fee_data: bool = False,
    ) -> None:
        """Apply one execution.  Closing a position (fully) records a :class:`ClosedTrade`."""
        key, ccy = spec.key, spec.instrument.currency
        rate = self._fx(ccy)
        pos = self.positions.setdefault(key, PositionState(key))
        signed = qty if side is Side.BUY else -qty
        notional = self._value(spec, price, qty) * rate
        # cash: buying spends, selling receives; fees always reduce cash
        self.cash += -notional if side is Side.BUY else notional
        self.cash -= fee_base
        self.costs.commissions_and_taxes += fee_base
        if missing_fee_data:
            self.costs.fills_without_fee_data += 1
        slip = ZERO
        if reference_price is not None:
            diff = (price - reference_price) if side is Side.BUY else (reference_price - price)
            slip = max(ZERO, self._value(spec, diff, qty) * rate)
        self.costs.slippage += slip
        pos.costs_base += fee_base
        pos.slippage_base += slip

        old = pos.quantity
        if old == 0:  # opening
            pos.quantity, pos.avg_price, pos.side = signed, price, side
            pos.strategy_id, pos.opened_at, pos.max_qty = strategy_id, when, abs(signed)
            pos.entry_reference, pos.best_price, pos.worst_price = reference_price, None, None
            pos.exit_value = pos.exit_qty = ZERO
            self._bars_held[key] = 0
            return
        if (old > 0) == (signed > 0):  # adding
            new_q = old + signed
            pos.avg_price = (abs(old) * pos.avg_price + qty * price) / abs(new_q)
            pos.quantity = new_q
            pos.max_qty = max(pos.max_qty, abs(new_q))
            return
        # reducing / closing / reversing
        closing = min(abs(old), qty)
        direction = 1 if old > 0 else -1
        pnl_instr = self._value(spec, (price - pos.avg_price) * direction, closing)
        pos.realized_instr += pnl_instr
        pos.realized_base += pnl_instr * rate
        pos.exit_value += closing * price
        pos.exit_qty += closing
        pos.quantity = old + signed
        if pos.quantity == 0:
            self._close(spec, pos, when, exit_reason)
        elif (pos.quantity > 0) != (old > 0):  # flipped: record the old trade, open the remainder
            remainder = abs(pos.quantity)
            pos.quantity = ZERO
            self._close(spec, pos, when, exit_reason)
            fresh = self.positions[key]
            fresh.quantity = remainder if side is Side.BUY else -remainder
            fresh.avg_price, fresh.strategy_id, fresh.opened_at = price, strategy_id, when
            fresh.max_qty, fresh.side = remainder, side
            fresh.entry_reference = reference_price
            self._bars_held[key] = 0

    def _close(self, spec: InstrumentSpec, pos: PositionState, when: datetime, reason: str) -> None:
        assert pos.opened_at is not None
        side = pos.side
        exit_price = pos.exit_value / pos.exit_qty if pos.exit_qty else pos.avg_price
        if pos.best_price is not None and pos.worst_price is not None:
            if side is Side.BUY:
                mfe, mae = (
                    max(ZERO, pos.best_price - pos.avg_price),
                    max(ZERO, pos.avg_price - pos.worst_price),
                )
            else:
                mfe, mae = (
                    max(ZERO, pos.avg_price - pos.best_price),
                    max(ZERO, pos.worst_price - pos.avg_price),
                )
        else:
            mfe = mae = ZERO
        self.trades.append(
            ClosedTrade(
                instrument_key=pos.instrument_key,
                strategy_id=pos.strategy_id,
                side=side,
                opened_at=pos.opened_at,
                closed_at=when,
                quantity=pos.max_qty,
                entry_price=pos.avg_price,
                exit_price=exit_price,
                pnl_instrument=pos.realized_instr,
                pnl_base=pos.realized_base - pos.costs_base,
                costs_base=pos.costs_base,
                slippage_base=pos.slippage_base,
                exit_reason=reason,
                mae=mae,
                mfe=mfe,
                bars_held=self._bars_held.get(pos.instrument_key, 0),
                currency=spec.instrument.currency,
            )
        )
        self.positions[pos.instrument_key] = PositionState(pos.instrument_key)

    def money(self, amount: Decimal) -> Money:
        return Money(amount=amount, currency=self.base_currency)
