"""The feeds (fills, quotes, bars, accounts, clock) and the whole bot assembled by ``build_app`` on the paper simulator."""

from __future__ import annotations

import asyncio
import logging
import random
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from bot.brokers.base import AdapterError, TransientError
from bot.brokers.paper import PaperBroker
from bot.core.clock import ClockCheck, FixedClock
from bot.core.config import load_config
from bot.core.enums import Mode, Timeframe
from bot.core.market import Quote
from bot.data.freshness import FreshnessGuard
from bot.interfaces.brain_setup import BrainSetup
from bot.interfaces.control_socket import ControlClient, socket_path
from bot.oms import OmsConfig
from bot.risk.alerts import AlertLevel
from bot.runtime import feeds
from bot.runtime.app import BuildError, TradingApp, build_app
from bot.runtime.runner import StrategyBinding
from bot.runtime.state import AccountBook, ClockState, QuoteBook
from tests.ai.fakes import FakeLlm
from tests.oms.rig import ADAPTER, Rig
from tests.risk.harness import NOW, aapl
from tests.runtime.conftest import KEY, Live, Script, bar_at


# ================================================================================ feeds
def test_backoff_has_jitter_a_ceiling_and_never_zero() -> None:
    rng = random.Random(1)
    delays = [feeds.backoff_delay(a, base=1, cap=8, rng=rng) for a in range(30) for _ in range(20)]
    assert (
        all(0.05 <= d <= 8 for d in delays)
        and max(delays) > 4
        and len({round(d, 3) for d in delays}) > 50
    )
    assert feeds.backoff_delay(0, base=1, cap=8, rng=random.Random(2)) <= 1


class Sleeper:
    """Stands in for ``asyncio.sleep``: records delays and stops the loop under test after ``limit`` calls."""

    def __init__(self, stop: asyncio.Event, limit: int) -> None:
        self.stop, self.limit, self.delays = stop, limit, []

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)
        if len(self.delays) >= self.limit:
            self.stop.set()
        await asyncio.sleep(0)


async def test_fills_reconnect_once_after_a_drop_and_catch_up_the_gap(rig: Rig) -> None:
    await rig.start()
    stop = asyncio.Event()
    sleeper = Sleeper(stop, 2)
    attempts: list[str] = []

    async def flaky_stream() -> Any:
        attempts.append("connect")
        if len(attempts) == 1:
            raise TransientError("socket reset")
        await asyncio.sleep(0)
        if False:  # pragma: no cover - makes this an async generator
            yield None

    rig.broker.stream_fills = flaky_stream  # type: ignore[method-assign]
    caught: list[datetime] = []
    original = rig.manager.catch_up_fills

    async def spy(adapter: str, since: datetime) -> Any:
        caught.append(since)
        return await original(adapter, since=since)

    rig.manager.catch_up_fills = spy  # type: ignore[method-assign]
    await asyncio.wait_for(
        feeds.pump_fills(
            rig.manager, ADAPTER, rig.h.clock, sleep=sleeper, rng=random.Random(3), stop=stop
        ),
        timeout=5,
    )
    assert len(attempts) >= 2 and caught, "the gap after the drop must be recovered"
    assert rig.alerts("runtime.fills_disconnected") and all(0.05 <= d <= 60 for d in sleeper.delays)


async def test_fills_flow_into_the_oms(rig: Rig) -> None:
    await rig.start()
    approved = rig.approve()
    stop = asyncio.Event()
    await rig.manager.submit(approved, adapter=ADAPTER)
    seen: list[str] = []
    original = rig.manager.on_fill

    async def spy(adapter: str, fill: Any) -> Any:
        seen.append(fill.fill_id)
        stop.set()
        return await original(adapter, fill)

    rig.manager.on_fill = spy  # type: ignore[method-assign]
    rig.broker._fill_q.put_nowait(rig.broker._fills[0])  # noqa: SLF001  (a replayed execution: idempotent)
    task = asyncio.create_task(feeds.pump_fills(rig.manager, ADAPTER, rig.h.clock, stop=stop))
    await asyncio.wait_for(asyncio.shield(task), timeout=0.3) if False else await asyncio.sleep(
        0.05
    )
    task.cancel()
    assert (
        seen and rig.position() == approved.request.quantity
    )  # applied once, however many times it arrives


