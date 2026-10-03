"""US rule pack: NYSE, Nasdaq, CME, CBOE.

Adds the short-sale restriction (Reg SHO Rule 201): while an SSR is in force for a security, a
short sale must be priced above the national best bid.  Limit-up/limit-down and halts arrive
through ``MarketState`` (``price_band``, ``halted``) and are enforced by the generic checks.
"""

from __future__ import annotations

from bot.core.enums import OrderType, Side
from bot.core.instruments import InstrumentSpec
from bot.core.orders import OrderRequest
from bot.markets.pack import DataDrivenRulePack
from bot.markets.types import MarketState, Violation, ViolationCode

__all__ = ["USRulePack"]


class USRulePack(DataDrivenRulePack):
    def extra_violations(
        self, request: OrderRequest, spec: InstrumentSpec, state: MarketState
    ) -> list[Violation]:
        if not state.ssr_active or request.side is not Side.SELL or request.reduce_only:
            return []
        if request.order_type is not OrderType.LIMIT or request.limit_price is None:
            return [
                Violation(
                    ViolationCode.SHORT_SALE_RESTRICTED,
                    f"{spec.key} is under a short-sale restriction: short sales must be "
                    "limit orders priced above the national best bid",
                )
            ]
        if state.best_bid is None:
            return [
                Violation(
                    ViolationCode.MISSING_MARKET_DATA,
                    f"{spec.key} is under a short-sale restriction and the best bid is unknown",
                )
            ]
        if request.limit_price <= state.best_bid:
            return [
                Violation(
                    ViolationCode.SHORT_SALE_RESTRICTED,
                    f"short-sale restriction: limit {request.limit_price} must be above the "
                    f"best bid {state.best_bid}",
                )
            ]
        return []
