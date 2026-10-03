"""Market-data interface, Parquet cache, gap detection and repair (SPEC §5).

Bars are cached per instrument and timeframe as Parquet with exact ``decimal128`` columns (no
floats).  Gap detection compares the cache with the bar starts the *exchange schedule* says should
exist (so holidays and half-days are not reported as gaps), and repair refills only the gaps.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

import pyarrow as pa
import pyarrow.parquet as pq

from bot.core.enums import AssetClass, Timeframe
from bot.core.instruments import Instrument
from bot.core.market import Bar, Quote
from bot.markets.pack import DataDrivenRulePack
from bot.markets.types import SessionKind

__all__ = [
    "BarCache",
    "CachedHistory",
    "Gap",
    "MarketDataSource",
    "RepairReport",
    "detect_gaps",
    "expected_bar_starts",
]

_DEC = pa.decimal128(38, 18)
_SCHEMA = pa.schema(
    [
        ("exchange_ts", pa.timestamp("us", tz="UTC")),
        ("receive_ts", pa.timestamp("us", tz="UTC")),
        ("open", _DEC),
        ("high", _DEC),
        ("low", _DEC),
        ("close", _DEC),
        ("volume", _DEC),
    ]
)


class MarketDataSource(Protocol):
    """Anything that can supply history and quotes (a broker adapter or an external provider)."""

    name: str

    async def history(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]: ...

    async def latest_quote(self, instrument: Instrument) -> Quote | None: ...


@dataclass(frozen=True)
class Gap:
    start: datetime  # first missing bar start (UTC)
    end: datetime  # end of the last missing bar (UTC)
    missing_bars: int


@dataclass(frozen=True)
class RepairReport:
    gaps_found: int
    bars_added: int
    remaining: list[Gap]


class BarCache:
    """Parquet bar cache: ``<root>/<exchange>/<symbol>/<timeframe>.parquet``."""

    def __init__(self, root: Path) -> None:
        self._root = root

    def _path(self, instrument_key: str, timeframe: Timeframe) -> Path:
        exchange, _, symbol = instrument_key.partition(":")
        safe = symbol.replace("/", "_")
        return self._root / exchange / safe / f"{timeframe.value}.parquet"

    def get(
        self, instrument_key: str, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        """Cached bars with ``start <= exchange_ts < end``, oldest first."""
        path = self._path(instrument_key, timeframe)
        if not path.exists():
            return []
        rows = pq.read_table(path, schema=_SCHEMA).to_pylist()
        bars = [
            Bar(
                instrument_key=instrument_key,
                timeframe=timeframe,
                open=r["open"],
                high=r["high"],
                low=r["low"],
                close=r["close"],
                volume=r["volume"],
                exchange_ts=r["exchange_ts"],
                receive_ts=r["receive_ts"],
            )
            for r in rows
            if start <= r["exchange_ts"] < end
        ]
        return sorted(bars, key=lambda b: b.exchange_ts)

    def put(self, instrument_key: str, timeframe: Timeframe, bars: Sequence[Bar]) -> int:
        """Merge ``bars`` into the cache (newer data wins per timestamp); returns the new size."""
        if not bars:
            return 0
        path = self._path(instrument_key, timeframe)
        merged: dict[datetime, Bar] = {}
        if path.exists():
            for row in pq.read_table(path, schema=_SCHEMA).to_pylist():
                merged[row["exchange_ts"]] = Bar(
                    instrument_key=instrument_key,
                    timeframe=timeframe,
                    open=row["open"],
                    high=row["high"],
                    low=row["low"],
                    close=row["close"],
                    volume=row["volume"],
                    exchange_ts=row["exchange_ts"],
                    receive_ts=row["receive_ts"],
                )
        for bar in bars:
            if bar.instrument_key != instrument_key or bar.timeframe is not timeframe:
                raise ValueError("bar does not belong to this cache entry")
            merged[bar.exchange_ts] = bar
        ordered = [merged[k] for k in sorted(merged)]
        table = pa.Table.from_pylist(
            [
                {
                    "exchange_ts": b.exchange_ts,
                    "receive_ts": b.receive_ts,
                    "open": b.open,
                    "high": b.high,
                    "low": b.low,
                    "close": b.close,
                    "volume": b.volume,
                }
                for b in ordered
            ],
            schema=_SCHEMA,
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        pq.write_table(table, tmp)
        tmp.replace(path)  # atomic replace
        return len(ordered)


def expected_bar_starts(
    pack: DataDrivenRulePack,
    exchange: str,
    asset_class: AssetClass,
    timeframe: Timeframe,
    *,
    start: datetime,
    end: datetime,
) -> list[datetime] | None:
    """Bar start times (UTC) the exchange schedule implies in ``[start, end)``.

    ``None`` if the calendar is unknown for part of the range (cannot tell a gap from a holiday).
    Intraday bars tile each continuous session; daily bars start at the first session's open.
    """
    schedule = pack.schedule_for(exchange, asset_class)
    if schedule is None or schedule.definition.kind != "daily":
        return None
    starts: list[datetime] = []
    day = start.astimezone(UTC).date() - timedelta(days=1)
    last_day = end.astimezone(UTC).date() + timedelta(days=1)
    step = timeframe.duration
    while day <= last_day:
        windows = schedule.windows_for_date(day)
        if windows is None:
            return None
        continuous = [w for w in windows if w.kind is SessionKind.CONTINUOUS]
        if timeframe.is_intraday:
            for window in continuous:
                cursor = window.start
                while cursor + step <= window.end:
                    if start <= cursor < end:
                        starts.append(cursor)
                    cursor += step
        elif continuous:
            opening = min(w.start for w in continuous)
            if start <= opening < end:
                starts.append(opening)
        day += timedelta(days=1)
    return sorted(set(starts))


def detect_gaps(
    bars: Sequence[Bar], expected: Sequence[datetime], timeframe: Timeframe
) -> list[Gap]:
    """Runs of expected bar starts that are absent from ``bars``."""
    present = {b.exchange_ts for b in bars}
    gaps: list[Gap] = []
    run: list[datetime] = []
    for moment in expected:
        if moment in present:
            if run:
                gaps.append(Gap(run[0], run[-1] + timeframe.duration, len(run)))
                run = []
        else:
            run.append(moment)
    if run:
        gaps.append(Gap(run[0], run[-1] + timeframe.duration, len(run)))
    return gaps


class CachedHistory:
    """Cache-first history: serve from Parquet, then fetch and merge only the missing ranges."""

    def __init__(self, source: MarketDataSource, cache: BarCache, pack: DataDrivenRulePack) -> None:
        self._source = source
        self._cache = cache
        self._pack = pack

    async def get_bars(
        self,
        instrument: Instrument,
        timeframe: Timeframe,
        start: datetime,
        end: datetime,
    ) -> tuple[list[Bar], RepairReport]:
        key = instrument.key
        cached = self._cache.get(key, timeframe, start, end)
        expected = expected_bar_starts(
            self._pack,
            instrument.exchange,
            instrument.asset_class,
            timeframe,
            start=start,
            end=end,
        )
        if expected is None:  # calendar unknown: cannot reason about gaps; fetch the whole range
            fetched = await self._source.history(instrument, timeframe, start, end)
            self._cache.put(key, timeframe, fetched)
            return self._cache.get(key, timeframe, start, end), RepairReport(0, len(fetched), [])
        gaps = detect_gaps(cached, expected, timeframe)
        added = 0
        remaining: list[Gap] = []
        for gap in gaps:
            fetched = await self._source.history(instrument, timeframe, gap.start, gap.end)
            self._cache.put(key, timeframe, fetched)
            added += len(fetched)
        if gaps:
            cached = self._cache.get(key, timeframe, start, end)
            remaining = detect_gaps(cached, expected, timeframe)
        return cached, RepairReport(len(gaps), added, remaining)