async def test_quotes_update_the_guard_the_book_the_heartbeat_and_the_oms(rig: Rig) -> None:
    await rig.start()
    guard, quotes = FreshnessGuard(timedelta(seconds=5)), QuoteBook()
    stop = asyncio.Event()
    task = asyncio.create_task(
        feeds.pump_quotes(
            rig.manager, ADAPTER, [aapl().instrument], guard, quotes, rig.h.clock, stop=stop
        )
    )
    rig.broker.set_quote(
        Quote(
            instrument_key=KEY,
            bid=D("190"),
            ask=D("190.05"),
            last=D("190.02"),
            exchange_ts=rig.h.clock.now(),
            receive_ts=rig.h.clock.now(),
        )
    )
    for _ in range(50):
        await asyncio.sleep(0)
        if quotes.get(KEY) is not None:
            break
    task.cancel()
    assert quotes.get(KEY) is not None and guard.is_tradeable(KEY, rig.h.clock.now(), "XNAS")
    assert rig.manager.quotes[KEY].last == D("190.02")
    assert "feed" in rig.h.system.heartbeats.components


async def test_a_quote_stream_that_drops_alerts_and_reconnects(rig: Rig) -> None:
    await rig.start()
    stop = asyncio.Event()
    sleeper = Sleeper(stop, 1)

    async def broken(instruments: list[Any]) -> Any:
        raise AdapterError("feed lost")
        yield  # pragma: no cover

    rig.broker.stream_quotes = broken  # type: ignore[method-assign]
    await asyncio.wait_for(
        feeds.pump_quotes(
            rig.manager,
            ADAPTER,
            [],
            FreshnessGuard(),
            QuoteBook(),
            rig.h.clock,
            sleep=sleeper,
            stop=stop,
        ),
        timeout=5,
    )
    assert rig.alerts("runtime.quotes_disconnected")


async def test_bars_reach_the_runner_once_and_only_when_completed(live: Live) -> None:
    broker = live.rig.broker
    inst = aapl().instrument
    done = bar_at(58)  # completed two days ago
    forming = bar_at(60)  # opened at "now": still forming, its end is tomorrow
    broker.history_bars[KEY] = [bar_at(57), done, forming]
    stop = asyncio.Event()
    sleeper = Sleeper(stop, 2)
    live.strategy.actions = []
    await asyncio.wait_for(
        feeds.poll_bars(
            live.rig.manager,
            ADAPTER,
            [inst],
            Timeframe.D1,
            live.runner,
            live.rig.h.clock,
            interval=1,
            lookback=timedelta(days=90),
            sleep=sleeper,
            stop=stop,
        ),
        timeout=5,
    )
    stored = live.bars.get(KEY)
    assert stored[-1].exchange_ts == done.exchange_ts  # the forming bar never reached a strategy
    assert [b.exchange_ts for b in stored].count(done.exchange_ts) == 1  # two polls, one delivery


async def test_the_history_window_is_not_re_fed_to_the_runner_on_every_poll(live: Live) -> None:
    """BUG-014: every poll handed the runner the whole look-back window again (the runner de-duplicated, at a cost per poll)."""
    broker = live.rig.broker
    broker.history_bars[KEY] = [bar_at(d) for d in range(30, 59)]
    seen: list[Any] = []
    original = live.runner.on_bar

    async def counting(bar: Any) -> Any:
        seen.append(bar.exchange_ts)
        return await original(bar)

    live.runner.on_bar = counting  # type: ignore[method-assign]
    stop = asyncio.Event()
    sleeper = Sleeper(stop, 3)  # three polls
    await asyncio.wait_for(
        feeds.poll_bars(
            live.rig.manager, ADAPTER, [aapl().instrument], Timeframe.D1, live.runner, live.rig.h.clock,
            interval=1, lookback=timedelta(days=90), sleep=sleeper, stop=stop,
        ),
        timeout=5,
    )  # fmt: skip
    assert len(seen) == len(set(seen)) == 29  # each completed bar exactly once across three polls


async def test_a_failing_history_call_is_reported_and_the_loop_survives(live: Live) -> None:
    async def failing(*a: Any, **k: Any) -> Any:
        raise TransientError("history down")

    live.rig.broker.history = failing  # type: ignore[method-assign]
    stop = asyncio.Event()
    await asyncio.wait_for(
        feeds.poll_bars(
            live.rig.manager,
            ADAPTER,
            [aapl().instrument],
            Timeframe.D1,
            live.runner,
            live.rig.h.clock,
            sleep=Sleeper(stop, 1),
            stop=stop,
        ),
        timeout=5,
    )
    assert live.rig.alerts("runtime.history_failed")


