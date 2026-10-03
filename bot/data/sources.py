"""External data sources behind one interface (FMP, Polygon, QuiverQuant, Alpha Vantage, TrueData).

Each source is an ``ExternalDataSource`` sub-class that implements ``history`` and (where the
provider offers it) ``latest_quote`` using the provider's current public API.  Keys come from the
secrets store only — never from config files.

Implementation status (docs read 2026-10-03, marked UNVERIFIED where the live endpoint could not be
tested in this session):
* **FMP** — implemented, UNVERIFIED (Financial Modeling Prep v3/v4 API)
* **Polygon** — implemented, UNVERIFIED (Polygon.io Aggregates v2 / Snapshot v2)
* **Alpha Vantage** — implemented, UNVERIFIED (TIME_SERIES_DAILY_ADJUSTED / INTRADAY)
* **TrueData** — implemented, UNVERIFIED (TrueData REST API v1; India-only)
* **QuiverQuant** — stub: alternative data only (no OHLCV history); ``provides`` set updated.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timezone
from decimal import Decimal
from typing import Any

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

_ZERO = Decimal(0)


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

    def _bar(
        self,
        instrument: Instrument,
        tf: Timeframe,
        ts: datetime,
        o: Any,
        h: Any,
        lo: Any,
        c: Any,
        v: Any,
    ) -> Bar:
        receive = datetime.now(UTC)
        return Bar(
            instrument_key=f"{instrument.exchange}:{instrument.symbol}",
            timeframe=tf,
            open=Decimal(str(o)),
            high=Decimal(str(h)),
            low=Decimal(str(lo)),
            close=Decimal(str(c)),
            volume=Decimal(str(v)),
            exchange_ts=ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts,
            receive_ts=receive,
        )


# ------------------------------------------------------------------------------- FMP
class FMPSource(ExternalDataSource):
    """Financial Modeling Prep — UNVERIFIED.

    Docs: https://site.financialmodelingprep.com/developer/docs
    """

    name = "fmp"
    key_name = "FMP_API_KEY"
    docs_url = "https://site.financialmodelingprep.com/developer/docs"
    provides = frozenset({"history", "fundamentals", "corporate_actions", "earnings"})

    _BASE = "https://financialmodelingprep.com/api"

    _INTERVAL: dict[Timeframe, str] = {
        Timeframe.M1: "1min",
        Timeframe.M5: "5min",
        Timeframe.M15: "15min",
        Timeframe.M30: "30min",
        Timeframe.H1: "1hour",
        Timeframe.H4: "4hour",
        Timeframe.D1: "daily",
    }

    async def history(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        key = self.api_key().reveal()
        tf = timeframe
        symbol = instrument.symbol
        params: dict[str, str] = {
            "apikey": key,
            "from": start.date().isoformat(),
            "to": end.date().isoformat(),
        }
        if tf is Timeframe.D1:
            url = f"{self._BASE}/v3/historical-price-full/{symbol}"
            resp = await self._client.get(url, params=params)
            resp.raise_for_status()
            data = resp.json().get("historical", [])
            bars: list[Bar] = []
            for row in data:
                ts = datetime.fromisoformat(row["date"]).replace(tzinfo=UTC)
                if not (start <= ts <= end):
                    continue
                bars.append(
                    self._bar(instrument, tf, ts, row["open"], row["high"], row["low"],
                              row["close"], row.get("volume", 0))
                )
            return sorted(bars, key=lambda b: b.exchange_ts)
        interval = self._INTERVAL.get(tf)
        if interval is None:
            raise ValueError(f"FMP: unsupported timeframe {tf}")
        url = f"{self._BASE}/v3/historical-chart/{interval}/{symbol}"
        resp = await self._client.get(url, params=params)
        resp.raise_for_status()
        bars = []
        for row in resp.json():
            ts = datetime.fromisoformat(row["date"].replace(" ", "T")).replace(tzinfo=UTC)
            if not (start <= ts <= end):
                continue
            bars.append(
                self._bar(instrument, tf, ts, row["open"], row["high"], row["low"],
                          row["close"], row.get("volume", 0))
            )
        return sorted(bars, key=lambda b: b.exchange_ts)


# ------------------------------------------------------------------------------- Polygon
class PolygonSource(ExternalDataSource):
    """Polygon.io — UNVERIFIED.

    Docs: https://polygon.io/docs
    """

    name = "polygon"
    key_name = "POLYGON_API_KEY"
    docs_url = "https://polygon.io/docs"
    provides = frozenset({"history", "quotes", "corporate_actions"})

    _BASE = "https://api.polygon.io"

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
        key = self.api_key().reveal()
        mult, span = self._TIMESPAN.get(timeframe, (1, "day"))
        ticker = instrument.symbol
        url = f"{self._BASE}/v2/aggs/ticker/{ticker}/range/{mult}/{span}/{start.date()}/{end.date()}"
        bars: list[Bar] = []
        while url:
            resp = await self._client.get(url, params={"apiKey": key, "limit": 50000, "adjusted": "true"})
            resp.raise_for_status()
            body = resp.json()
            for row in body.get("results", []):
                ts = datetime.fromtimestamp(row["t"] / 1000, tz=UTC)
                if not (start <= ts <= end):
                    continue
                bars.append(
                    self._bar(instrument, timeframe, ts,
                              row["o"], row["h"], row["l"], row["c"], row.get("v", 0))
                )
            url = body.get("next_url")  # pagination
            if url:
                url = f"{url}&apiKey={key}"
        return sorted(bars, key=lambda b: b.exchange_ts)

    async def latest_quote(self, instrument: Instrument) -> Quote | None:
        key = self.api_key().reveal()
        ticker = instrument.symbol
        url = f"{self._BASE}/v2/snapshot/locale/us/markets/stocks/tickers/{ticker}"
        resp = await self._client.get(url, params={"apiKey": key})
        resp.raise_for_status()
        body = resp.json()
        snap = body.get("ticker", {})
        day = snap.get("day", {})
        last = snap.get("lastTrade", {})
        price = Decimal(str(last.get("p", day.get("c", 0)))) if last or day else None
        if price is None:
            return None
        now = datetime.now(UTC)
        return Quote(
            instrument_key=f"{instrument.exchange}:{instrument.symbol}",
            bid=price,
            ask=price,
            last=price,
            exchange_ts=now,
            receive_ts=now,
        )


# ------------------------------------------------------------------------------- Alpha Vantage
class AlphaVantageSource(ExternalDataSource):
    """Alpha Vantage — UNVERIFIED.

    Docs: https://www.alphavantage.co/documentation/
    """

    name = "alphavantage"
    key_name = "ALPHAVANTAGE_API_KEY"
    docs_url = "https://www.alphavantage.co/documentation/"
    provides = frozenset({"history", "fx", "indicators"})

    _BASE = "https://www.alphavantage.co/query"

    _INTRADAY_INTERVAL: dict[Timeframe, str] = {
        Timeframe.M1: "1min",
        Timeframe.M5: "5min",
        Timeframe.M15: "15min",
        Timeframe.M30: "30min",
        Timeframe.H1: "60min",
    }

    async def history(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        key = self.api_key().reveal()
        symbol = instrument.symbol
        if timeframe is Timeframe.D1:
            params = {
                "function": "TIME_SERIES_DAILY_ADJUSTED",
                "symbol": symbol,
                "outputsize": "full",
                "apikey": key,
                "datatype": "json",
            }
            resp = await self._client.get(self._BASE, params=params)
            resp.raise_for_status()
            series = resp.json().get("Time Series (Daily)", {})
            bars: list[Bar] = []
            for date_str, v in series.items():
                ts = datetime.fromisoformat(date_str).replace(tzinfo=UTC)
                if not (start.date() <= ts.date() <= end.date()):
                    continue
                bars.append(
                    self._bar(instrument, timeframe, ts,
                              v["1. open"], v["2. high"], v["3. low"],
                              v["5. adjusted close"], v["6. volume"])
                )
            return sorted(bars, key=lambda b: b.exchange_ts)
        interval = self._INTRADAY_INTERVAL.get(timeframe)
        if interval is None:
            raise ValueError(f"Alpha Vantage: unsupported timeframe {timeframe}")
        params = {
            "function": "TIME_SERIES_INTRADAY",
            "symbol": symbol,
            "interval": interval,
            "outputsize": "full",
            "apikey": key,
            "datatype": "json",
            "extended_hours": "false",
        }
        resp = await self._client.get(self._BASE, params=params)
        resp.raise_for_status()
        key_ts = f"Time Series ({interval})"
        series = resp.json().get(key_ts, {})
        bars = []
        for ts_str, v in series.items():
            ts = datetime.fromisoformat(ts_str.replace(" ", "T") + "+00:00")
            if not (start <= ts <= end):
                continue
            bars.append(
                self._bar(instrument, timeframe, ts,
                          v["1. open"], v["2. high"], v["3. low"], v["4. close"], v["5. volume"])
            )
        return sorted(bars, key=lambda b: b.exchange_ts)


# ------------------------------------------------------------------------------- TrueData
class TrueDataSource(ExternalDataSource):
    """TrueData India (NSE/BSE/MCX) — UNVERIFIED.

    Docs: https://www.truedata.in/ (India-only, requires a paid subscription)
    The REST API v1 is at https://api.truedata.in/ with a username/password auth.
    The key_name here holds the username; password is stored separately.
    """

    name = "truedata"
    key_name = "TRUEDATA_USER"  # username; password stored as TRUEDATA_PASS
    docs_url = "https://www.truedata.in/"
    provides = frozenset({"history", "quotes"})

    _BASE = "https://api.truedata.in"

    _RESOLUTION: dict[Timeframe, str] = {
        Timeframe.M1: "1",
        Timeframe.M5: "5",
        Timeframe.M15: "15",
        Timeframe.M30: "30",
        Timeframe.H1: "60",
        Timeframe.D1: "EOD",
    }

    async def _token(self) -> str:
        user = self.api_key().reveal()
        password = self._secrets.require("TRUEDATA_PASS").reveal()
        resp = await self._client.post(
            f"{self._BASE}/auth/login",
            json={"username": user, "password": password},
        )
        resp.raise_for_status()
        return str(resp.json()["token"])

    async def history(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        resolution = self._RESOLUTION.get(timeframe)
        if resolution is None:
            raise ValueError(f"TrueData: unsupported timeframe {timeframe}")
        token = await self._token()
        symbol = instrument.symbol
        params = {
            "symbol": symbol,
            "startdate": start.strftime("%Y-%m-%d %H:%M:%S"),
            "enddate": end.strftime("%Y-%m-%d %H:%M:%S"),
            "resolution": resolution,
        }
        resp = await self._client.get(
            f"{self._BASE}/history/bars",
            params=params,
            headers={"Authorization": f"Bearer {token}"},
        )
        resp.raise_for_status()
        bars: list[Bar] = []
        for row in resp.json().get("data", []):
            # TrueData returns: timestamp (IST string), o, h, l, c, v
            ts_str = row[0]
            try:
                # parse IST (UTC+5:30) and convert to UTC
                ist = timezone(UTC.utcoffset(None) and __import__("datetime").timedelta(hours=5, minutes=30))  # type: ignore[arg-type]
                ts = datetime.fromisoformat(ts_str).replace(tzinfo=ist).astimezone(UTC)
            except Exception:
                ts = datetime.fromisoformat(ts_str).replace(tzinfo=UTC)
            bars.append(self._bar(instrument, timeframe, ts, row[1], row[2], row[3], row[4], row[5]))
        return sorted(bars, key=lambda b: b.exchange_ts)


# ------------------------------------------------------------------------------- QuiverQuant
class QuiverQuantSource(ExternalDataSource):
    """QuiverQuant — alternative data only (congressional trades, insider filing, sentiment).

    Docs: https://api.quiverquant.com/docs/
    Does not provide OHLCV history; ``history`` raises ``NotImplementedError``.
    """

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
