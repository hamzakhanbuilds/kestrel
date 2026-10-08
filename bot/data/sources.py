"""External data sources behind one interface (FMP, Polygon, QuiverQuant, Alpha Vantage, TrueData).

Keys come from the secrets store only, never from config files.  What each source does, and how
far it was checked (docs read 2026-10-04; no live account was available, so nothing was called):

* **Polygon (now Massive)** - aggregates and single-ticker snapshot, checked against the current
  docs (host ``api.massive.com``; bar ``t`` is epoch milliseconds, snapshot ``t`` is nanoseconds).
* **Alpha Vantage** - daily and intraday history, checked against the current docs (intraday
  timestamps are US Eastern; ``adjusted`` daily and ``outputsize=full`` are premium).
* **FMP** - daily history only; the docs could not be fetched (HTTP 403), so the path is
  UNVERIFIED and intraday (whose timestamp zone is unknown) is refused rather than guessed.
* **TrueData** - NOT implemented: its API documentation is not public and nothing may be guessed
  about a feed that prices Indian orders.  ``history`` raises ``NotImplementedError``.
* **QuiverQuant** - alternative data only; it has no price history.

A source that cannot be trusted refuses; it never returns invented data.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import httpx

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

NEW_YORK = ZoneInfo("America/New_York")
_US_MICS = frozenset({"XNAS", "XNYS", "ARCX", "BATS", "XASE"})


class ExternalDataSource:
    name: str = "external"
    key_name: str = ""
    docs_url: str = ""
    provides: frozenset[str] = frozenset()

    def __init__(self, secrets: ChainSecrets, client: httpx.AsyncClient | None = None) -> None:
        self._secrets = secrets
        self._client = client or httpx.AsyncClient(timeout=30)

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

    @staticmethod
    def _bar(instrument: Instrument, tf: Timeframe, ts: datetime, ohlcv: Sequence[Any]) -> Bar:
        o, h, lo, c, v = (Decimal(str(x)) for x in ohlcv)
        return Bar(
            instrument_key=instrument.key,
            timeframe=tf,
            open=o,
            high=h,
            low=lo,
            close=c,
            volume=v,
            exchange_ts=ts.astimezone(UTC),
            receive_ts=datetime.now(UTC),
        )

    @staticmethod
    def _within(ts: datetime, start: datetime, end: datetime) -> bool:
        return start <= ts <= end


# ------------------------------------------------------------------------------- FMP
class FMPSource(ExternalDataSource):
    """Financial Modeling Prep, daily history only (path UNVERIFIED: docs returned 403)."""

    name = "fmp"
    key_name = "FMP_API_KEY"
    docs_url = "https://site.financialmodelingprep.com/developer/docs"
    provides = frozenset({"history"})

    _BASE = "https://financialmodelingprep.com/api"

    async def history(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        if timeframe is not Timeframe.D1:
            raise NotImplementedError(
                "fmp: intraday is refused: the timezone of its timestamps is unverified"
            )
        params = {
            "apikey": self.api_key().reveal(),
            "from": start.date().isoformat(),
            "to": end.date().isoformat(),
        }
        resp = await self._client.get(
            f"{self._BASE}/v3/historical-price-full/{instrument.symbol}", params=params
        )
        resp.raise_for_status()
        bars = []
        for row in resp.json().get("historical", []):
            ts = datetime.fromisoformat(row["date"]).replace(tzinfo=UTC)
            if self._within(ts, start, end):
                ohlcv = (row["open"], row["high"], row["low"], row["close"], row.get("volume", 0))
                bars.append(self._bar(instrument, timeframe, ts, ohlcv))
        return sorted(bars, key=lambda b: b.exchange_ts)


# ------------------------------------------------------------------------------- Polygon
class PolygonSource(ExternalDataSource):
    """Polygon.io / Massive aggregates and snapshot (US stocks)."""

    name = "polygon"
    key_name = "POLYGON_API_KEY"
    docs_url = "https://massive.com/docs/stocks"
    provides = frozenset({"history", "quotes"})

    BASE = "https://api.massive.com"

    _TIMESPAN: dict[Timeframe, tuple[int, str]] = {
        Timeframe.M1: (1, "minute"),
        Timeframe.M5: (5, "minute"),
        Timeframe.M15: (15, "minute"),
        Timeframe.M30: (30, "minute"),
        Timeframe.H1: (1, "hour"),
        Timeframe.H4: (4, "hour"),
        Timeframe.D1: (1, "day"),
    }

    async def history(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        span = self._TIMESPAN.get(timeframe)
        if span is None:
            raise ValueError(f"polygon: unsupported timeframe {timeframe}")
        key = self.api_key().reveal()
        url: str | None = (
            f"{self.BASE}/v2/aggs/ticker/{instrument.symbol}/range/{span[0]}/{span[1]}"
            f"/{start.date()}/{end.date()}"
        )
        params: dict[str, Any] = {"apiKey": key, "limit": 50000, "adjusted": "true", "sort": "asc"}
        bars: list[Bar] = []
        while url:
            resp = await self._client.get(url, params=params)
            resp.raise_for_status()
            body = resp.json()
            for row in body.get("results", []):
                ts = datetime.fromtimestamp(row["t"] / 1000, tz=UTC)  # epoch milliseconds
                if self._within(ts, start, end):
                    ohlcv = (row["o"], row["h"], row["l"], row["c"], row.get("v", 0))
                    bars.append(self._bar(instrument, timeframe, ts, ohlcv))
            url = body.get("next_url")
            params = {"apiKey": key}  # next_url already carries the other parameters
        return sorted(bars, key=lambda b: b.exchange_ts)

    async def latest_quote(self, instrument: Instrument) -> Quote | None:
        """The snapshot's real bid, ask and last trade with their own timestamps (nanoseconds),
        so a stale snapshot looks stale to the freshness guard.  ``None`` without a timestamp."""
        resp = await self._client.get(
            f"{self.BASE}/v2/snapshot/locale/us/markets/stocks/tickers/{instrument.symbol}",
            params={"apiKey": self.api_key().reveal()},
        )
        resp.raise_for_status()
        snap = resp.json().get("ticker") or {}
        trade, quote = snap.get("lastTrade") or {}, snap.get("lastQuote") or {}
        stamps = [x["t"] for x in (trade, quote) if x.get("t")]
        if not stamps:
            return None
        ts = datetime.fromtimestamp(max(stamps) / 1_000_000_000, tz=UTC)

        def dec(value: Any) -> Decimal | None:
            return Decimal(str(value)) if value else None

        bid, ask, last = dec(quote.get("p")), dec(quote.get("P")), dec(trade.get("p"))
        if bid is None and ask is None and last is None:
            return None
        return Quote(
            instrument_key=instrument.key,
            bid=bid,
            ask=ask,
            last=last,
            exchange_ts=ts,
            receive_ts=datetime.now(UTC),
        )


# ------------------------------------------------------------------------------- Alpha Vantage
class AlphaVantageSource(ExternalDataSource):
    """Alpha Vantage daily and intraday history for US-listed instruments."""

    name = "alphavantage"
    key_name = "ALPHAVANTAGE_API_KEY"
    docs_url = "https://www.alphavantage.co/documentation/"
    provides = frozenset({"history"})

    _BASE = "https://www.alphavantage.co/query"

    _INTRADAY: dict[Timeframe, str] = {
        Timeframe.M1: "1min",
        Timeframe.M5: "5min",
        Timeframe.M15: "15min",
        Timeframe.M30: "30min",
        Timeframe.H1: "60min",
    }

    @staticmethod
    def _field(row: dict[str, str], suffix: str) -> str:
        """Fields are numbered ("1. open"); find them by name so a renumbering cannot shift them."""
        for k, v in row.items():
            if k.split(". ", 1)[-1] == suffix:
                return v
        raise KeyError(suffix)

    async def history(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        if instrument.exchange not in _US_MICS:
            raise ValueError(f"alphavantage: {instrument.exchange} is not a US exchange")
        params = {
            "symbol": instrument.symbol,
            "apikey": self.api_key().reveal(),
            "datatype": "json",
        }
        daily = timeframe is Timeframe.D1
        if daily:
            params |= {"function": "TIME_SERIES_DAILY_ADJUSTED", "outputsize": "full"}
            series_key = "Time Series (Daily)"
        else:
            interval = self._INTRADAY.get(timeframe)
            if interval is None:
                raise ValueError(f"alphavantage: unsupported timeframe {timeframe}")
            params |= {
                "function": "TIME_SERIES_INTRADAY",
                "interval": interval,
                "outputsize": "full",
                "adjusted": "true",
                "extended_hours": "false",
            }
            series_key = f"Time Series ({interval})"
        resp = await self._client.get(self._BASE, params=params)
        resp.raise_for_status()
        body = resp.json()
        if series_key not in body:  # an error, a rate-limit note or a premium notice
            note = body.get("Error Message") or body.get("Note") or body.get("Information")
            raise RuntimeError(f"alphavantage: no data for {instrument.symbol}: {note}")
        bars = []
        for stamp, row in body[series_key].items():
            f = self._field
            o, h, lo, c = (Decimal(f(row, n)) for n in ("open", "high", "low", "close"))
            if daily:
                # Daily OHLC is as-traded; scale it onto the adjusted close so a split is not a gap.
                factor = Decimal(f(row, "adjusted close")) / c
                o, h, lo, c = o * factor, h * factor, lo * factor, c * factor
                ts = datetime.fromisoformat(stamp).replace(tzinfo=NEW_YORK)
            else:  # intraday stamps are US Eastern, not UTC
                ts = datetime.fromisoformat(stamp).replace(tzinfo=NEW_YORK)
            if self._within(ts.astimezone(UTC), start, end):
                bars.append(self._bar(instrument, timeframe, ts, (o, h, lo, c, f(row, "volume"))))
        return sorted(bars, key=lambda b: b.exchange_ts)


# ------------------------------------------------------------------------------- TrueData
class TrueDataSource(ExternalDataSource):
    """TrueData (NSE/BSE/MCX): not implemented, see the module notes."""

    name = "truedata"
    key_name = "TRUEDATA_API_KEY"
    docs_url = "https://www.truedata.in/"
    provides = frozenset[str]()


# ------------------------------------------------------------------------------- QuiverQuant
class QuiverQuantSource(ExternalDataSource):
    """QuiverQuant: alternative data only (congressional trades, insider filings, sentiment)."""

    name = "quiverquant"
    key_name = "QUIVERQUANT_API_KEY"
    docs_url = "https://api.quiverquant.com/docs/"
    provides = frozenset({"alternative_data"})

    async def history(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        raise NotImplementedError(
            "QuiverQuant does not provide OHLCV history; use it for alternative data only"
        )