async def test_accounts_refresh_and_beat_and_an_unreadable_account_is_reported(rig: Rig) -> None:
    await rig.start()
    accounts, stop = AccountBook(), asyncio.Event()
    await asyncio.wait_for(
        feeds.refresh_accounts(
            rig.manager, accounts, rig.h.clock, sleep=Sleeper(stop, 1), stop=stop
        ),
        timeout=5,
    )
    assert (
        accounts.adapters() == [ADAPTER]
        and accounts.snapshots({ADAPTER: True})[0].summary.equity.currency == "USD"
    )

    async def broken() -> Any:
        raise TransientError("broker down")

    rig.broker.account_summary = broken  # type: ignore[method-assign]
    stop2 = asyncio.Event()
    await asyncio.wait_for(
        feeds.refresh_accounts(
            rig.manager, AccountBook(), rig.h.clock, sleep=Sleeper(stop2, 1), stop=stop2
        ),
        timeout=5,
    )
    assert rig.alerts("runtime.account_unreadable")


async def test_every_account_refresh_runs_the_margin_monitor(rig: Rig) -> None:
    """SPEC §8.3: critical margin reduces the largest-risk position first, from the running bot's account refresh (G-09)."""
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    assert rig.position() > 0
    real = rig.broker.account_summary

    async def critical() -> Any:
        s = await real()
        return s.model_copy(
            update={
                "margin_used": s.equity,
                "margin_available": s.equity.model_copy(update={"amount": D(0)}),
            }
        )

    rig.broker.account_summary = critical  # type: ignore[method-assign]
    stop = asyncio.Event()
    await asyncio.wait_for(
        feeds.refresh_accounts(
            rig.manager, AccountBook(), rig.h.clock, sleep=Sleeper(stop, 1), stop=stop
        ),
        timeout=5,
    )
    assert rig.position() == 0 and rig.alerts("oms.margin_reduce")


async def test_the_clock_check_is_stored_and_a_drift_is_a_critical_alert(rig: Rig) -> None:
    await rig.start()
    state, stop = ClockState(), asyncio.Event()
    good = lambda servers, drift: ClockCheck(True, D(4), "pool", D(500), "drift 4 ms")  # noqa: E731
    await asyncio.wait_for(
        feeds.watch_clock(
            state,
            rig.manager,
            rig.h.clock,
            ["pool"],
            D(500),
            check=good,
            sleep=Sleeper(stop, 1),
            stop=stop,
        ),
        timeout=5,
    )
    assert state.check is not None and state.check.ok and state.checked_at == rig.h.clock.now()
    bad = lambda servers, drift: ClockCheck(False, D(900), "pool", D(500), "clock drift 900 ms")  # noqa: E731
    stop2 = asyncio.Event()
    await asyncio.wait_for(
        feeds.watch_clock(
            state,
            rig.manager,
            rig.h.clock,
            ["pool"],
            D(500),
            check=bad,
            sleep=Sleeper(stop2, 1),
            stop=stop2,
        ),
        timeout=5,
    )
    assert state.check is not None and not state.check.ok
    assert [
        a
        for a in rig.h.system.alerts.alerts
        if a.code == "runtime.clock_drift" and a.level is AlertLevel.CRITICAL
    ]  # type: ignore[attr-defined]


# ================================================================================ the whole bot
def paper_config(tmp_path: Path, **over: Any) -> Any:
    base: dict[str, Any] = {
        "data_dir": str(tmp_path / "data"),
        "mode": "paper",
        "base_currency": "USD",
        "brokers": [{"name": "paper", "adapter": "paper", "instruments": [KEY]}],
        "strategies": [],
    }
    return load_config(env={}, overrides=base | over)


def make_app(tmp_path: Path, registry: Any, **kw: Any) -> tuple[TradingApp, PaperBroker]:
    clock = FixedClock(NOW)
    broker = PaperBroker(name="paper", clock=clock, specs={KEY: aapl()})
    for d in range(1, 31):
        broker.history_bars.setdefault(KEY, []).append(bar_at(d, str(D("189") + D(d % 3))))
    broker.set_quote(
        Quote(
            instrument_key=KEY,
            bid=D("189.25"),
            ask=D("189.30"),
            last=D("189.28"),
            exchange_ts=NOW,
            receive_ts=NOW,
        )
    )
    from bot.interfaces.auth import MemoryTotpSecrets  # noqa: PLC0415
    from bot.risk.keys import StaticKeyProvider  # noqa: PLC0415

    app = build_app(
        paper_config(tmp_path, **kw.pop("config", {})), clock=clock, adapters={"paper": broker}, rule_registry=registry,
        limits_keys=StaticKeyProvider(b"L" * 32), token_keys=StaticKeyProvider(b"T" * 32), totp_secrets=MemoryTotpSecrets(),
        ntp=lambda servers, drift: ClockCheck(True, D(2), "test", D(500), "ok"), oms_config=OmsConfig(reconcile_interval=timedelta(seconds=1)), **kw,
    )  # fmt: skip
    app.warmup_seconds, app.bar_poll_seconds = 3.0, 0.05
    return app, broker


