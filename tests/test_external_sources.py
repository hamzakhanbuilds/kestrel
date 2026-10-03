"""External data sources: FMP, Polygon, Alpha Vantage, TrueData (G-17).

Every test uses a fake httpx transport so no real network calls are made.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal as D
from typing import Any

import httpx
import pytest

from bot.core.enums import Timeframe
from bot.core.instruments import Instrument
from bot.core.secrets import ChainSecrets, EnvSecrets
from bot.data.sources import (
    AlphaVantageSource,
    FMPSource,
    PolygonSource,
    QuiverQuantSource,
    TrueDataSource,
)

AAPL = Instrument(symbol="AAPL", exchange="XNAS", asset_class="EQUITY", currency="USD")
RELIANCE = Instrument(symbol="RELIANCE", exchange="NSE", asset_class="EQUITY", currency="INR")

START = datetime(2026, 9, 1, tzinfo=UTC)
END = datetime(2026, 9, 5, tzinfo=UTC)


def secrets(*pairs: tuple[str, str]) -> ChainSecrets:
    return ChainSecrets([EnvSecrets({k: v for k, v in pairs})])


class FakeTransport(httpx.AsyncBaseTransport):
    def __init__(self, responses: dict[str, Any]) -> None:
        self._responses = responses  # url_prefix -> (status, body)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        for prefix, (status, body) in self._responses.items():
            if prefix in url:
                return httpx.Response(status, content=json.dumps(body).encode())
        return httpx.Response(404, content=b'{"error": "not found"}')


def client(responses: dict[str, Any]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=FakeTransport(responses))


# ------------------------------------------------------------------------------- FMP
async def test_fmp_history_daily_parses_rows() -> None:
    rows = [
        {"date": "2026-09-01", "open": 180, "high": 182, "low": 179, "close": 181, "volume": 1_000_000},
        {"date": "2026-09-02", "open": 181, "high": 183, "low": 180, "close": 182, "volume": 900_000},
    ]
    src = FMPSource(
        secrets(("BOT_SECRET_FMP_API_KEY", "key")),
        client({"historical-price-full": (200, {"historical": rows})}),
    )
    bars = await src.history(AAPL, Timeframe.D1, START, END)
    assert len(bars) == 2
    assert bars[0].open == D("180") and bars[1].close == D("182")
    assert all(b.instrument_key == "XNAS:AAPL" for b in bars)


async def test_fmp_history_intraday_parses_rows() -> None:
    rows = [
        {"date": "2026-09-01 10:00:00", "open": 180, "high": 181, "low": 179, "close": 180, "volume": 100},
    ]
    src = FMPSource(
        secrets(("BOT_SECRET_FMP_API_KEY", "key")),
        client({"historical-chart/5min": (200, rows)}),
    )
    bars = await src.history(AAPL, Timeframe.M5, START, END)
    assert len(bars) == 1 and bars[0].timeframe is Timeframe.M5


async def test_fmp_unsupported_timeframe_raises() -> None:
    src = FMPSource(secrets(("BOT_SECRET_FMP_API_KEY", "key")), client({}))
    with pytest.raises(ValueError, match="unsupported"):
        await src.history(AAPL, Timeframe.W1, START, END)


# ------------------------------------------------------------------------------- Polygon
async def test_polygon_history_parses_aggregates() -> None:
    results = [
        {"t": int(datetime(2026, 9, 1, tzinfo=UTC).timestamp() * 1000),
         "o": 180, "h": 182, "l": 179, "c": 181, "v": 1_000_000},
    ]
    src = PolygonSource(
        secrets(("BOT_SECRET_POLYGON_API_KEY", "key")),
        client({"/v2/aggs/ticker/AAPL": (200, {"results": results})}),
    )
    bars = await src.history(AAPL, Timeframe.D1, START, END)
    assert len(bars) == 1 and bars[0].close == D("181")


async def test_polygon_latest_quote_parses_snapshot() -> None:
    snap = {"ticker": {"lastTrade": {"p": 183.5}, "day": {"c": 183}}}
    src = PolygonSource(
        secrets(("BOT_SECRET_POLYGON_API_KEY", "key")),
        client({"/v2/snapshot/": (200, snap)}),
    )
    q = await src.latest_quote(AAPL)
    assert q is not None and q.last == D("183.5")


async def test_polygon_pagination_follows_next_url() -> None:
    page1 = {
        "results": [{"t": int(START.timestamp() * 1000), "o": 1, "h": 2, "l": 1, "c": 2, "v": 10}],
        "next_url": "https://api.polygon.io/v2/aggs/page2",
    }
    page2 = {
        "results": [{"t": int(START.timestamp() * 1000) + 60000, "o": 2, "h": 3, "l": 2, "c": 3, "v": 20}],
    }
    src = PolygonSource(
        secrets(("BOT_SECRET_POLYGON_API_KEY", "key")),
        client({"/v2/aggs/ticker/AAPL": (200, page1), "page2": (200, page2)}),
    )
    bars = await src.history(AAPL, Timeframe.D1, START, END)
    assert len(bars) == 2


# ------------------------------------------------------------------------------- Alpha Vantage
async def test_alphavantage_daily_adjusted_parses_series() -> None:
    series = {
        "2026-09-01": {
            "1. open": "180", "2. high": "182", "3. low": "179",
            "5. adjusted close": "181", "6. volume": "1000000",
        },
    }
    body = {"Time Series (Daily)": series}
    src = AlphaVantageSource(
        secrets(("BOT_SECRET_ALPHAVANTAGE_API_KEY", "key")),
        client({"alphavantage.co/query": (200, body)}),
    )
    bars = await src.history(AAPL, Timeframe.D1, START, END)
    assert len(bars) == 1 and bars[0].close == D("181")


async def test_alphavantage_intraday_parses_series() -> None:
    series = {
        "2026-09-01 10:00:00": {
            "1. open": "180", "2. high": "181", "3. low": "179", "4. close": "180", "5. volume": "500",
        },
    }
    body = {"Time Series (5min)": series}
    src = AlphaVantageSource(
        secrets(("BOT_SECRET_ALPHAVANTAGE_API_KEY", "key")),
        client({"alphavantage.co/query": (200, body)}),
    )
    bars = await src.history(AAPL, Timeframe.M5, START, END)
    assert len(bars) == 1 and bars[0].timeframe is Timeframe.M5


# ------------------------------------------------------------------------------- TrueData (India)
async def test_truedata_history_parses_rows() -> None:
    login_resp = {"token": "fake-td-token"}
    rows = [
        ["2026-09-01 09:15:00", 2800, 2810, 2790, 2805, 50000],
    ]
    src = TrueDataSource(
        secrets(
            ("BOT_SECRET_TRUEDATA_USER", "user"),
            ("BOT_SECRET_TRUEDATA_PASS", "pass"),
        ),
        client({"auth/login": (200, login_resp), "history/bars": (200, {"data": rows})}),
    )
    bars = await src.history(RELIANCE, Timeframe.M1, START, END)
    assert len(bars) == 1 and bars[0].open == D("2800")


# ------------------------------------------------------------------------------- QuiverQuant
async def test_quiverquant_history_is_not_implemented() -> None:
    src = QuiverQuantSource(secrets(("BOT_SECRET_QUIVERQUANT_API_KEY", "key")), client({}))
    with pytest.raises(NotImplementedError, match="QuiverQuant"):
        await src.history(AAPL, Timeframe.D1, START, END)


def test_source_provides_sets_are_correct() -> None:
    assert "history" in FMPSource.provides
    assert "history" in PolygonSource.provides
    assert "quotes" in PolygonSource.provides
    assert "history" in AlphaVantageSource.provides
    assert "history" in TrueDataSource.provides
    assert "alternative_data" in QuiverQuantSource.provides
    assert "history" not in QuiverQuantSource.provides
