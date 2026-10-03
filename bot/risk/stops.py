"""Protective stops (SPEC §8.3 in-trade; bug classes #9 and #11).

* :class:`ProtectiveStopRegistry` - every open position must have a stop covering its **full**
  filled quantity.  Partial fills that outgrow the stop, or a stop larger than the position (which
  could flip the book when triggered), are reported; uncovered quantity older than the grace
  period escalates to a flatten request.
* Synthetic stops (for brokers without native stops; executed by the OMS in Task 3): trailing
  stops only ever tighten, time stops exit after a holding limit, and a gap through the stop exits
  at market (or limit-with-offset for illiquid instruments).
"""

from __future__ import annotations

import threading
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from bot.core.enums import OrderType, Side
from bot.core.types import PosDec

__all__ = [
    "ExitInstruction",
    "GapMode",
    "ProtectiveStopRegistry",
    "StopAction",
    "StopAudit",
    "StopKind",
    "StopPolicy",
    "StopRecord",
    "SyntheticStop",
    "check_synthetic_stop",
    "trail_stop",
]


class StopKind(StrEnum):
    NATIVE = "native"  # resting at the broker/exchange
    SYNTHETIC = "synthetic"  # watched by the OMS


@dataclass(frozen=True)
class StopRecord:
    adapter: str
    instrument_key: str
    protects: Side  # side of the position it protects (BUY = long position)
    stop_price: Decimal
    quantity: Decimal  # covered quantity (absolute)
    kind: StopKind
    order_id: str | None
    updated_at: datetime


class StopAction(StrEnum):
    OK = "ok"
    ALERT = "alert"  # unprotected, inside the grace period
    FLATTEN = "flatten"  # unprotected longer than the grace period
    RESIZE = "resize"  # stop larger than the position, or stop left over for a flat position


@dataclass(frozen=True)
class StopAudit:
    adapter: str
    instrument_key: str
    position_quantity: Decimal
    covered_quantity: Decimal
    unprotected_quantity: Decimal
    action: StopAction
    message: str
    unprotected_since: datetime | None = None


class ProtectiveStopRegistry:
    def __init__(self, grace: timedelta) -> None:
        self._grace = grace
        self._stops: dict[tuple[str, str], StopRecord] = {}
        self._since: dict[tuple[str, str], datetime] = {}
        self._lock = threading.Lock()

    def upsert(self, record: StopRecord) -> None:
        if record.quantity <= 0 or not record.stop_price.is_finite():
            raise ValueError("a stop needs a positive quantity and a finite price")
        with self._lock:
            self._stops[(record.adapter, record.instrument_key)] = record

    def remove(self, adapter: str, instrument_key: str) -> None:
        with self._lock:
            self._stops.pop((adapter, instrument_key), None)
            self._since.pop((adapter, instrument_key), None)

    def get(self, adapter: str, instrument_key: str) -> StopRecord | None:
        with self._lock:
            return self._stops.get((adapter, instrument_key))

    def audit(
        self, positions: Iterable[tuple[str, str, Decimal]], now: datetime
    ) -> list[StopAudit]:
        """Check ``(adapter, instrument_key, signed quantity)`` positions against their stops."""
        results: list[StopAudit] = []
        seen: set[tuple[str, str]] = set()
        with self._lock:
            for adapter, key, qty in positions:
                ident = (adapter, key)
                if qty == 0:
                    continue  # a leftover stop for a flat position is reported below
                seen.add(ident)
                record = self._stops.get(ident)
                side = Side.BUY if qty > 0 else Side.SELL
                size = abs(qty)
                covered = (
                    record.quantity
                    if record is not None and record.protects is side
                    else Decimal(0)
                )
                if covered > size:
                    self._since.pop(ident, None)
                    results.append(
                        StopAudit(
                            adapter,
                            key,
                            qty,
                            covered,
                            Decimal(0),
                            StopAction.RESIZE,
                            "stop quantity exceeds the position; shrink it or it can flip the book",
                        )
                    )
                    continue
                unprotected = size - covered
                if unprotected == 0:
                    self._since.pop(ident, None)
                    results.append(
                        StopAudit(
                            adapter, key, qty, covered, Decimal(0), StopAction.OK, "protected"
                        )
                    )
                    continue
                since = self._since.setdefault(ident, now)
                overdue = now - since > self._grace
                results.append(
                    StopAudit(
                        adapter,
                        key,
                        qty,
                        covered,
                        unprotected,
                        StopAction.FLATTEN if overdue else StopAction.ALERT,
                        f"{unprotected} of {size} unprotected for {now - since}"
                        + ("; flatten" if overdue else "; waiting for the stop to be placed"),
                        since,
                    )
                )
            for ident, record in list(self._stops.items()):
                if ident not in seen:
                    results.append(
                        StopAudit(
                            record.adapter,
                            record.instrument_key,
                            Decimal(0),
                            record.quantity,
                            Decimal(0),
                            StopAction.RESIZE,
                            "stop left over for a flat position; cancel it",
                        )
                    )
        return results