async def test_the_paper_bot_starts_trades_and_stops_without_closing_anything(
    tmp_path: Path, registry: Any
) -> None:
    app, broker = make_app(tmp_path, registry)
    script = Script()
    app.runner.bindings.append(StrategyBinding(script, (KEY,), "paper"))
    app.timeframes["paper"].add(Timeframe.D1)
    result = await app.start()
    try:
        assert (
            result.trading
            and result.mode is Mode.PAPER
            and result.preflight is None
            and result.recovery_ready
        )
        assert app.trading and app.plane.status().kill_switch.value == "armed"
        assert set(app.supervisor.status()) >= {
            "accounts",
            "clock",
            "fills:paper",
            "quotes:paper",
            "oms-cycle",
            "corporate-actions",
            "instrument-master",
            "sessions",
            "alert-rules",
            "outages",
            "bars:paper:1d",
        }
        script.actions = [script.buy(app.runner.ctx)]
        broker.history_bars[KEY].append(bar_at(59))  # a new completed bar arrives (yesterday's)
        for _ in range(100):
            await asyncio.sleep(0.05)
            if app.oms.positions():
                break
        assert app.oms.positions(), (
            "the bar should have produced an approved, filled, protected entry"
        )
        position = app.plane.positions()[0]
        assert position.stop_price is not None  # protected
    finally:
        await app.stop()
    assert not app.trading and app.oms.positions()  # stop never closes positions
    assert all(s.state in ("stopped", "done") for s in app.supervisor.status().values())


async def test_the_hamza_desk_is_wired_in_and_trades_only_when_switched_on(
    tmp_path: Path, registry: Any
) -> None:
    idea = (
        '{"action": "propose", "reason": "test", "side": "buy",'
        ' "entry": 189.35, "stop": 180.35, "target": 210}'
    )
    llm = FakeLlm(idea)
    ai = {"enabled": True, "hamza": {"instruments": [KEY], "timeframe": "1d"}}
    app, broker = make_app(tmp_path, registry, config={"ai": ai}, llm_client=llm)
    result = await app.start()
    try:
        assert result.trading and app.plane.hamza is not None
        assert app.plane.hamza.state()["on"] is False and llm.requests == []
        app.plane.hamza.on(by="owner", source="dashboard")
        await app.plane.hamza.tick()
        for _ in range(100):
            await asyncio.sleep(0.05)
            if app.oms.positions():
                break
        assert app.plane.positions(), app.plane.hamza.state()["feed"]
        assert broker.history_bars[KEY] and app.plane.positions()[0].stop_price is not None
    finally:
        await app.stop()


@pytest.mark.parametrize(
    ("hamza", "why"),
    [
        ({}, "training_cutoffs"),
        ({"training_cutoffs": {"claude-opus-5-6": "2000-01-01"}}, None),
    ],
)
async def test_the_desk_backtest_reads_history_and_refuses_what_it_cannot_trust(
    tmp_path: Path, registry: Any, hamza: dict[str, Any], why: str | None
) -> None:
    desk_config = {"instruments": [KEY], "timeframe": "1d", **hamza}
    if why is None:
        desk_config["training_cutoffs"] = {
            "gemini-3.5-flash-lite": "2000-01-01",
            "claude-opus-5-6": "2000-01-01",
        }
    app, broker = make_app(
        tmp_path,
        registry,
        config={"ai": {"enabled": True, "hamza": desk_config}},
        llm_client=FakeLlm('{"action": "pass", "reason": "no"}'),
    )
    await app.start()
    try:
        desk = app.plane.hamza
        assert desk is not None
        desk.start_backtest(by="owner", source="dashboard")
        await desk.backtest_done()
        if why is None:  # it ran on the broker's history and was judged, or said why it could not
            assert broker.history_bars[KEY]
            assert desk.report()["backtests"] or "bars" in desk.report()["backtest_error"]
        else:
            assert why in desk.report()["backtest_error"]
    finally:
        await app.stop()


