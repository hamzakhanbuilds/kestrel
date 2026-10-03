"""Outage monitor (SPEC §8.3 system level, gap G-10): prolonged outages alert on their own and can flatten the book."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from bot.core.clock import FixedClock
from bot.core.config import HeartbeatSettings
from bot.oms.protection import STOP_HEARTBEAT
from bot.risk.alerts import MemoryAlertSink
from bot.risk.heartbeat import HeartbeatRegistry
from bot.runtime.app import _configure_heartbeats
from bot.runtime.outage import FEED, OutageMonitor

T0 = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)


class Flatten:
    def __init__(self, fail: bool = False) -> None:
        self.reasons: list[str] = []
        self.fail = fail

    async def __call__(self, reason: str) -> None:
        self.reasons.append(reason)
        if self.fail:
            raise RuntimeError("kill switch unreachable")


def setup(
    open_: bool = True, *, auto_flatten: bool = False, fail: bool = False
) -> tuple[HeartbeatRegistry, MemoryAlertSink, FixedClock, OutageMonitor, Flatten]:
    clock, beats, sink = FixedClock(T0), HeartbeatRegistry(), MemoryAlertSink()
    beats.register(FEED, max_silence=timedelta(seconds=60), auto_flatten=auto_flatten, at=T0)
    beats.register("broker:paper", max_silence=timedelta(seconds=120), adapter="paper", at=T0)
    beats.beat(FEED, T0)
    beats.beat("broker:paper", T0)
    flat = Flatten(fail)
    state = {"open": open_}
    monitor = OutageMonitor(beats, sink, clock, markets_open=lambda: state["open"], flatten=flat)
    monitor.state = state  # type: ignore[attr-defined]
    return beats, sink, clock, monitor, flat


def codes(sink: MemoryAlertSink, code: str) -> list[str]:
    return [a.message for a in sink.alerts if a.code == code]


async def test_a_dead_feed_is_reported_once_without_any_order_in_flight() -> None:
    beats, sink, clock, monitor, _ = setup()
    clock.advance(timedelta(minutes=5))
    beats.beat("broker:paper", clock.now())
    assert await monitor.tick() == set()  # missing (orders blocked) but not yet prolonged
    clock.advance(timedelta(minutes=2))
    beats.beat("broker:paper", clock.now())
    assert await monitor.tick() == {FEED}
    assert await monitor.tick() == {FEED}
    assert len(codes(sink, "runtime.outage_prolonged")) == 1  # one alert per outage
    beats.beat(FEED, clock.now())
    assert await monitor.tick() == set()
    assert codes(sink, "runtime.outage_recovered")


async def test_a_quiet_feed_while_every_market_is_closed_is_not_an_outage() -> None:
    beats, sink, clock, monitor, _ = setup(open_=False)
    clock.advance(timedelta(hours=10))
    beats.beat("broker:paper", clock.now())
    assert await monitor.tick() == set()
    assert not codes(sink, "runtime.outage_prolonged")


async def test_a_component_that_never_beat_becomes_a_prolonged_outage() -> None:
    beats, sink, clock, monitor, _ = setup()
    beats.register("broker:other", max_silence=timedelta(seconds=30), adapter="other", at=T0)
    clock.advance(timedelta(minutes=4))
    beats.beat(FEED, clock.now())
    beats.beat("broker:paper", clock.now())
    assert await monitor.tick() == {"broker:other"}


async def test_auto_flatten_runs_once_per_outage_and_only_when_configured() -> None:
    beats, sink, clock, monitor, flat = setup(auto_flatten=True)
    clock.advance(timedelta(minutes=7))
    beats.beat("broker:paper", clock.now())
    await monitor.tick()
    await monitor.tick()
    assert len(flat.reasons) == 1 and "feed" in flat.reasons[0]
    assert codes(sink, "runtime.outage_flatten")
    beats.beat(FEED, clock.now())
    await monitor.tick()  # recovered
    clock.advance(timedelta(minutes=7))
    beats.beat("broker:paper", clock.now())
    await monitor.tick()  # a new outage may flatten again
    assert len(flat.reasons) == 2


async def test_without_auto_flatten_nothing_is_closed() -> None:
    beats, sink, clock, monitor, flat = setup(auto_flatten=False)
    clock.advance(timedelta(minutes=30))
    beats.beat("broker:paper", clock.now())
    await monitor.tick()
    assert flat.reasons == [] and codes(sink, "runtime.outage_prolonged")


async def test_a_failing_auto_flatten_is_reported() -> None:
    beats, sink, clock, monitor, flat = setup(auto_flatten=True, fail=True)
    clock.advance(timedelta(minutes=7))
    beats.beat("broker:paper", clock.now())
    await monitor.tick()
    assert flat.reasons and codes(sink, "runtime.outage_flatten_failed")


def test_the_configuration_maps_component_kinds() -> None:
    beats = HeartbeatRegistry()
    for name in (FEED, "broker:a", "broker:b", STOP_HEARTBEAT, "oms"):
        beats.register(name, max_silence=timedelta(seconds=10), at=T0)
    _configure_heartbeats(
        beats,
        HeartbeatSettings(prolonged_after_seconds=120, auto_flatten=frozenset({"broker", "stops"})),
    )
    later = T0 + timedelta(seconds=121)
    status = beats.status(later)
    assert set(status.prolonged) == {FEED, "broker:a", "broker:b", STOP_HEARTBEAT, "oms"}
    assert set(status.flatten_requested) == {"broker:a", "broker:b", STOP_HEARTBEAT}
    assert beats.status(T0 + timedelta(seconds=119)).prolonged == ()


def test_auto_flatten_is_off_by_default() -> None:
    assert HeartbeatSettings().auto_flatten == frozenset()


async def test_the_running_bot_can_flatten_on_its_own_behalf(tmp_path, registry) -> None:  # type: ignore[no-untyped-def]
    """The outage monitor flattens through the control plane as source "system" (audited)."""
    from tests.runtime.test_feeds_app import make_app  # noqa: PLC0415

    app, _ = make_app(tmp_path, registry)
    report = await app.plane.flatten(by="outage-monitor", source="system", reason="test outage")
    assert report is not None
    assert app.plane.status().kill_switch.value != "armed"
