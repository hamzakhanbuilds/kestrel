"""Position sizing (SPEC §8.3 check 5, TASK 2 §2.2).

Fixed-fractional::

    qty = (equity_base x risk%) / (|entry - stop| x multiplier / price_divisor x fx_to_base)

rounded **down** to the quantity step.  Rounding can only ever reduce risk:

* the per-unit risk is computed with ceiling rounding (it can only be over-estimated),
* the risk budget is computed with floor rounding (it can only be under-estimated),
* the division is floored, and the final ``qty x per_unit <= budget`` is verified exactly.

Optional volatility targeting and fractional Kelly (capped at 0.25x Kelly) can only *lower* the
result.  Ramp-up, volatility-breaker and allocator multipliers must each lie in ``[0, 1]``: a
multiplier above 1 is rejected, never applied.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, localcontext

from bot.core.decimals import ZERO, floor_to_multiple
from bot.core.money import Money

__all__ = [
    "KellyInputs",
    "SizingError",
    "SizingInputs",
    "SizingResult",
    "VolTargetInputs",
    "size_position",
]

_HUNDRED = Decimal(100)
_ONE = Decimal(1)
_PREC = 60


class SizingError(ValueError):
    """Sizing inputs are invalid (the order must be rejected)."""


@dataclass(frozen=True)
class KellyInputs:
    """Kelly criterion inputs from measured, after-cost strategy statistics."""

    win_rate: Decimal  # p, in (0, 1)
    payoff_ratio: Decimal  # b = average win / average loss, > 0
    fraction: Decimal = Decimal("0.25")  # fraction of full Kelly; capped at kelly_fraction_cap


@dataclass(frozen=True)
class VolTargetInputs:
    target_annual_vol_pct: Decimal  # portfolio contribution target, percent
    instrument_annual_vol_pct: Decimal  # measured, percent


@dataclass(frozen=True)
class SizingInputs:
    equity: Money  # base currency, including unrealized P&L
    risk_pct: Decimal  # effective risk-per-trade limit (after seller ceilings), percent
    entry: Decimal
    stop: Decimal
    multiplier: Decimal
    price_divisor: Decimal
    fx_to_base: Decimal  # 1 unit of instrument currency = fx_to_base units of base currency
    quantity_step: Decimal
    min_quantity: Decimal | None = None
    ramp_multiplier: Decimal = _ONE
    volatility_multiplier: Decimal = _ONE
    allocator_weight: Decimal = _ONE
    kelly: KellyInputs | None = None
    kelly_fraction_cap: Decimal = Decimal("0.25")
    vol_target: VolTargetInputs | None = None


@dataclass(frozen=True)
class SizingResult:
    quantity: Decimal
    per_unit_risk: Decimal  # base currency lost per unit if the stop is hit
    risk_budget: Money  # the most this order may lose at its stop
    risk_at_stop: Money  # what it actually risks (<= risk_budget)
    effective_risk_pct: Decimal
    multiplier: Decimal
    limited_by: str  # "risk_budget", "kelly" or "volatility_target"
    breakdown: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.quantity > 0


def _check_multiplier(name: str, value: Decimal) -> None:
    if not value.is_finite() or value < 0 or value > _ONE:
        raise SizingError(f"{name} must be within [0, 1] (multipliers can only reduce size)")


def _require_finite_positive(name: str, value: Decimal) -> None:
    if not value.is_finite() or value <= 0:
        raise SizingError(f"{name} must be a positive finite number")


def size_position(inp: SizingInputs) -> SizingResult:  # noqa: PLR0912, PLR0915 - linear formula
    """Compute the order quantity.  ``quantity == 0`` means "too small for the risk budget"."""
    for name in ("risk_pct", "multiplier", "price_divisor", "fx_to_base", "quantity_step"):
        _require_finite_positive(name, getattr(inp, name))
    if not inp.equity.amount.is_finite() or inp.equity.amount <= 0:
        raise SizingError("equity must be positive")
    if not inp.entry.is_finite() or not inp.stop.is_finite():
        raise SizingError("entry and stop must be finite")
    for name in ("ramp_multiplier", "volatility_multiplier", "allocator_weight"):
        _check_multiplier(name, getattr(inp, name))

    limited_by = "risk_budget"
    if inp.entry == inp.stop:
        raise SizingError("stop distance is zero")

    # Every operation below runs at 60 digits with an explicit rounding direction chosen so that
    # rounding can only ever make the position *smaller*.
    with localcontext() as ctx:
        ctx.prec = _PREC
        ctx.rounding = ROUND_FLOOR  # multipliers, risk % and budget: never over-estimated
        multiplier = inp.ramp_multiplier * inp.volatility_multiplier * inp.allocator_weight
        risk_pct = inp.risk_pct * multiplier
        if inp.kelly is not None:
            k = inp.kelly
            if not (ZERO < k.win_rate < _ONE) or k.payoff_ratio <= 0 or k.fraction <= 0:
                raise SizingError("invalid Kelly inputs")
            fraction = min(k.fraction, inp.kelly_fraction_cap)
            full_kelly = k.win_rate - (_ONE - k.win_rate) / k.payoff_ratio
            kelly_pct = max(ZERO, full_kelly * fraction * _HUNDRED)
            if kelly_pct < risk_pct:
                risk_pct, limited_by = kelly_pct, "kelly"
        budget = inp.equity.amount * risk_pct / _HUNDRED

        ctx.rounding = ROUND_CEILING  # loss per unit: never under-estimated
        distance = max(inp.entry, inp.stop) - min(inp.entry, inp.stop)  # positive, so ceiling = up
        per_unit = distance * inp.multiplier / inp.price_divisor * inp.fx_to_base

        ctx.rounding = ROUND_FLOOR
        raw = budget / per_unit if budget > 0 else ZERO
        quantity = floor_to_multiple(raw, inp.quantity_step)

        if inp.vol_target is not None:
            vt = inp.vol_target
            _require_finite_positive("instrument_annual_vol_pct", vt.instrument_annual_vol_pct)
            _require_finite_positive("target_annual_vol_pct", vt.target_annual_vol_pct)
            ctx.rounding = ROUND_CEILING
            notional_per_unit = abs(inp.entry) * inp.multiplier / inp.price_divisor * inp.fx_to_base
            ctx.rounding = ROUND_FLOOR
            if notional_per_unit > 0:
                max_notional = (
                    inp.equity.amount * vt.target_annual_vol_pct / vt.instrument_annual_vol_pct
                )
                cap = floor_to_multiple(max_notional / notional_per_unit, inp.quantity_step)
                if cap < quantity:
                    quantity, limited_by = cap, "volatility_target"

        # Verification with the product rounded *up*: rounding can never hide an excess.
        ctx.rounding = ROUND_CEILING
        while quantity > 0 and quantity * per_unit > budget:
            quantity -= inp.quantity_step
        if quantity < 0:
            quantity = ZERO
        if inp.min_quantity is not None and quantity < inp.min_quantity:
            quantity = ZERO
        risk_at_stop = quantity * per_unit

    if risk_at_stop > budget or multiplier > _ONE or risk_pct > inp.risk_pct:
        # unreachable by construction; explicit so it also holds under ``python -O``
        raise SizingError("internal sizing invariant violated: risk would exceed the limit")
    currency = inp.equity.currency
    return SizingResult(
        quantity=quantity,
        per_unit_risk=per_unit,
        risk_budget=Money(amount=budget, currency=currency),
        risk_at_stop=Money(amount=risk_at_stop, currency=currency),
        effective_risk_pct=risk_pct,
        multiplier=multiplier,
        limited_by=limited_by,
        breakdown={
            "equity": format(inp.equity.amount, "f"),
            "risk_pct_limit": format(inp.risk_pct, "f"),
            "multipliers": (
                f"ramp={inp.ramp_multiplier} vol={inp.volatility_multiplier} "
                f"alloc={inp.allocator_weight}"
            ),
            "effective_risk_pct": format(risk_pct, "f"),
            "stop_distance": format(distance, "f"),
            "per_unit_risk_base": format(per_unit, "f"),
            "risk_budget": format(budget, "f"),
            "raw_quantity": format(raw, "f"),
            "quantity": format(quantity, "f"),
            "risk_at_stop": format(risk_at_stop, "f"),
            "limited_by": limited_by,
        },
    )