@pytest.mark.parametrize(("installed", "available"), [(True, True), (False, False)])
async def test_claude_code_is_offered_only_when_asked_for_and_only_if_installed(
    tmp_path: Path, registry: Any, installed: bool, available: bool
) -> None:
    program = sys.executable if installed else str(tmp_path / "no-claude")
    hamza = {"instruments": [KEY], "claude_code": True, "claude_program": program}
    app, _ = make_app(
        tmp_path,
        registry,
        config={"ai": {"enabled": True, "hamza": hamza}},
        llm_client=None if not installed else FakeLlm(),
    )
    await app.start()
    try:
        assert app.plane.hamza is not None or not installed
        if app.plane.hamza is None:
            return
        brains = {b["key"]: b for b in app.plane.hamza.state()["brains"]}
        assert brains["claude_code"]["available"] is available
        assert app.plane.hamza.brains["claude_code"].warning is not None
    finally:
        await app.stop()


@pytest.mark.parametrize(
    ("settings", "model"),
    [
        ({}, "openrouter/free"),
        ({"openrouter_model": "some/model", "openrouter_paid": True}, "some/model"),
    ],
)
async def test_openrouter_joins_only_as_geminis_stand_in(
    tmp_path: Path, registry: Any, settings: dict[str, Any], model: str
) -> None:
    app, _ = make_app(
        tmp_path,
        registry,
        config={"ai": {"enabled": True, "hamza": {"instruments": [KEY], **settings}}},
        secrets=keys(gemini_api_key="g-key", openrouter_api_key="or-key"),
    )
    await app.start()
    try:
        desk = app.plane.hamza
        assert desk is not None
        assert desk.brains["gemini"].fallback == "openrouter"
        assert desk.brains["openrouter"].model == model and desk.brains["openrouter"].stand_in
        assert "openrouter" not in {b["key"] for b in desk.state()["brains"]}
        assert desk.state()["brain"] == "gemini"
    finally:
        await app.stop()


def keys(**values: str) -> SimpleNamespace:
    found = {k: SimpleNamespace(reveal=lambda v=v: v) for k, v in values.items()}
    return SimpleNamespace(get=found.get)


def test_a_paid_openrouter_model_needs_the_opt_in(tmp_path: Path, registry: Any) -> None:
    hamza = {"instruments": [KEY], "openrouter_model": "some/model"}
    with pytest.raises(ValueError, match="openrouter_paid"):
        make_app(
            tmp_path,
            registry,
            config={"ai": {"enabled": True, "hamza": hamza}},
            secrets=keys(gemini_api_key="g-key", openrouter_api_key="or-key"),
        )


async def test_the_control_socket_is_up_so_the_kill_switch_works_from_the_cli(
    tmp_path: Path, registry: Any
) -> None:
    app, _ = make_app(tmp_path, registry)
    result = await app.start()
    try:
        assert result.trading
        client = ControlClient(socket_path(tmp_path / "data"), timeout=20)
        status = await asyncio.to_thread(client.call, "status")
        assert status["mode"] == "paper" and status["trading_active"] is True
        report = await asyncio.to_thread(client.call, "freeze", {"reason": "test"})
        assert report["state"] == "frozen"
    finally:
        await app.stop()
    assert not socket_path(tmp_path / "data").exists()


async def test_live_cannot_be_built_without_a_license_or_limits_or_a_broker(
    tmp_path: Path, registry: Any
) -> None:
    live_config = load_config(
        env={}, overrides={"data_dir": str(tmp_path / "live"), "mode": "live"}
    )
    with pytest.raises(BuildError, match="license"):
        build_app(live_config, rule_registry=registry)


