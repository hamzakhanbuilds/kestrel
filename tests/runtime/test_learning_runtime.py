"""The learning loop in the running bot (gap G-07; BUG-043, BUG-044)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest

from bot.core.enums import Side, Timeframe
from bot.core.instruments import Instrument
from bot.core.market import Bar
from bot.core.orders import Signal
from bot.learning.promotion import Stage
from bot.runtime import shadow as shadow_mod
from bot.runtime.shadow import ShadowRunner
from bot.strategies.base import ExitSignal, Strategy
from tests.runtime.conftest import KEY
from tests.runtime.test_feeds_app import make_app

T0 = datetime(2026, 9, 1, 20, 0, tzinfo=UTC)


def learning_app(tmp_path: Path, registry: Any) -> Any:
    app, broker = make_app(
        tmp_path,
        registry,
        config={
            "strategies": [
                {
                    "id": "trend_following",
                    "instruments": [KEY],
                    "timeframe": "1d",
                    "broker": "paper",
                }
            ],
            "learning": {"enabled": True},
        },
    )
    return app, broker


def test_configured_strategies_become_the_first_live_versions(
    tmp_path: Path, registry: Any
) -> None:
    """BUG-043: without an incumbent the weekly, monthly and demotion jobs had nothing to work on."""
    app, _ = learning_app(tmp_path, registry)
    versions = app.plane.pipeline.registry
    live = versions.live("trend_following")
    assert live is not None and versions.history("trend_following")[-1].by == "setup"
    binding = app.runner.bindings[0]
    assert binding.version_tag == live.tag and dict(binding.strategy.params) == dict(live.params)
    app2, _ = learning_app(tmp_path, registry)  # a restart registers nothing new
    assert len(app2.plane.pipeline.registry.versions("trend_following")) == 1


def test_the_runner_follows_a_changed_live_version(tmp_path: Path, registry: Any) -> None:
    """BUG-044: an approved, rolled-back or demoted version takes effect without a restart."""
    app, _ = learning_app(tmp_path, registry)
    versions = app.plane.pipeline.registry
    old = app.runner.bindings[0]
    params = dict(old.strategy.params)
    name = next(iter(params))
    space = type(old.strategy).parameters()[name]
    params[name] = space.high if params[name] != space.high else space.low
    now = app.clock.now()
    new = versions.register(
        "trend_following", params, base_version=old.version_tag or "1", origin="test", now=now
    )
    versions.set_live("trend_following", new.tag, by="tester", now=now, reason="approved")
    assert app.runner.follow_live_versions(force=True) == ["trend_following"]
    binding = app.runner.bindings[0]
    assert binding.version_tag == new.tag and binding.strategy.params[name] == params[name]
    assert app.runner.follow_live_versions(force=True) == []  # nothing changed since


async def test_the_weekly_job_has_an_evaluator_and_loads_history(
    tmp_path: Path, registry: Any
) -> None:
    app, _ = learning_app(tmp_path, registry)
    await app.start()
    try:
        loaded = await app.load_learning_history()
        assert loaded > 0 and KEY in app.learning_history
        report = app.learning.run_weekly(app.clock.now())
        assert "not enough history" in report.skipped["trend_following"]
        assert app.runner.shadow is not None
    finally:
        await app.stop()


# --------------------------------------------------------------------------- the shadow runner
class OneShot(Strategy):
    """Buys once with a stop 2 below and a target 4 above the close; exits on request."""

    id = "trend_following"
    version = "test"

    def __init__(self) -> None:
        self.params: dict[str, D] = {}
        self.fired = False
        self.exit_now = False

    @classmethod
    def parameters(cls) -> Any:
        return {}

    def requirements(self) -> Any:
        return None

    def on_bar(self, ctx: Any, key: str) -> list[Any]:
        if self.exit_now and ctx.position(key) != 0:
            return [ExitSignal(key, "test exit", self.id)]
        if self.fired or ctx.position(key) != 0:
            return []
        self.fired = True
        close = ctx.bars(key)[-1].close
        return [
            Signal(
                instrument=Instrument(symbol="AAPL", exchange="XNAS", asset_class="EQUITY", currency="USD"),
                side=Side.BUY, entry_price=close, stop_price=close - 2, target_price=close + 4,
                strategy_id=self.id, strategy_version="test", reason="test", created_at=ctx.now,
            )
        ]  # fmt: skip


class FakePipeline:
    def __init__(self) -> None:
        self.recorded: list[D | None] = []

    def candidates(self, stage: Stage) -> list[Any]:
        from types import SimpleNamespace  # noqa: PLC0415

        return [SimpleNamespace(candidate_id="c1", strategy_id="trend_following", version_tag="v2")]

    def record_shadow_signal(self, candidate_id: str, *, hypothetical_pnl: D | None = None) -> None:
        self.recorded.append(hypothetical_pnl)


class LiveCtx:
    def __init__(self) -> None:
        self.held: list[Bar] = []
        self.now = T0

    def bars(self, key: str, n: int | None = None) -> list[Bar]:
        return self.held if n is None else self.held[-n:]

    def position(self, key: str) -> D:
        return D(5)  # the live strategy is long: the shadow must not see it

    def open_stop(self, key: str) -> D | None:
        return D(1)

    def market(self, key: str) -> Any:
        from bot.strategies.base import OPEN_MARKET  # noqa: PLC0415

        return OPEN_MARKET


def bar(i: int, o: str, h: str, lo: str, c: str) -> Bar:
    ts = T0 + timedelta(days=i)
    return Bar(
        instrument_key=KEY, timeframe=Timeframe.D1, open=D(o), high=D(h), low=D(lo), close=D(c),
        volume=D(1000), exchange_ts=ts, receive_ts=ts + timedelta(days=1),
    )  # fmt: skip


def runner(monkeypatch: pytest.MonkeyPatch) -> tuple[ShadowRunner, FakePipeline, OneShot, LiveCtx]:
    strategy = OneShot()
    monkeypatch.setattr(shadow_mod, "create", lambda sid, params: strategy)
    pipeline = FakePipeline()
    shadow = ShadowRunner(
        pipeline,  # type: ignore[arg-type]
        instruments_of=lambda sid: (KEY,),
        params_of=lambda sid, tag: {},
        risk_amount=lambda: D(500),
    )
    return shadow, pipeline, strategy, LiveCtx()


def feed(shadow: ShadowRunner, ctx: LiveCtx, b: Bar) -> int:
    ctx.held.append(b)
    ctx.now = b.end_ts
    return shadow.on_bar(b, ctx)  # type: ignore[arg-type]


def test_a_shadow_trade_that_hits_its_stop_records_minus_one_r(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shadow, pipeline, _, ctx = runner(monkeypatch)
    feed(shadow, ctx, bar(0, "100", "101", "99", "100"))  # entry at 100, stop 98, target 104
    assert (
        pipeline.recorded == []
    )  # the shadow decided on its own (flat) position, not the live one
    feed(shadow, ctx, bar(1, "100", "103", "97", "99"))  # both touched: the stop counts first
    assert pipeline.recorded == [D(-500)]  # -1 R at 500 risked per trade


def test_a_target_is_plus_two_r_and_a_gap_exits_at_the_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shadow, pipeline, strategy, ctx = runner(monkeypatch)
    feed(shadow, ctx, bar(0, "100", "101", "99", "100"))
    feed(shadow, ctx, bar(1, "101", "105", "100.5", "104"))
    assert pipeline.recorded == [D(1000)]
    strategy.fired = False
    feed(shadow, ctx, bar(2, "104", "104", "104", "104"))  # new entry at 104, stop 102
    feed(shadow, ctx, bar(3, "99", "100", "98", "99"))  # opens through the stop: exit at 99
    assert pipeline.recorded[-1] == (D(99) - D(104)) / 2 * 500


def test_an_exit_signal_closes_the_shadow_at_the_close(monkeypatch: pytest.MonkeyPatch) -> None:
    shadow, pipeline, strategy, ctx = runner(monkeypatch)
    feed(shadow, ctx, bar(0, "100", "101", "99", "100"))
    strategy.exit_now = True
    feed(shadow, ctx, bar(1, "100", "101.5", "99.5", "101"))
    assert pipeline.recorded == [D(250)]  # +0.5 R
