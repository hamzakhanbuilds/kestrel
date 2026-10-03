"""Bar-based fill models (SPEC §10): spread, volume-based slippage, partial fills, limit-order queue
approximation and gap-through-stop fills.

The model is deliberately *pessimistic* where a bar cannot tell us what happened intrabar:

* a market order fills at the bar's open, a half-spread plus an impact term (proportional to the
  order's share of the bar's volume) against us;
* a limit order fills at its limit only when the bar trades *through* it; if the bar merely touches
  the limit, only ``touch_fill_fraction`` of the order fills (queue-position approximation);
  a limit better than the open fills at the open (price improvement);
* a stop triggers when the bar's range reaches it and fills at the stop - or at the open if the bar
  *gapped through* it - plus slippage;
* fills are capped at ``max_participation`` of the bar's volume, so large orders fill in pieces
  over several bars.  Zero-volume bars (FX/index data) are treated as unlimited.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from bot.core.decimals import ZERO, floor_to_multiple
from bot.core.enums import Side
from bot.core.market import Bar

__all__ = ["BarFillModel", "FillModelConfig", "FillResult", "adverse"]

_BPS = Decimal(10_000)


@dataclass(frozen=True)
class FillModelConfig:
    half_spread_bps: Decimal = Decimal(2)  # half the bid-ask spread, in basis points of price
    impact_coeff: Decimal = Decimal("0.1")  # price move (fraction) per unit of volume participation
    max_participation: Decimal = Decimal("0.2")  # at most this fraction of a bar's volume per bar
    touch_fill_fraction: Decimal = Decimal("0.5")  # share of a limit order filled when only touched
    stop_extra_slippage_bps: Decimal = Decimal(2)  # stops are market orders in a falling market

    def __post_init__(self) -> None:
        if not (
            Decimal(0) < self.max_participation <= 1 and Decimal(0) <= self.touch_fill_fraction <= 1
        ):
            raise ValueError("participation must be in (0, 1] and touch_fill_fraction in [0, 1]")


@dataclass(frozen=True)
class FillResult:
    quantity: Decimal
    price: Decimal
    reason: str  # open, limit, limit_improved, limit_touch, stop, stop_gap, target, target_gap


def adverse(price: Decimal, side: Side, fraction: Decimal) -> Decimal:
    """Move ``price`` against the trader by ``fraction`` (buys pay more, sells receive less)."""
    return price * (1 + fraction) if side is Side.BUY else price * (1 - fraction)


class BarFillModel:
    def __init__(self, config: FillModelConfig | None = None) -> None:
        self.config = config or FillModelConfig()

    # ------------------------------------------------------------------ helpers
    def _capacity(self, bar: Bar, step: Decimal, remaining: Decimal) -> Decimal:
        """How much of ``remaining`` this bar's volume lets us trade (rounded down to the step)."""
        if bar.volume <= 0:
            return remaining
        cap = floor_to_multiple(bar.volume * self.config.max_participation, step)
        return min(remaining, cap)

    def _slippage(self, qty: Decimal, bar: Bar, *, extra_bps: Decimal = ZERO) -> Decimal:
        participation = qty / bar.volume if bar.volume > 0 else ZERO
        return (
            self.config.half_spread_bps + extra_bps
        ) / _BPS + self.config.impact_coeff * participation

    # ------------------------------------------------------------------ order types
    def market(self, side: Side, remaining: Decimal, bar: Bar, step: Decimal) -> FillResult | None:
        """Fill at the bar's open."""
        qty = self._capacity(bar, step, remaining)
        if qty <= 0:
            return None
        return FillResult(qty, adverse(bar.open, side, self._slippage(qty, bar)), "open")

    def limit(
        self, side: Side, limit: Decimal, remaining: Decimal, bar: Bar, step: Decimal
    ) -> FillResult | None:
        buy = side is Side.BUY
        qty_cap = self._capacity(bar, step, remaining)
        if qty_cap <= 0:
            return None
        marketable_at_open = bar.open <= limit if buy else bar.open >= limit
        if marketable_at_open:  # the open is already better than the limit: price improvement
            return FillResult(qty_cap, bar.open, "limit_improved")
        through = bar.low < limit if buy else bar.high > limit
        touched = bar.low == limit if buy else bar.high == limit
        if through:
            return FillResult(qty_cap, limit, "limit")
        if touched:
            qty = floor_to_multiple(qty_cap * self.config.touch_fill_fraction, step)
            return FillResult(qty, limit, "limit_touch") if qty > 0 else None
        return None

    def stop(
        self, side: Side, trigger: Decimal, remaining: Decimal, bar: Bar, step: Decimal
    ) -> FillResult | None:
        """A stop that becomes a market order.  ``side`` is the *order's* side (a SELL stop
        protects a long): it triggers when price falls to ``trigger`` (SELL) or rises to
        it (BUY)."""
        sell = side is Side.SELL
        triggered = bar.low <= trigger if sell else bar.high >= trigger
        if not triggered:
            return None
        gapped = bar.open <= trigger if sell else bar.open >= trigger
        base = bar.open if gapped else trigger
        qty = remaining  # protective exits are not volume-capped: they must close the position
        price = adverse(
            base, side, self._slippage(qty, bar, extra_bps=self.config.stop_extra_slippage_bps)
        )
        return FillResult(qty, price, "stop_gap" if gapped else "stop")

    def target(
        self, side: Side, price: Decimal, remaining: Decimal, bar: Bar, step: Decimal
    ) -> FillResult | None:
        """A profit target (a limit order).  Same rules as :meth:`limit`, but a bar that gaps
        through the target fills at the open (better than the target)."""
        result = self.limit(side, price, remaining, bar, step)
        if result is None:
            return None
        return FillResult(
            result.quantity,
            result.price,
            "target_gap" if result.reason == "limit_improved" else "target",
        )
