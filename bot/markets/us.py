"""US rule pack: NYSE, Nasdaq, CME, CBOE.

The short-sale restriction (Reg SHO Rule 201) is data in ``exchanges.yaml``: once a security has
fallen 10 % below the previous close (or the caller flags it as carried over), a short sale must be
priced above the national best bid.  Limit-up/limit-down and halts arrive
through ``MarketState`` (``price_band``, ``halted``) and are enforced by the generic checks.
"""

from __future__ import annotations

from bot.markets.pack import DataDrivenRulePack

__all__ = ["USRulePack"]


class USRulePack(DataDrivenRulePack):
    """The short-sale price test is the generic one (``short_sale_trigger_pct: 10``, ``above_bid``)
    configured in ``rules/us/exchanges.yaml``; the class remains as the place for US-only rules."""
