"""External data sources (G-17).  A fake httpx transport: no real network call is made."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal as D
from typing import Any

import httpx
import pytest

from bot.core.enums import AssetClass, Timeframe
from bot.core.instruments import Instrument
from bot.core.secrets import ChainSecrets, EnvSecrets
from bot.data.sources import (
    AlphaVantageSource,
    FMPSource,
    PolygonSource,
    QuiverQuantSource,
    TrueDataSource,
)

AAPL = Instrument(symbol="AAPL", exchange="XNAS", asset_class=AssetClass.EQUITY, currency="USD")
RELIANCE = Instrument(
    symbol="RELIANCE", exchange="XNSE", asset_class=AssetClass.EQUITY, currency="INR"
)
START = datetime(2026, 9, 1, tzinfo=UTC)
END = datetime(2026, 9, 5, tzinfo=UTC)


def secrets(name: str) -> ChainSecrets:
    return ChainSecrets([EnvSecrets({f"BOT_SECRET_{name}": "key"})])


class Fake(httpx.AsyncBaseTransport):
    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.seen: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        for part, body in self.routes.items():
            if part in str(request.url):
                return httpx.Response(200, content=json.dumps(body).encode())
        return httpx.Response(404, content=b"{}")


def make(cls: Any, key: str, routes: dict[str, Any]) -> tuple[Any, Fake]:
    fake = Fake(routes)
    return cls(secrets(key), httpx.AsyncClient(transport=fake)), fake


# ---------------------------------------------------------------------------- Polygon
def ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


async def test_polygon_history_reads_epoch_milliseconds_and_follows_pagination() -> None:
    page1 = {
        "results": [{"t": ms(START), "o": 1, "h": 2, "l": 1, "c": 2, "v": 10}],
        "next_url": "https://api.massive.com/v2/aggs/page2?cursor=abc",
    }
    page2 = {"results": [{"t": ms(START) + 86_400_000, "o": 2, "h": 3, "l": 2, "c": 3, "v": 20}]}
    src, fake = make(
        PolygonSource, "POLYGON_API_KEY", {"page2": page2, "/v2/aggs/ticker/AAPL": page1}
    )
    bars = await src.history(AAPL, Timeframe.D1, START, END)
    assert [b.close for b in bars] == [D(2), D(3)] and bars[0].exchange_ts == START
    assert bars[0].instrument_key == "XNAS:AAPL"
    assert fake.seen[0].url.host == "api.massive.com"
    assert str(fake.seen[1].url).count("apiKey") == 1  # the key is not sent twice


async def test_polygon_quote_keeps_the_snapshot_time_so_a_stale_one_looks_stale() -> None:
    old = datetime(2026, 9, 1, 15, 0, tzinfo=UTC)
    ns = int(old.timestamp()) * 1_000_000_000
    snap = {
        "ticker": {
            "lastTrade": {"p": 183.5, "t": ns},
            "lastQuote": {"p": 183.4, "P": 183.6, "t": ns},
        }
    }
    src, _ = make(PolygonSource, "POLYGON_API_KEY", {"/v2/snapshot/": snap})
    q = await src.latest_quote(AAPL)
    assert q is not None and q.exchange_ts == old  # not "now"
    assert (q.bid, q.ask, q.last) == (D("183.4"), D("183.6"), D("183.5"))


async def test_polygon_quote_never_invents_a_bid_or_ask() -> None:
    ns = int(START.timestamp()) * 1_000_000_000
    src, _ = make(
        PolygonSource,
        "POLYGON_API_KEY",
        {"/v2/snapshot/": {"ticker": {"lastTrade": {"p": 10, "t": ns}}}},
    )
    q = await src.latest_quote(AAPL)
    assert q is not None and q.bid is None and q.ask is None and q.last == D(10)
    src, _ = make(
        PolygonSource, "POLYGON_API_KEY", {"/v2/snapshot/": {"ticker": {"lastTrade": {"p": 10}}}}
    )
    assert await src.latest_quote(AAPL) is None  # no timestamp: no quote


# ---------------------------------------------------------------------------- Alpha Vantage
async def test_alphavantage_intraday_stamps_are_us_eastern_not_utc() -> None:
    body = {
        "Time Series (5min)": {
            "2026-09-01 10:00:00": {
                "1. open": "180",
                "2. high": "181",
                "3. low": "179",
                "4. close": "180",
                "5. volume": "500",
            }
        }
    }
    src, _ = make(AlphaVantageSource, "ALPHAVANTAGE_API_KEY", {"alphavantage.co": body})
    bars = await src.history(AAPL, Timeframe.M5, START, END)
    assert bars[0].exchange_ts == datetime(2026, 9, 1, 14, 0, tzinfo=UTC)  # 10:00 EDT


async def test_alphavantage_daily_is_scaled_onto_the_adjusted_close() -> None:
    row = {
        "1. open": "200",
        "2. high": "210",
        "3. low": "190",
        "4. close": "200",
        "5. adjusted close": "100",
        "6. volume": "7",
        "7. dividend amount": "0",
        "8. split coefficient": "2",
    }
    src, _ = make(
        AlphaVantageSource,
        "ALPHAVANTAGE_API_KEY",
        {"alphavantage.co": {"Time Series (Daily)": {"2026-09-02": row}}},
    )
    (bar,) = await src.history(AAPL, Timeframe.D1, START, END)
    assert (bar.open, bar.high, bar.low, bar.close) == (
        D(100),
        D(105),
        D(95),
        D(100),
    )  # no split gap


async def test_alphavantage_errors_and_non_us_instruments_are_refused() -> None:
    src, _ = make(
        AlphaVantageSource,
        "ALPHAVANTAGE_API_KEY",
        {"alphavantage.co": {"Information": "premium endpoint"}},
    )
    with pytest.raises(RuntimeError, match="premium"):
        await src.history(AAPL, Timeframe.D1, START, END)
    with pytest.raises(ValueError, match="not a US exchange"):
        await src.history(RELIANCE, Timeframe.D1, START, END)


# ---------------------------------------------------------------------------- FMP
async def test_fmp_daily_history_parses_rows() -> None:
    rows = [{"date": "2026-09-01", "open": 180, "high": 182, "low": 179, "close": 181, "volume": 5}]
    src, _ = make(FMPSource, "FMP_API_KEY", {"historical-price-full": {"historical": rows}})
    (bar,) = await src.history(AAPL, Timeframe.D1, START, END)
    assert bar.close == D(181) and bar.instrument_key == "XNAS:AAPL"


async def test_fmp_intraday_is_refused_because_its_timezone_is_unverified() -> None:
    src, fake = make(FMPSource, "FMP_API_KEY", {})
    with pytest.raises(NotImplementedError, match="timezone"):
        await src.history(AAPL, Timeframe.M5, START, END)
    assert fake.seen == []


# ---------------------------------------------------------------------------- not available
async def test_truedata_and_quiver_refuse_rather_than_invent_data() -> None:
    td, _ = make(TrueDataSource, "TRUEDATA_API_KEY", {})
    with pytest.raises(NotImplementedError, match="truedata"):
        await td.history(RELIANCE, Timeframe.D1, START, END)
    qv, _ = make(QuiverQuantSource, "QUIVERQUANT_API_KEY", {})
    with pytest.raises(NotImplementedError, match="QuiverQuant"):
        await qv.history(AAPL, Timeframe.D1, START, END)
    assert not TrueDataSource.provides and "history" not in QuiverQuantSource.provides
