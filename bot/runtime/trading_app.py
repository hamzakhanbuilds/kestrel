"""The running bot: preflight inputs, start-up, the loops it starts and shutdown.

Split out of ``bot.runtime.app``.
"""

from __future__ import annotations

import contextlib
from functools import partial
from pathlib import Path
from typing import Any

from bot.brokers.base import AdapterError
from bot.compliance.retention import check_retention
from bot.core.enums import Mode, Timeframe
from bot.interfaces.modes import (
    StartupBlockedError,
)
from bot.interfaces.preflight import PreflightInputs
from bot.interfaces.tls import ensure_self_signed_certificate
from bot.risk.alerts import AlertLevel
from bot.runtime import feeds
from bot.runtime.app_state import (
    ACCOUNT_REFRESH_SECONDS,
    AdapterInstrumentSource,
    StartResult,
)
from bot.runtime.maintenance import MaintenanceLoops
from bot.runtime.wiring import (
    _public_ip,
    _unchecked,
)


class TradingApp(MaintenanceLoops):
    # ------------------------------------------------------------------ preflight inputs
    def preflight_inputs(self) -> PreflightInputs:
        cfg = self.config
        licenses = self.licenses
        expected = {b.name: b.account_id for b in cfg.brokers if b.account_id}
        static = {b.name: b.static_ip for b in cfg.brokers if b.static_ip}

        async def dashboard_up() -> bool:
            status = self.supervisor.status().get("dashboard")
            return bool(
                self.dashboard is not None
                and status is not None
                and status.state in ("running", "backoff")
            )

        async def telegram_up() -> bool:
            return self.telegram is not None and await self.telegram.reachable()

        async def public_ip() -> str | None:
            return await _public_ip()

        return PreflightInputs(
            clock=self.clock,
            journal=self.journal,
            data_dir=Path(cfg.data_dir),
            adapters=self.adapters,
            expected_accounts=expected,
            instruments=self.instruments,
            last_quote=self.quotes.get,
            freshness=self.guard,
            clock_check=lambda: self.clock_state.check or _unchecked(),
            reconciliation=lambda: self.system.reconciliation.flagged,
            load_limits=self.system.limits_source.current,
            public_ip=public_ip,
            static_ips=static,
            master_status=lambda: self.master.status(list(self.adapters)),
            registry=self.registry,
            kill_switch_channels={"dashboard": dashboard_up, "telegram": telegram_up},
            license_gate=(lambda: licenses.entry_gate(Mode.LIVE, self.clock.now()))
            if licenses
            else None,
            min_free_mb=cfg.retention.min_free_disk_mb,
            min_free_percent=cfg.retention.min_free_disk_percent,
            event_calendar=self.events,
        )

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> StartResult:
        result = StartResult(False, self.mode)
        self.sink.bind()  # alerts raised in worker threads (the nightly learning run) must still reach the customer
        for name, adapter in self.adapters.items():
            try:
                await adapter.connect()
            except AdapterError as exc:
                self.oms.alert(AlertLevel.CRITICAL, "runtime.connect_failed", f"{name}: {exc}")
                result.notes.append(f"{name} did not connect: {exc}")
        retention = check_retention(self.config, self.journal, self.clock.now())
        for problem in retention.problems:
            self.oms.alert(AlertLevel.CRITICAL, "runtime.retention", problem)
            result.notes.append(problem)
        await self._load_specs(result)
        startup = await self.oms.start()
        result.recovery_ready = bool(getattr(startup, "ready", False))
        if self.baskets is not None:
            self.baskets.recover()  # open multi-account trades are followed again; an unsent leg is never sent now
        await self._start_surfaces()
        self._start_feeds()
        await self._warm_up()
        try:
            mode, report = await self.gate.authorize_start()
        except StartupBlockedError as exc:
            result.preflight, result.blocked = exc.report, exc.report.as_text()
            self.oms.alert(
                AlertLevel.CRITICAL,
                "runtime.preflight_failed",
                "live trading is blocked:\n" + exc.report.as_text(),
            )
            if self.telegram is not None:
                await self.telegram.push(
                    "LIVE START BLOCKED by the preflight:\n" + exc.report.as_text()
                )
            return result
        result.mode, result.preflight = mode, report
        if not result.recovery_ready:
            result.blocked = (
                "start-up recovery did not finish cleanly: resolve the reconciliation alerts first"
            )
            self.oms.alert(AlertLevel.CRITICAL, "runtime.recovery_incomplete", result.blocked)
            return result
        await self._seed_history()
        self._start_trading_loops()
        self.trading = True
        result.trading = True
        return result

    async def _load_specs(self, result: StartResult) -> None:
        today = self.clock.now().date()
        wanted = {key for keys in (b.instruments for b in self.config.brokers) for key in keys}
        for name, adapter in self.adapters.items():
            refreshed = await self.master.refresh(AdapterInstrumentSource(adapter), today=today)
            if not refreshed.ok:
                result.notes.append(f"{name}: instrument master: {refreshed.detail}")
        for key in sorted(wanted | {k for b in self.config.strategies for k in b.instruments}):
            spec = self.master.get(key)
            if spec is None:
                result.notes.append(
                    f"instrument {key} is not in the instrument master and will not trade"
                )
                continue
            self.oms.specs[key] = spec
            self.runner.specs[key] = spec
        for name in self.adapters:
            self.instruments[name] = [
                self.oms.specs[k].instrument for k in self._keys_for(name) if k in self.oms.specs
            ]

    def _keys_for(self, adapter: str) -> list[str]:
        keys = [k for b in self.config.brokers if b.name == adapter for k in b.instruments]
        keys += [
            k
            for s in self.config.strategies
            if (s.broker or adapter) == adapter
            for k in s.instruments
        ]
        return list(dict.fromkeys(keys))

    async def _start_surfaces(self) -> None:
        cfg = self.config
        if self.control is not None:
            await self.control.start()
        if self.dashboard is not None:
            self.supervisor.spawn("dashboard", self._serve_dashboard)
        if self.telegram is not None:
            self.supervisor.spawn("telegram", partial(self.telegram.poll_forever, self.stop_event))
            if cfg.telegram.daily_report_hour_utc is not None:
                self.supervisor.spawn("reports", self._report_loop)
        self.supervisor.spawn("alert-rules", self._alert_rule_loop)
        self.supervisor.spawn("outages", self._outage_loop)
        if cfg.backup.enabled:
            if self.backup_passphrase is None:
                self.oms.alert(
                    AlertLevel.WARNING,
                    "runtime.backup_unconfigured",
                    "backups are enabled but the secret backup_passphrase is not set: no backup will be made",
                )
            else:
                self.supervisor.spawn("backups", self._backup_loop)
        if self.ai is not None:
            self.supervisor.spawn("reflection", self._reflection_loop)
        # idle until the owner runs `bot share on`; checked each time so no restart is needed
        self.supervisor.spawn("sharing", self._sharing_loop)
        if cfg.telemetry.enabled:  # opt-in only: nothing is spawned, stored or sent otherwise
            self.supervisor.spawn("telemetry", self._telemetry_loop)

    async def _serve_dashboard(self) -> None:
        import uvicorn  # noqa: PLC0415

        d = self.config.dashboard
        kwargs: dict[str, Any] = {"host": d.host, "port": d.port, "log_level": "warning"}
        if d.tls_cert and d.tls_key:
            kwargs.update(ssl_certfile=str(d.tls_cert), ssl_keyfile=str(d.tls_key))
        elif d.allow_insecure_loopback and d.host in ("127.0.0.1", "::1", "localhost"):
            pass
        else:
            cert, key = ensure_self_signed_certificate(Path(self.config.data_dir) / "tls")
            kwargs.update(ssl_certfile=str(cert), ssl_keyfile=str(key))

        class _Server(uvicorn.Server):
            def install_signal_handlers(
                self,
            ) -> None:  # the app owns signals; uvicorn must not take them over
                return None

        await _Server(uvicorn.Config(self.dashboard, **kwargs)).serve()

    def _start_feeds(self) -> None:
        s, cfg = self.supervisor, self.config
        s.spawn(
            "accounts",
            partial(
                feeds.refresh_accounts,
                self.oms,
                self.accounts,
                self.clock,
                interval=ACCOUNT_REFRESH_SECONDS,
                sleep=self.sleep,
                stop=self.stop_event,
            ),
        )
        s.spawn(
            "clock",
            partial(
                feeds.watch_clock,
                self.clock_state,
                self.oms,
                self.clock,
                cfg.clock.ntp_servers,
                cfg.clock.max_drift_ms,
                check=self.ntp,
                sleep=self.sleep,
                stop=self.stop_event,
            ),
        )
        for name in self.adapters:
            s.spawn(
                f"fills:{name}",
                partial(
                    feeds.pump_fills,
                    self.oms,
                    name,
                    self.clock,
                    rng=self.rng,
                    sleep=self.sleep,
                    stop=self.stop_event,
                ),
            )
            s.spawn(
                f"quotes:{name}",
                partial(
                    feeds.pump_quotes,
                    self.oms,
                    name,
                    self.instruments.get(name, []),
                    self.guard,
                    self.quotes,
                    self.clock,
                    rng=self.rng,
                    sleep=self.sleep,
                    stop=self.stop_event,
                ),
            )
        s.spawn("oms-cycle", self._oms_loop)
        s.spawn("stop-watchdog", self._stop_watchdog_loop)
        s.spawn("corporate-actions", self._corporate_action_loop)
        s.spawn("instrument-master", self._master_loop)
        s.spawn("sessions", self._session_loop)

    def _start_trading_loops(self) -> None:
        for name in self.adapters:
            for tf in sorted(self.timeframes.get(name, {Timeframe.D1}), key=lambda t: t.value):
                self.supervisor.spawn(
                    f"bars:{name}:{tf.value}",
                    partial(
                        feeds.poll_bars,
                        self.oms,
                        name,
                        self.instruments.get(name, []),
                        tf,
                        self.runner,
                        self.clock,
                        interval=self.bar_poll_seconds,
                        sleep=self.sleep,
                        stop=self.stop_event,
                    ),
                )
        if self.learning is not None:
            self.supervisor.spawn("learning", self._learning_loop)
        self.supervisor.spawn("hamza", self._hamza_loop)

    async def _hamza_loop(self) -> None:
        """Run the Hamza desk: it trades only while a person has it switched on."""
        while not self.stop_event.is_set():
            if self.plane.hamza is not None:  # one can be connected from the dashboard later
                await self.plane.hamza.tick()
            await self.sleep(5)

    async def _warm_up(self) -> None:
        """Give the feeds a moment to deliver a first quote and account snapshot before the preflight looks for them."""
        waited = 0.0
        while waited < self.warmup_seconds:
            have_accounts = set(self.accounts.adapters()) >= set(self.adapters)
            have_quotes = all(
                self.quotes.get(i.key) is not None for v in self.instruments.values() for i in v
            )
            if have_accounts and have_quotes:
                return
            await self.sleep(0.5)
            waited += 0.5

    async def _seed_history(self) -> None:
        now = self.clock.now()
        for name, handle in self.oms.handles.items():
            for tf in self.timeframes.get(name, {Timeframe.D1}):
                for inst in self.instruments.get(name, []):
                    try:
                        bars = await handle.call(
                            partial(
                                handle.adapter.history,
                                inst,
                                tf,
                                now - tf.duration * self.history_bars * 2,
                                now,
                            ),
                            op="history",
                        )
                    except Exception as exc:
                        self.oms.alert(
                            AlertLevel.WARNING,
                            "runtime.history_failed",
                            f"{inst.symbol}: {type(exc).__name__}",
                        )
                        continue
                    self.bars.seed(
                        inst.key, [b for b in bars if b.end_ts <= now][-self.history_bars :]
                    )

    # ------------------------------------------------------------------ shutdown
    async def stop(self) -> None:
        """Stop trading and every loop.  Positions are left open with their protective stops at the broker."""
        self.trading = False
        self.stop_event.set()
        await self.supervisor.stop()
        if self.control is not None:
            await self.control.stop()
        for adapter in self.adapters.values():
            with contextlib.suppress(Exception):
                await adapter.disconnect()
        await self.sink.drain()

    async def run_until_stopped(self) -> StartResult:
        result = await self.start()
        await self.stop_event.wait()
        await self.stop()
        return result
