"""External data sources behind one interface (FMP, Polygon, QuiverQuant, Alpha Vantage, TrueData).

These are *stubs with clear adapters*: each declares what it provides and which secret holds its
API key, and raises ``NotImplementedError`` with a pointer to the provider's documentation.  Keys
come from the secrets providers only - never from config files.  Implement ``history`` /
``latest_quote`` against the provider's current official docs before enabling a source (TODO in
HANDOFF.md).
"""

from __future__ import annotations

from datetime import datetime

from bot.core.enums import Timeframe
from bot.core.instruments import Instrument
from bot.core.market import Bar, Quote
from bot.core.secrets import ChainSecrets, Secret

__all__ = [
    "AlphaVantageSource",
    "ExternalDataSource",
    "FMPSource",
    "PolygonSource",
    "QuiverQuantSource",
    "TrueDataSource",
]


class ExternalDataSource:
    name: str = "external"
    key_name: str = ""
    docs_url: str = ""
    provides: frozenset[str] = frozenset()

    def __init__(self, secrets: ChainSecrets) -> None:
        self._secrets = secrets

    def api_key(self) -> Secret:
        return self._secrets.require(self.key_name)

    async def history(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        raise NotImplementedError(f"{self.name}: history() not implemented; see {self.docs_url}")

    async def latest_quote(self, instrument: Instrument) -> Quote | None:
        raise NotImplementedError(
            f"{self.name}: latest_quote() not implemented; see {self.docs_url}"
        )


class FMPSource(ExternalDataSource):
    name = "fmp"
    key_name = "FMP_API_KEY"
    docs_url = "https://site.financialmodelingprep.com/developer/docs"
    provides = frozenset({"history", "fundamentals", "corporate_actions", "earnings"})


class PolygonSource(ExternalDataSource):
    name = "polygon"
    key_name = "POLYGON_API_KEY"
    docs_url = "https://polygon.io/docs"
    provides = frozenset({"history", "quotes", "corporate_actions"})


class QuiverQuantSource(ExternalDataSource):
    name = "quiverquant"
    key_name = "QUIVERQUANT_API_KEY"
    docs_url = "https://api.quiverquant.com/docs/"
    provides = frozenset({"alternative_data"})


class AlphaVantageSource(ExternalDataSource):
    name = "alphavantage"
    key_name = "ALPHAVANTAGE_API_KEY"
    docs_url = "https://www.alphavantage.co/documentation/"
    provides = frozenset({"history", "fx", "indicators"})


class TrueDataSource(ExternalDataSource):
    name = "truedata"
    key_name = "TRUEDATA_API_KEY"
    docs_url = "https://www.truedata.in/"  # India NSE/BSE/MCX feed; Global Datafeeds is similar
    provides = frozenset({"history", "quotes"})