# ---------------------------------------------------------------------- synthetic stops
class GapMode(StrEnum):
    MARKET = "market"
    LIMIT_WITH_OFFSET = "limit_with_offset"  # illiquid instruments


class StopPolicy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    trailing_amount: PosDec | None = None
    trailing_atr_multiple: PosDec | None = None
    time_stop_seconds: int | None = Field(default=None, ge=1)
    gap_mode: GapMode = GapMode.MARKET
    limit_offset_ticks: int = Field(default=5, ge=1)


@dataclass(frozen=True)
class SyntheticStop:
    protects: Side  # BUY = protects a long position
    stop_price: Decimal
    opened_at: datetime
    best_price: Decimal  # highest seen for a long, lowest for a short


@dataclass(frozen=True)
class ExitInstruction:
    order_type: OrderType
    limit_price: Decimal | None
    reason: str


def trail_stop(
    stop: SyntheticStop, price: Decimal, policy: StopPolicy, atr: Decimal | None = None
) -> SyntheticStop:
    """Move a trailing stop with favourable prices.  It never loosens."""
    long = stop.protects is Side.BUY
    best = max(stop.best_price, price) if long else min(stop.best_price, price)
    distance: Decimal | None = policy.trailing_amount
    if policy.trailing_atr_multiple is not None and atr is not None:
        atr_distance = policy.trailing_atr_multiple * atr
        distance = atr_distance if distance is None else min(distance, atr_distance)
    if distance is None:
        return replace(stop, best_price=best)
    candidate = best - distance if long else best + distance
    tighter = max(stop.stop_price, candidate) if long else min(stop.stop_price, candidate)
    return replace(stop, stop_price=tighter, best_price=best)


def check_synthetic_stop(
    stop: SyntheticStop,
    *,
    price: Decimal,
    now: datetime,
    policy: StopPolicy,
    session_open_price: Decimal | None = None,
    tick: Decimal | None = None,
) -> ExitInstruction | None:
    """Should the position be exited now, and how?"""
    long = stop.protects is Side.BUY
    if policy.time_stop_seconds is not None and now - stop.opened_at >= timedelta(
        seconds=policy.time_stop_seconds
    ):
        return ExitInstruction(OrderType.MARKET, None, "time stop")
    if session_open_price is not None:
        gapped = (
            session_open_price < stop.stop_price if long else session_open_price > stop.stop_price
        )
        if gapped:
            if policy.gap_mode is GapMode.MARKET or tick is None:
                return ExitInstruction(OrderType.MARKET, None, "gap through stop: exit at market")
            offset = tick * policy.limit_offset_ticks
            limit = session_open_price - offset if long else session_open_price + offset
            return ExitInstruction(OrderType.LIMIT, limit, "gap through stop: limit with offset")
    triggered = price <= stop.stop_price if long else price >= stop.stop_price
    if triggered:
        return ExitInstruction(OrderType.MARKET, None, "stop triggered")
    return None