async def test_a_failed_live_preflight_blocks_trading_but_keeps_the_controls(
    tmp_path: Path, registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LIVE with a failing preflight: no bar loops, no orders, and the kill switch still answers."""
    app, _ = make_app(tmp_path, registry)
    app.mode_store.save(
        __import__("bot.interfaces.modes", fromlist=["ModeState"]).ModeState(Mode.LIVE)
    )  # LIVE start requires the preflight
    result = await app.start()
    try:
        assert (
            not result.trading
            and result.blocked
            and result.preflight is not None
            and not result.preflight.passed
        )
        assert "license" in result.blocked
        assert not any(name.startswith("bars:") for name in app.supervisor.status())
        client = ControlClient(socket_path(tmp_path / "data"), timeout=20)
        assert (await asyncio.to_thread(client.call, "status"))["trading_active"] is False
        await asyncio.to_thread(client.call, "freeze", {"reason": "still works"})
    finally:
        await app.stop()


def test_a_strategy_for_an_unknown_broker_or_timeframe_is_a_build_error(
    tmp_path: Path, registry: Any
) -> None:
    clock = FixedClock(NOW)
    broker = PaperBroker(name="paper", clock=clock, specs={KEY: aapl()})
    for strategies, fragment in (
        (
            [{"id": "trend_following", "instruments": [KEY], "broker": "other"}],
            "choose one of the configured brokers",
        ),
        ([{"id": "trend_following", "instruments": [KEY], "timeframe": "7y"}], "unknown timeframe"),
        ([{"id": "no_such", "instruments": [KEY]}], "no_such"),
    ):
        with pytest.raises(BuildError, match=fragment):
            from bot.risk.keys import StaticKeyProvider  # noqa: PLC0415

            build_app(paper_config(tmp_path / fragment[:4], strategies=strategies), clock=clock, adapters={"paper": broker}, rule_registry=registry,
                      limits_keys=StaticKeyProvider(b"L" * 32), token_keys=StaticKeyProvider(b"T" * 32))  # fmt: skip


def test_the_preflight_inputs_describe_the_running_system(tmp_path: Path, registry: Any) -> None:
    app, _ = make_app(
        tmp_path,
        registry,
        config={
            "brokers": [
                {
                    "name": "paper",
                    "adapter": "paper",
                    "account_id": "paper-1",
                    "static_ip": "203.0.113.7",
                    "instruments": [KEY],
                }
            ]
        },
    )
    inputs = app.preflight_inputs()
    assert inputs.expected_accounts == {"paper": "paper-1"} and inputs.static_ips == {
        "paper": "203.0.113.7"
    }
    assert (
        set(inputs.kill_switch_channels) == {"dashboard", "telegram"}
        and inputs.license_gate is None
    )
    assert (
        inputs.clock_check is not None and not inputs.clock_check().ok
    )  # never checked yet: the preflight would fail closed
    assert inputs.reconciliation is not None and inputs.reconciliation() == {}


_ = (UTC, Mode)


async def test_the_running_bot_writes_redacted_json_logs_under_its_data_folder(
    tmp_path: Path, registry: Any
) -> None:
    """BUG-026: nothing configured logging, so the redacting, rotating logger never ran."""
    import json  # noqa: PLC0415

    from bot.core.logging import get_logger  # noqa: PLC0415

    app, _ = make_app(tmp_path, registry)
    secret = "sk-ant-" + "api03-" + "LOGCANARY0123456789abcdef"  # secret-scan: allow (canary)
    get_logger("test").info("something happened", api_key=secret, detail=f"key={secret}")
    logging.getLogger("bot.plain").warning("plain record with %s", secret)
    for handler in logging.getLogger("bot").handlers:
        handler.flush()
    log_file = tmp_path / "data" / "logs" / "paper.log"
    assert log_file.is_file(), "no log file under the data folder"
    text = log_file.read_text()
    assert secret not in text and "LOGCANARY" not in text
    lines = [json.loads(line) for line in text.splitlines() if line.startswith("{")]
    assert any(entry.get("event") == "something happened" for entry in lines)
    assert app is not None


async def test_the_dashboard_really_serves_over_https_from_the_running_app(
    tmp_path: Path, registry: Any
) -> None:
    """The one path no test had exercised: uvicorn, the self-signed certificate and the app wired together."""
    import socket  # noqa: PLC0415

    import httpx  # noqa: PLC0415

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    app, _ = make_app(
        tmp_path,
        registry,
        config={"dashboard": {"enabled": True, "host": "127.0.0.1", "port": port}},
    )
    result = await app.start()
    try:
        assert result.trading and "dashboard" in app.supervisor.status()
        async with httpx.AsyncClient(verify=False, timeout=5) as client:  # noqa: S501 - the self-signed certificate
            reply = None
            for _ in range(100):  # the server takes a moment to bind
                try:
                    reply = await client.get(f"https://127.0.0.1:{port}/")
                    break
                except httpx.TransportError:
                    await asyncio.sleep(0.1)
            assert reply is not None and reply.status_code == 200
            assert "default-src 'none'" in reply.headers["content-security-policy"]
            assert reply.headers["cache-control"] in ("no-cache", "no-store")
            assert (
                await client.get(f"https://127.0.0.1:{port}/api/status")
            ).status_code == 401  # no session, no data
        assert (
            tmp_path / "data" / "tls"
        ).is_dir()  # the certificate was made once, in the data folder
        key = next((tmp_path / "data" / "tls").glob("*.key"), None) or next(
            (tmp_path / "data" / "tls").glob("*key*")
        )
        import stat as stat_module  # noqa: PLC0415

        if sys.platform != "win32":  # Windows has no POSIX file modes
            assert stat_module.S_IMODE(key.stat().st_mode) == 0o600
    finally:
        await app.stop()


async def test_the_scheduled_report_loop_sends_the_daily_report_to_telegram(
    tmp_path: Path, registry: Any
) -> None:
    from tests.interfaces.test_telegram_notify import FakeApi  # noqa: PLC0415

    api = FakeApi()
    app, _ = make_app(
        tmp_path,
        registry,
        telegram_api=api,
        config={
            "telegram": {
                "enabled": True,
                "allowed_user_ids": [4242],
                "daily_report_hour_utc": NOW.hour,
            }
        },
    )
    result = await app.start()
    try:
        assert result.trading and "reports" in app.supervisor.status()
        for _ in range(100):
            if any("Daily report" in text for _, text, _ in api.sent):
                break
            await asyncio.sleep(0.05)
        assert any(
            "Daily report" in text and "Past results do not predict future results" in text
            for _, text, _ in api.sent
        )
    finally:
        await app.stop()


async def test_opt_in_telemetry_is_off_by_default_and_sends_only_the_allow_listed_fields_when_on(
    tmp_path: Path, registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json  # noqa: PLC0415

    from bot.runtime import update_cmd  # noqa: PLC0415

    posted: list[tuple[str, bytes]] = []
    monkeypatch.setattr(update_cmd, "post_https", lambda url, body: posted.append((url, body)))
    quiet, _ = make_app(tmp_path / "off", registry)
    started = await quiet.start()
    try:
        assert (
            started.trading and "telemetry" not in quiet.supervisor.status()
        )  # nothing is even spawned
    finally:
        await quiet.stop()
    loud, _ = make_app(
        tmp_path / "on",
        registry,
        config={"telemetry": {"enabled": True, "endpoint": "https://collect.example.com/v1"}},
    )
    started = await loud.start()
    try:
        assert started.trading and "telemetry" in loud.supervisor.status()
        for _ in range(100):
            if posted:
                break
            await asyncio.sleep(0.05)
        assert posted and posted[0][0] == "https://collect.example.com/v1"
        assert set(json.loads(posted[0][1])) == {
            "schema",
            "version",
            "platform",
            "adapters",
            "alert_codes",
            "crashes",
        }
    finally:
        await loud.stop()


async def test_the_instrument_master_is_reloaded_when_the_day_changes(
    tmp_path: Path, registry: Any
) -> None:
    """G-14 (SPEC §4.3, bug class #6): a bot running for days loads each day's instrument files,
    applies what changed, and stops new entries while the files are out of date."""
    app, broker = make_app(tmp_path, registry)
    result = await app.start()
    try:
        assert result.trading and KEY in app.runner.specs
        assert await app.refresh_master() == [] and app.master_block is None
        broker.specs[KEY] = aapl(lot_size=D(5))  # the exchange revised the lot overnight
        app.clock.advance(timedelta(days=1))  # type: ignore[attr-defined]
        assert await app.refresh_master() == [KEY]
        assert app.oms.specs[KEY].lot_size == 5 and app.runner.specs[KEY].lot_size == 5
        codes = [a.code for a in app.system.alerts.alerts]  # type: ignore[attr-defined]
        assert "runtime.instrument_changed" in codes

        async def down() -> Any:
            raise TransientError("instrument file not published yet")

        broker.instrument_master = down  # type: ignore[method-assign]
        app.clock.advance(timedelta(days=1))  # type: ignore[attr-defined]
        await app.refresh_master()
        assert app.master_block is not None and "out of date" in app.master_block
        assert app.runner._entry_blocked() == app.master_block  # noqa: SLF001 - new entries stop
    finally:
        await app.stop()


async def test_the_nightly_report_is_acted_on(tmp_path: Path, registry: Any) -> None:
    """G-05 flags reach the customer; a demotion with nothing to fall back to pauses the strategy
    (BUG-042: ``needs_pause`` used to be ignored)."""
    from types import SimpleNamespace  # noqa: PLC0415

    app, _ = make_app(tmp_path, registry)
    app.runner.bindings.append(StrategyBinding(Script(), (KEY,), "paper"))
    report = SimpleNamespace(
        flags={"script": "negative after-cost expectancy -3.00 per trade"},
        demotions=[SimpleNamespace(strategy_id="script", reason="drawdown 2x", needs_pause=True)],
    )
    await app._act_on_nightly(report)  # noqa: SLF001
    codes = [a.code for a in app.system.alerts.alerts]  # type: ignore[attr-defined]
    assert "learning.negative_expectancy" in codes
    assert "script" in app.plane.switchboard.paused()


@pytest.mark.parametrize(
    ("hamza", "secrets", "label"),
    [
        ({"brain": "openai", "model": "m-1"}, {"openai_api_key": "o-key"}, "OpenAI"),
        ({"brain": "openrouter", "model": "a/b"}, {"openrouter_api_key": "or-key"}, "OpenRouter"),
        (
            {"brain": "custom", "model": "llama3", "base_url": "http://localhost:11434/v1"},
            {},
            "Another service",
        ),
    ],
)
async def test_the_desk_takes_your_own_key_and_any_model(
    tmp_path: Path, registry: Any, hamza: dict[str, Any], secrets: dict[str, str], label: str
) -> None:
    app, _ = make_app(
        tmp_path,
        registry,
        config={"ai": {"enabled": True, "hamza": {"instruments": [KEY], **hamza}}},
        secrets=keys(**secrets),
    )
    await app.start()
    try:
        desk = app.plane.hamza
        assert desk is not None
        state = desk.state()
        assert state["brain"] == hamza["brain"] and state["model"] == hamza["model"]
        chosen = desk.brains[hamza["brain"]]
        assert chosen.label == label and chosen.proposer is not None and not chosen.stand_in
        assert not state["on"] and not state["armed"]
    finally:
        await app.stop()


@pytest.mark.parametrize("started_with", [{}, {"instruments": [KEY], "brain": "gemini"}])
async def test_a_model_connected_on_the_dashboard_works_without_a_restart(
    tmp_path: Path, registry: Any, monkeypatch: pytest.MonkeyPatch, started_with: dict[str, Any]
) -> None:
    made: list[BrainSetup] = []
    original = BrainSetup.__init__

    def keep(self: BrainSetup, **kwargs: Any) -> None:
        original(self, **kwargs)
        made.append(self)

    monkeypatch.setattr(BrainSetup, "__init__", keep)
    monkeypatch.chdir(tmp_path)
    ai = {"enabled": True, "hamza": started_with} if started_with else {}
    app, _ = make_app(
        tmp_path,
        registry,
        config={"ai": ai, "dashboard": {"enabled": True}},
        secrets=keys(
            gemini_api_key="AIza-test-0123456789abcdef", openai_api_key="sk-test-0123456789"
        ),
    )
    hamza = {
        "brain": "openai",
        "model": "some-model",
        "instruments": [KEY],
        "live": True,
        "account": "paper",
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"ai": {"enabled": True, "hamza": hamza}}))
    assert not made[0].use(user="owner", provider="openai")["restart_needed"]
    desk = app.plane.hamza
    assert desk is not None
    state = desk.state()
    assert (state["brain"], state["model"]) == ("openai", "some-model")
    assert desk.rules.live is False and not state["on"] and not state["armed"]


@pytest.mark.parametrize(
    ("hamza", "why"),
    [
        ({"brain": "openai"}, "model is needed"),
        ({"brain": "custom", "model": "m"}, "address"),
        ({"brain": "custom", "model": "m", "base_url": "http://example.com/v1"}, "https"),
    ],
)
def test_an_incomplete_own_key_setting_stops_the_start(
    tmp_path: Path, registry: Any, hamza: dict[str, Any], why: str
) -> None:
    with pytest.raises(ValueError, match=why):
        make_app(
            tmp_path,
            registry,
            config={"ai": {"enabled": True, "hamza": {"instruments": [KEY], **hamza}}},
        )


async def test_a_claude_model_without_a_listed_price_is_charged_the_assumed_one(
    tmp_path: Path, registry: Any
) -> None:
    hamza = {"instruments": [KEY], "brain": "claude", "model": "claude-some-new-model"}
    app, _ = make_app(
        tmp_path,
        registry,
        config={"ai": {"enabled": True, "hamza": hamza}},
        secrets=keys(anthropic_api_key="a-key"),
    )
    await app.start()
    try:
        desk = app.plane.hamza
        assert desk is not None and desk.proposer is not None
        price = desk.proposer.gateway.config.price_for("claude-some-new-model")
        assert (price.input, price.output) == (5, 25)
    finally:
        await app.stop()
