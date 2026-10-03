"""Point-in-time universes (bug class #4: survivorship bias).

A backtest over today's index members quietly drops every company that was delisted, merged or demoted.  Stock-selection
strategies look better than they were.  A :class:`PointInTimeUniverse` records which instruments belonged to the universe on
which dates, so the backtester only lets a strategy *enter* names that were members on that day.  Exits stay possible, so a
position held through a removal can still be closed.

File format (CSV, one membership interval per row; ``end`` is exclusive and may be empty for current members)::

    instrument_key,start,end
    XNAS:AAPL,1999-11-01,
    XNYS:XYZ,2005-03-21,2012-07-02

The data itself (index constituent history) is licensed by index providers and is not bundled.
"""

from __future__ import annotations

import csv
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

__all__ = ["Membership", "PointInTimeUniverse", "UniverseError"]


class UniverseError(ValueError):
    """The universe file is malformed."""


@dataclass(frozen=True)
class Membership:
    instrument_key: str
    start: date
    end: date | None = None  # exclusive

    def active(self, on: date) -> bool:
        return self.start <= on and (self.end is None or on < self.end)


class PointInTimeUniverse:
    def __init__(
        self,
        memberships: Iterable[Membership],
        *,
        name: str = "universe",
        source: str | None = None,
    ) -> None:
        self.name, self.source = name, source
        self._by_key: dict[str, list[Membership]] = {}
        for m in memberships:
            if m.end is not None and m.end <= m.start:
                raise UniverseError(
                    f"{m.instrument_key}: membership ends ({m.end}) before it starts ({m.start})"
                )
            self._by_key.setdefault(m.instrument_key, []).append(m)
        if not self._by_key:
            raise UniverseError("a universe needs at least one membership")

    @classmethod
    def from_csv(
        cls, path: Path, *, name: str | None = None, source: str | None = None
    ) -> PointInTimeUniverse:
        rows: list[Membership] = []
        with path.open(newline="", encoding="utf-8") as handle:
            for n, row in enumerate(csv.DictReader(handle), start=2):
                try:
                    key = row["instrument_key"].strip()
                    start = date.fromisoformat(row["start"].strip())
                    end_text = (row.get("end") or "").strip()
                    end = date.fromisoformat(end_text) if end_text else None
                except (KeyError, ValueError, AttributeError) as exc:
                    raise UniverseError(f"{path.name} line {n}: {exc}") from exc
                if not key:
                    raise UniverseError(f"{path.name} line {n}: empty instrument_key")
                rows.append(Membership(key, start, end))
        return cls(rows, name=name or path.stem, source=source)

    @property
    def instrument_keys(self) -> frozenset[str]:
        return frozenset(self._by_key)

    def contains(self, instrument_key: str, on: date) -> bool:
        return any(m.active(on) for m in self._by_key.get(instrument_key, ()))

    def members(self, on: date) -> frozenset[str]:
        return frozenset(k for k, ms in self._by_key.items() if any(m.active(on) for m in ms))
