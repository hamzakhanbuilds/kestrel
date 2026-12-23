"""The bot's background loops: upkeep, reports, backups, reflection and learning.

Split out of ``bot.runtime.app``.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any

import structlog

from bot.core.backup import BackupError, create_backup
from bot.core.enums import Timeframe
from bot.interfaces.hamza import STRATEGY_ID
from bot.markets.fees import FeeRulesMissingError
from bot.markets.pack import DataDrivenRulePack
from bot.oms import SessionWatcher
from bot.oms.recovery import run_cycle
from bot.risk.alerts import AlertLevel
from bot.runtime.app_state import (
    CORPORATE_ACTION_CHECK_SECONDS,
    EVENT_CALENDAR_WARN_DAYS,
    LEARNING_HISTORY_BARS,
    MASTER_CHECK_SECONDS,
    OUTAGE_CHECK_SECONDS,
    REFLECTION_SECONDS,
    AdapterInstrumentSource,
    AppState,
)
from bot.runtime.corporate import CorporateActionFile, CorporateActionRunner
from bot.runtime.outage import OutageMonitor
from bot.runtime.wiring import _version
from bot.sharing.tester import ShareError, Sharer, build_batches

SHARE_INTERVAL_SECONDS = 60


class MaintenanceLoops(AppState):
    """The bot's background loops: upkeep, reports, backups, reflection and learning."""

    # ------------------------------------------------------------------ maintenance loops
    async def _oms_loop(self) -> None:
        while not self.stop_event.is_set():
            await run_cycle(self.oms)
            if self.baskets is not None:
                try:
                    await self.baskets.refresh()
                except Exception as exc:  # following a basket must never stop the OMS cycle
                    self.oms.alert(AlertLevel.WARNING, "runtime.basket_refresh_failed", repr(exc))
            await self.sleep(self.oms.config.reconcile_interval.total_seconds())

    async def _stop_watchdog_loop(self) -> None:
        """The stop watchdog runs well inside its own heartbeat limit, not once per OMS cycle (BUG-051).

        ``oms.stops`` goes silent after ``stop_heartbeat_max_silence`` (10 s) while the OMS cycle runs every
        ``reconcile_interval`` (45 s); the Risk Engine refuses entries *and exits* while a heartbeat is missing,
        so a watchdog that ticked once per cycle left the bot unable to act most of the time.  The tick is the
        real audit (stops against positions), not a bare beat, so a stuck watchdog still shows as silence."""
        interval = self.oms.config.stop_heartbeat_max_silence.total_seconds() / 4
        while not self.stop_event.is_set():
            try:
                await self.oms.protection.tick()
            except Exception as exc:  # one failed pass is reported; the next one is soon
                self.oms.alert(AlertLevel.WARNING, "runtime.stop_watchdog_failed", repr(exc))
            await self.sleep(interval)

    async def _session_loop(self) -> None:
        watcher = SessionWatcher(self.oms, self.registry)
        while not self.stop_event.is_set():
            await watcher.tick()
            await self.sleep(30)

    def _watch_event_calendar(self) -> None:
        """Once a day: warn while the event calendar nears its end, and say so when it has ended
        (the Risk Engine then refuses new entries; DECISIONS 94)."""
        cal, today = self.events, self.clock.now().date()
        if self._calendar_checked == today:
            return
        self._calendar_checked = today
        self._watch_fee_rules(today)
        if cal is None:
            return
        until = cal.valid_until
        problem = getattr(cal, "problem", None)
        if problem:
            self.oms.alert(AlertLevel.WARNING, "runtime.events_file_ignored", problem)
        if until is None:
            return
        if today > until:
            self.oms.alert(
                AlertLevel.CRITICAL,
                "runtime.event_calendar_ended",
                f"the event calendar ended on {until.isoformat()}: new entries are refused until "
                "it is updated (install the current release or extend data/events.yaml)",
            )
        elif (until - today).days < EVENT_CALENDAR_WARN_DAYS:
            self.oms.alert(
                AlertLevel.WARNING,
                "runtime.event_calendar_ending",
                f"the event calendar ends on {until.isoformat()}; install the next release before "
                "then or new entries will stop",
            )

    def _watch_fee_rules(self, today: date) -> None:
        """Once a day: fee data that ends soon (orders stop when no rates apply)."""
        seen: set[str] = set()
        for instruments in self.instruments.values():
            for inst in instruments:
                pack = self.registry.pack_for_exchange(inst.exchange)
                if not isinstance(pack, DataDrivenRulePack) or pack.pack_id in seen:
                    continue
                seen.add(pack.pack_id)
                try:
                    until = pack.fees_covered_until(today)
                except FeeRulesMissingError as exc:
                    self.oms.alert(AlertLevel.CRITICAL, "runtime.fee_rules_ended", str(exc))
                    continue
                except LookupError:
                    continue
                if until is not None and (until - today).days < EVENT_CALENDAR_WARN_DAYS:
                    self.oms.alert(
                        AlertLevel.WARNING,
                        "runtime.fee_rules_ending",
                        f"{pack.pack_id} fee rules end on {until.isoformat()}; orders there stop "
                        "then: install the next release",
                    )

    async def _alert_rule_loop(self) -> None:
        while not self.stop_event.is_set():
            self._watch_event_calendar()
            await self.sleep(60)
            try:
                pnl = await self.plane.pnl()
                state = self.system.breaker_state(self.clock.now().date())
                drawdown: Decimal | None = None
                daily: Decimal | None = None
                if pnl.equity is not None and state.high_water_mark:
                    drawdown = max(
                        Decimal(0),
                        (state.high_water_mark - pnl.equity) / state.high_water_mark * 100,
                    )
                if pnl.equity is not None and state.day_start_equity:
                    daily = max(
                        Decimal(0),
                        (state.day_start_equity - pnl.equity) / state.day_start_equity * 100,
                    )
                for rule in self.plane.evaluate_alert_rules(
                    drawdown_pct=drawdown, daily_loss_pct=daily
                ):
                    await self.notifier.send(
                        AlertLevel.WARNING,
                        f"Alert: {rule.kind}",
                        f"{rule.kind} reached {rule.threshold}",
                        code=f"rule.{rule.rule_id}",
                    )
            except Exception as exc:
                self.oms.alert(AlertLevel.WARNING, "runtime.alert_rules_failed", type(exc).__name__)

    async def refresh_master(self) -> list[str]:
        """Load today's instrument files when the day changes (SPEC §4.3, bug class #6) and apply what
        changed; while any required file is out of date, new entries stop.  Returns the keys changed."""
        today = self.clock.now().date()
        for name, adapter in self.adapters.items():
            try:
                outcome = await self.master.refresh(AdapterInstrumentSource(adapter), today=today)
            except Exception as exc:  # a broken download is a stale master, not a crash
                self.oms.alert(
                    AlertLevel.WARNING, "runtime.instrument_master_failed", f"{name}: {exc!r}"
                )
                continue
            if not outcome.ok:
                self.oms.alert(
                    AlertLevel.WARNING,
                    "runtime.instrument_master_failed",
                    f"{name}: {outcome.detail}",
                )
        status = self.master.status(list(self.adapters), today=today)
        block = None if status.ok else "instrument data out of date: " + "; ".join(status.details)
        if block != self.master_block:
            self.oms.alert(
                AlertLevel.CRITICAL if block else AlertLevel.INFO,
                "runtime.instrument_master_stale" if block else "runtime.instrument_master_fresh",
                block or "today's instrument data is loaded: new entries allowed again",
            )
        self.master_block = block
        changed: list[str] = []
        for key, old in list(self.runner.specs.items()):
            new = self.master.get(key)
            if new is None:
                self.runner.specs.pop(key, None)  # expired or delisted: no new entries
                self.oms.alert(
                    AlertLevel.WARNING,
                    "runtime.instrument_gone",
                    f"{key} is no longer in today's instrument files: no new entries "
                    "(an open position keeps its stop and can still be closed)",
                )
                changed.append(key)
                continue
            if new != old:
                diffs = [
                    f"{f}: {getattr(old, f)} -> {getattr(new, f)}"
                    for f in (
                        "lot_size",
                        "tick_table",
                        "freeze_quantity",
                        "multiplier",
                        "instrument",
                    )
                    if getattr(old, f, None) != getattr(new, f, None)
                ]
                self.oms.specs[key] = new
                self.runner.specs[key] = new
                self.oms.alert(
                    AlertLevel.WARNING if diffs else AlertLevel.INFO,
                    "runtime.instrument_changed",
                    f"{key} changed in today's instrument files"
                    + (f": {', '.join(diffs)}" if diffs else ""),
                )
                changed.append(key)
        return changed

    async def _master_loop(self) -> None:
        while not self.stop_event.is_set():
            await self.sleep(MASTER_CHECK_SECONDS)
            try:
                await self.refresh_master()
            except Exception as exc:
                self.oms.alert(
                    AlertLevel.WARNING, "runtime.instrument_master_failed", type(exc).__name__
                )

    async def _corporate_action_loop(self) -> None:
        sources: list[Any] = [
            CorporateActionFile(Path(self.config.data_dir) / "corporate_actions.yaml")
        ]
        sources += [
            fn
            for adapter in self.adapters.values()
            if (fn := getattr(adapter, "corporate_actions", None)) is not None
        ]
        runner = CorporateActionRunner(self.oms, self.bars, sources)
        while not self.stop_event.is_set():
            await runner.tick()
            await self.sleep(CORPORATE_ACTION_CHECK_SECONDS)

    async def _outage_loop(self) -> None:
        async def flatten(reason: str) -> Any:
            return await self.plane.flatten(by="outage-monitor", source="system", reason=reason)

        monitor = OutageMonitor(
            self.system.heartbeats,
            self.system.alerts,
            self.clock,
            markets_open=self.markets_open,
            flatten=flatten,
        )
        while not self.stop_event.is_set():
            await monitor.tick()
            await self.sleep(OUTAGE_CHECK_SECONDS)

    async def _telemetry_loop(self) -> None:
        from bot.runtime.update_cmd import post_https  # noqa: PLC0415
        from bot.telemetry import TelemetryReporter  # noqa: PLC0415

        cfg = self.config.telemetry
        reporter = TelemetryReporter(
            enabled=cfg.enabled,
            endpoint=cfg.endpoint,
            interval=timedelta(hours=cfg.interval_hours),
            state_file=Path(self.config.data_dir) / "telemetry_state.json",
            clock=self.clock,
            version=_version,
            adapters=lambda: [b.adapter for b in self.config.brokers],
            alert_codes=lambda: [a.code for a in getattr(self.system.alerts, "alerts", [])],
            post=post_https,
        )
        while not self.stop_event.is_set():
            await asyncio.to_thread(reporter.send_if_due)
            await self.sleep(3600)

    async def share_once(self) -> int:
        """Send the closed trades not yet sent, if this install opted in (``bot share on``).  A failure is logged, never raised:
        sharing cannot affect trading."""
        sharer = Sharer(self.config.data_dir, clock=self.clock)
        consent = sharer.consent()
        if consent is None:
            return 0
        try:
            trades = consent.unsent(self.journal.trades(since=consent.floor(self.mode)), self.mode)
            batches, _ = build_batches(trades, self.mode)
            return await asyncio.to_thread(sharer.send, consent, batches)
        except ShareError as exc:
            structlog.get_logger(__name__).warning("sharing.not_sent", reason=str(exc))
        except Exception as exc:
            structlog.get_logger(__name__).warning("sharing.failed", error=type(exc).__name__)
        return 0

    async def _sharing_loop(self) -> None:
        while not self.stop_event.is_set():
            await self.share_once()
            await self.sleep(SHARE_INTERVAL_SECONDS)

    def backup_directory(self) -> Path:
        return Path(self.config.backup.directory or Path(self.config.data_dir) / "backups")

    async def backup_once(self) -> Path | None:
        """One encrypted backup of every database (G-02).  Failures alert; they never touch trading."""
        if self.backup_passphrase is None:
            return None
        try:
            made = await asyncio.to_thread(
                create_backup,
                Path(self.config.data_dir),
                self.backup_directory(),
                self.backup_passphrase.reveal(),
                now=self.clock.now(),
                keep=self.config.backup.keep,
            )
        except (BackupError, OSError) as exc:
            self.oms.alert(AlertLevel.CRITICAL, "runtime.backup_failed", str(exc))
            return None
        self.oms.alert(
            AlertLevel.INFO, "runtime.backup_made", f"{made.name} ({made.stat().st_size} bytes)"
        )
        return made

    async def _backup_loop(self) -> None:
        while not self.stop_event.is_set():
            now = self.clock.now()
            if now.hour >= self.config.backup.hour_utc and self._backup_day != now.date():
                self._backup_day = (
                    now.date()
                )  # one attempt a day; a failure alerts and waits for tomorrow
                await self.backup_once()
            await self.sleep(300)

    async def _report_loop(self) -> None:
        sent: date | None = None
        hour = self.config.telegram.daily_report_hour_utc
        while not self.stop_event.is_set():
            now = self.clock.now()
            if (
                hour is not None
                and now.hour == hour
                and sent != now.date()
                and self.telegram is not None
            ):
                sent = now.date()
                await self.telegram.daily_report()
                if now.weekday() == 4:
                    await self.telegram.weekly_report()
                if (now + timedelta(days=1)).month != now.month:  # the last day of the month
                    await self.telegram.monthly_report()
            await self.sleep(300)

    async def reflect_once(self) -> int:
        """SPEC §12.2: a lesson for every trade closed since the last pass, and the day's summary
        once a day (sent to the customer).  Returns the lessons written.  Never affects trading."""
        ai = self.ai
        if ai is None:
            return 0
        marker = self.journal.get_state("runtime.reflected_until")
        since = datetime.fromisoformat(marker[0]["at"]) if marker else self.clock.now()
        written, newest = 0, since
        for trade in self.journal.trades(since=since):
            if trade.closed_at <= since:
                continue
            if trade.strategy_id == STRATEGY_ID:  # the desk writes and counts its own
                newest = max(newest, trade.closed_at)
                continue
            if await ai.reflection.reflect_trade(trade) is not None:
                written += 1
            newest = max(newest, trade.closed_at)
        self.journal.put_state("runtime.reflected_until", {"at": newest.isoformat()})
        now = self.clock.now()
        hour = int(self.config.ai.get("daily_summary_hour_utc", 21))
        if now.hour >= hour and self._summary_day != now.date():
            self._summary_day = now.date()
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            todays = list(self.journal.trades(since=start))
            stats = {
                "date": now.date().isoformat(),
                "closed_trades": len(todays),
                "net_pnl_base": format(sum((t.pnl_base.amount for t in todays), Decimal(0)), "f"),
                "winners": sum(1 for t in todays if t.pnl_base.amount > 0),
                "open_positions": len(self.oms.positions()),
            }
            text = await ai.reflection.daily_summary(stats)
            if text:
                await self.notifier.send(
                    AlertLevel.INFO, "Daily summary", text, code="ai.daily_summary"
                )
        return written

    async def _reflection_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                await self.reflect_once()
            except Exception as exc:  # lessons are optional; trading is not
                self.oms.alert(AlertLevel.WARNING, "runtime.reflection_failed", type(exc).__name__)
            await self.sleep(REFLECTION_SECONDS)

    async def _act_on_nightly(self, report: Any) -> None:
        """Tell the customer what the nightly analysis decided, and pause a strategy that was
        demoted with no earlier version to fall back to (BUG-042)."""
        for strategy, why in getattr(report, "flags", {}).items():
            self.oms.alert(AlertLevel.WARNING, "learning.negative_expectancy", f"{strategy}: {why}")
        for demotion in getattr(report, "demotions", []):
            if not demotion.needs_pause:
                continue
            try:
                self.plane.pause(
                    demotion.strategy_id,
                    by="learning-loop",
                    source="system",
                    reason=f"auto-demotion with no earlier good version: {demotion.reason}",
                )
            except Exception as exc:
                self.oms.alert(
                    AlertLevel.CRITICAL,
                    "learning.pause_failed",
                    f"{demotion.strategy_id} should be paused ({demotion.reason}) but: {exc}",
                )

    async def load_learning_history(self) -> int:
        """Fetch the history the weekly re-optimisation backtests on: up to ``LEARNING_HISTORY_BARS``
        bars of each strategy's timeframe per instrument, from its broker.  Returns the bars loaded."""
        loaded = 0
        now = self.clock.now()
        for s in self.config.strategies:
            if not s.enabled:
                continue
            try:
                tf = Timeframe(s.timeframe)
            except ValueError:
                continue
            adapter = s.broker or next(iter(self.adapters), None)
            handle = self.oms.handles.get(adapter or "")
            if handle is None:
                continue
            for key in s.instruments:
                spec = self.oms.spec_for(key)
                if spec is None:
                    continue
                try:
                    bars = await handle.call(
                        partial(
                            handle.adapter.history,
                            spec.instrument,
                            tf,
                            now - tf.duration * LEARNING_HISTORY_BARS * 2,
                            now,
                        ),
                        op="history",
                    )
                except Exception as exc:
                    self.oms.alert(
                        AlertLevel.WARNING,
                        "learning.history_failed",
                        f"{key}: {type(exc).__name__}",
                    )
                    continue
                self.learning_history[key] = list(bars)[-LEARNING_HISTORY_BARS:]
                loaded += len(self.learning_history[key])
        return loaded

    async def _learning_loop(self) -> None:
        loop = self.learning
        assert loop is not None
        cfg = self.config.learning
        hour = int(cfg.get("nightly_hour_utc", 22))
        done: dict[str, date] = {}
        while not self.stop_event.is_set():
            now = self.clock.now()
            if now.hour >= hour and done.get("nightly") != now.date():
                done["nightly"] = now.date()
                nightly = await asyncio.to_thread(loop.run_nightly, now)
                await self._act_on_nightly(nightly)
                if now.weekday() == 6 and done.get("weekly") != now.date():
                    done["weekly"] = now.date()
                    await self.load_learning_history()
                    await asyncio.to_thread(loop.run_weekly, now)
                if now.day == 1 and done.get("monthly") != now.date():
                    done["monthly"] = now.date()
                    await loop.run_monthly(now)
            await self.sleep(600)
