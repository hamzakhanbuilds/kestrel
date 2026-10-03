"""India rule pack: NSE, BSE, MCX (SPEC §4.3).

Most behaviour is data-driven (``rules/india/``).  What lives in code is the classification of
an order into a *fee segment* (equity delivery vs intraday vs futures vs options, equity vs
currency vs commodity), which is what the STT/CTT, stamp-duty and exchange-charge tables key on.
"""

from __future__ import annotations

from bot.core.enums import AssetClass, ProductType
from bot.core.instruments import InstrumentSpec
from bot.markets.pack import DataDrivenRulePack

__all__ = ["IndiaRulePack"]

_COMMODITY_EXCHANGES = frozenset({"XMCX"})


class IndiaRulePack(DataDrivenRulePack):
    def segment_for(self, spec: InstrumentSpec, product: ProductType | None) -> str:
        instrument = spec.instrument
        asset_class = instrument.asset_class
        if asset_class in (AssetClass.EQUITY, AssetClass.ETF):
            return "equity_intraday" if product is ProductType.MIS else "equity_delivery"
        if asset_class in (AssetClass.FUTURE, AssetClass.OPTION):
            kind = "futures" if asset_class is AssetClass.FUTURE else "options"
            rules = self.exchange_rules(instrument.exchange)
            if instrument.underlying and instrument.underlying in rules.currency_underlyings:
                return f"currency_{kind}"
            if instrument.exchange in _COMMODITY_EXCHANGES:
                return f"commodity_{kind}"
            return f"equity_{kind}"
        if asset_class is AssetClass.COMMODITY:
            return "commodity_futures"
        return super().segment_for(spec, product)
