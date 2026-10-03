"""Session-specific behaviour (SPEC §9; bug classes #15, #17, #21).

* **MIS (India intraday)**: positions are closed ``mis_exit_buffer`` before the broker's auto
  square-off (no penalty).
* **Derivatives expiry**: positions are closed ``expiry_close_days`` before expiry; India *stock*
  F&O (physical settlement) ``physical_settlement_close_days`` before.
* **Broker session/token expiry**: alert early, then block new entries (exits and native stops
  stay alive) before the session lapses.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from bot.brokers.base import AdapterError
from bot.core.enums import AssetClass, OrderStatus, ProductType
from bot.markets import RulePackRegistry
from bot.markets.pack import DataDrivenRulePack
from bot.oms.manager import OrderManager
from bot.risk.alerts import AlertLevel

__all__ = ["INDIA_INDEX_UNDERLYINGS", "SessionReport", "SessionWatcher"]

INDIA_INDEX_UNDERLYINGS = frozenset(
    {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"}
)
_INDIA = ("XNSE", "XBOM")
_DERIVATIVES = (AssetClass.FUTURE, AssetClass.OPTION)


@dataclass
class SessionReport:
    mis_exits: list[str] = field(default_factory=list)
    expiry_exits: list[str] = field(default_factory=list)
    token_alerts: list[str] = field(default_factory=list)
    entries_blocked: list[str] = field(default_factory=list)


class SessionWatcher:
    def __init__(
        self,
        manager: OrderManager,
        registry: RulePackRegistry,
        *,
        index_underlyings: Collection[str] = INDIA_INDEX_UNDERLYINGS,
        broker_ids: Mapping[str, str] | None = None,
    ) -> None:
        self.m = manager
        self.registry = registry
        self.index_underlyings = frozenset(index_underlyings)
        self.broker_ids = dict(broker_ids or {})  # adapter name -> the broker id used in MIS rules
        self._alerted: set[tuple[str, int]] = set()

    def _pack(self, exchange: str) -> DataDrivenRulePack | None:
        pack = self.registry.pack_for_exchange(exchange)
        return pack if isinstance(pack, DataDrivenRulePack) else None

    def _exit_pending(self, adapter: str, key: str) -> bool:
        return any(
            o.instrument.key == key
            and o.status
            in (
                OrderStatus.SUBMITTING,
                OrderStatus.ACKNOWLEDGED,
                OrderStatus.PARTIALLY_FILLED,
                OrderStatus.UNKNOWN,
            )
            for _, o in self.m.store.orders_of_kind("exit", adapter)
        )

    async def tick(self) -> SessionReport:
        report = SessionReport()
        await self._mis(report)
        await self._expiry(report)
        await self._tokens(report)
        return report

    async def _mis(self, report: SessionReport) -> None:
        now = self.m.clock.now()
        for pos in self.m.store.positions():
            if pos.product != ProductType.MIS.value:
                continue
            spec = self.m.spec_for(pos.instrument_key)
            pack = self._pack(spec.instrument.exchange) if spec else None
            if spec is None or pack is None:
                continue
            left = pack.minutes_to_mis_square_off(
                spec.instrument.exchange, self.broker_ids.get(pos.adapter, pos.adapter), now
            )
            if left is None or left > Decimal(self.m.config.mis_exit_buffer.total_seconds()) / 60:
                continue
            if self._exit_pending(pos.adapter, pos.instrument_key):
                continue
            await self.m.exit_position(
                pos.adapter,
                pos.instrument_key,
                reason=f"MIS square-off in {max(left, Decimal(0)):.0f} min",
            )
            report.mis_exits.append(pos.instrument_key)

    async def _expiry(self, report: SessionReport) -> None:
        now = self.m.clock.now()
        for pos in self.m.store.positions():
            spec = self.m.spec_for(pos.instrument_key)
            inst = spec.instrument if spec else None
            if inst is None or inst.expiry is None or inst.asset_class not in _DERIVATIVES:
                continue
            if self.m.spreads.covers(pos.adapter, pos.instrument_key):
                continue  # spreads close as a pair, short first, before expiry (spreads.py)
            pack = self._pack(inst.exchange)
            today = pack.local_date(inst.exchange, now) if pack else now.date()
            physical = (
                inst.exchange in _INDIA
                and (inst.underlying or "").upper() not in self.index_underlyings
            )
            close_days = (
                self.m.config.physical_settlement_close_days
                if physical
                else self.m.config.expiry_close_days
            )
            if (inst.expiry - today).days > close_days or self._exit_pending(
                pos.adapter, pos.instrument_key
            ):
                continue
            why = "physical settlement" if physical else "expiry"
            await self.m.exit_position(
                pos.adapter,
                pos.instrument_key,
                reason=f"{why} on {inst.expiry}: closing {close_days} day(s) before",
            )
            report.expiry_exits.append(pos.instrument_key)

    async def _tokens(self, report: SessionReport) -> None:
        now = self.m.clock.now()
        for name, handle in self.m.handles.items():
            try:
                health = await handle.adapter.health()
            except AdapterError:
                continue
            handle.restart_window = health.restart_window
            if health.restart_window:
                handle.entries_blocked = "broker restart window: new orders wait until it ends"
                report.entries_blocked.append(name)
                continue
            if handle.entries_blocked and handle.entries_blocked.startswith(
                "broker restart window"
            ):
                handle.entries_blocked = None  # the window is over
            expires = health.session_expires_at
            if expires is None:
                handle.entries_blocked = None
                continue
            left = expires - now
            if left > self.m.config.token_block_before:
                handle.entries_blocked = None  # a fresh login: lift the block
            for i, threshold in enumerate(sorted(self.m.config.token_alert_before, reverse=True)):
                if left <= threshold and (name, i) not in self._alerted:
                    self._alerted.add((name, i))
                    self.m.alert(
                        AlertLevel.WARNING,
                        "oms.session_expiring",
                        f"{name}: broker session expires in {max(left, timedelta(0))}",
                        adapter=name,
                    )
                    report.token_alerts.append(name)
            if left <= self.m.config.token_block_before:
                if handle.entries_blocked is None:
                    self.m.alert(
                        AlertLevel.CRITICAL,
                        "oms.session_blocked",
                        f"{name}: session {'expired' if left <= timedelta(0) else 'expiring'}: "
                        "new orders blocked, stops stay live",
                        adapter=name,
                    )
                handle.entries_blocked = "broker session expiring or expired: log in again"
                report.entries_blocked.append(name)
            else:
                self._alerted = {
                    a
                    for a in self._alerted
                    if a[0] != name or left <= max(self.m.config.token_alert_before)
                }
