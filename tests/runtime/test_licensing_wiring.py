"""Licensing in the running bot: ceilings reach the Risk Engine, an expired license freezes entries only, LIVE needs a license."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest

from bot.brokers.paper import PaperBroker
from bot.core.clock import FixedClock
from bot.core.config import load_config
from bot.core.enums import Mode
from bot.core.market import Quote
from bot.interfaces.auth import MemoryTotpSecrets
from bot.interfaces.modes import ModeState
from bot.licensing import LicenseManager, LicenseStateName, Tier, fingerprint_of
from bot.risk.ceilings import SellerCeilings
from bot.risk.keys import StaticKeyProvider
from bot.risk.limits import profile_limits
from bot.risk.signing import write_signed_limits
from bot.runtime.app import BuildError, build_app
from tests.risk.harness import NOW, aapl
from tests.runtime.conftest import KEY, Script, bar_at
from tools.seller import signing as sg

MINE = fingerprint_of("this-machine")
LKEY, TKEY = StaticKeyProvider(b"L" * 32), StaticKeyProvider(b"T" * 32)


def manager(
    tmp_path: Path, pair: sg.KeyPair, *, days: int = 365, ceilings: SellerCeilings | None = None
) -> LicenseManager:
    issued = NOW - timedelta(days=1)
    claims = sg.build_claims(
        license_id="acme-001", customer_id="acme", tier=Tier.PRO, days=days, now=issued, machine_ids=[MINE], ceilings=ceilings,
        jurisdictions=["IN"], grace_days=0,
    )  # fmt: skip
    return LicenseManager(
        license_text=sg.sign_license(claims, pair),
        trusted_keys={pair.kid: pair.public},
        state_file=tmp_path / "license_state.json",
        fingerprint=lambda: MINE,
    )


def live_app(
    tmp_path: Path,
    registry: Any,
    lic: LicenseManager,
    clock: FixedClock,
    profile: str = "balanced",
    **cfg: Any,
) -> Any:
    config = load_config(env={}, overrides={"data_dir": str(tmp_path / "data"), "mode": "live", "base_currency": "USD",
                                            "brokers": [{"name": "paper", "adapter": "paper", "instruments": [KEY]}], **cfg})  # fmt: skip
    ceilings = lic.ceilings(NOW)
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    write_signed_limits(
        profile_limits(profile), tmp_path / "data" / "risk_limits.yaml", LKEY, ceilings
    )
    broker = PaperBroker(name="paper", clock=clock, specs={KEY: aapl()})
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
    return build_app(
        config, clock=clock, adapters={"paper": broker}, rule_registry=registry, license_manager=lic, limits_keys=LKEY, token_keys=TKEY,
        totp_secrets=MemoryTotpSecrets(),
    )  # fmt: skip


@pytest.fixture(scope="module")
def pair() -> sg.KeyPair:
    return sg.generate_keypair()


def test_the_license_ceilings_are_the_ones_the_risk_engine_enforces(
    tmp_path: Path, registry: Any, pair: sg.KeyPair
) -> None:
    tight = SellerCeilings.product_maximums("acme-001").model_copy(
        update={"risk_per_trade_pct": D("0.25"), "max_drawdown_pct": D(8)}
    )
    with pytest.raises(
        Exception, match="seller ceiling"
    ):  # the Balanced profile is above these ceilings: it cannot even be saved
        live_app(tmp_path / "a", registry, manager(tmp_path, pair, ceilings=tight), FixedClock(NOW))
    app = live_app(
        tmp_path,
        registry,
        manager(tmp_path, pair, ceilings=tight),
        FixedClock(NOW),
        profile="conservative",
    )
    effective = app.system.effective_limits()
    assert effective.risk_per_trade_pct == D("0.25") and effective.max_drawdown_pct == D(
        8
    )  # min(customer, ceiling)
    assert app.plane.status().license is not None


def test_live_without_a_valid_license_does_not_build(
    tmp_path: Path, registry: Any, pair: sg.KeyPair
) -> None:
    config = load_config(env={}, overrides={"data_dir": str(tmp_path / "data"), "mode": "live"})
    empty = LicenseManager(license_text=None, trusted_keys={}, state_file=tmp_path / "s.json")
    with pytest.raises(BuildError, match="valid license"):
        build_app(config, rule_registry=registry, license_manager=empty)
    forged = LicenseManager(
        license_text="BLK1.nope.nope.nope",
        trusted_keys={pair.kid: pair.public},
        state_file=tmp_path / "s2.json",
    )
    with pytest.raises(BuildError, match="valid license"):
        build_app(config, rule_registry=registry, license_manager=forged)


async def test_an_expired_license_freezes_new_entries_but_exits_and_stops_keep_working(
    tmp_path: Path, registry: Any, pair: sg.KeyPair
) -> None:
    clock = FixedClock(NOW)
    lic = manager(tmp_path, pair, days=30)
    app = live_app(tmp_path, registry, lic, clock)
    app.mode_store.save(ModeState(Mode.LIVE))
    script = Script()
    from bot.runtime.runner import StrategyBinding  # noqa: PLC0415

    app.runner.bindings.append(StrategyBinding(script, (KEY,), "paper"))
    # open a position while the license is valid, through the runner and the OMS
    await app.oms.start()
    for adapter in app.adapters.values():
        await adapter.connect()
    app.oms.specs[KEY] = app.runner.specs[KEY] = aapl()
    summary = await app.adapters["paper"].account_summary()
    app.accounts.update("paper", summary, NOW)
    app.quotes.update(app.adapters["paper"].quote(KEY))  # type: ignore[attr-defined]
    app.clock_state.check, app.clock_state.checked_at = (
        __import__("bot.core.clock", fromlist=["ClockCheck"]).ClockCheck(
            True, D(1), "t", D(500), "ok"
        ),
        NOW,
    )
    for d in range(1, 31):
        app.bars.add(bar_at(d))
    for name in app.system.heartbeats.components:
        app.system.heartbeats.beat(name, clock.now())
    script.actions = [script.buy(app.runner.ctx)]
    report = await app.runner.on_bar(bar_at(59))
    assert report.approved == 1 and app.oms.positions()
    # the license expires (grace is 0): entries freeze, exits keep working
    clock.advance(timedelta(days=40))
    status = lic.evaluate(clock.now())
    assert (
        status.state is LicenseStateName.EXPIRED
        and not status.entries_allowed
        and status.exits_allowed
    )
    assert lic.entry_gate(Mode.LIVE, clock.now())
    for name in app.system.heartbeats.components:
        app.system.heartbeats.beat(name, clock.now())
    app.quotes.update(
        Quote(
            instrument_key=KEY,
            bid=D("189.25"),
            ask=D("189.30"),
            last=D("189.28"),
            exchange_ts=clock.now(),
            receive_ts=clock.now(),
        )
    )
    app.accounts.update("paper", await app.adapters["paper"].account_summary(), clock.now())
    script.actions = [script.buy(app.runner.ctx)]
    frozen = await app.runner.on_bar(bar_at(60))
    assert frozen.approved == 0 and any("entries frozen" in k for k in frozen.rejected)
    order = await app.oms.exit_position("paper", KEY, reason="license expired: close")
    assert order is not None  # nothing abandons an open position
    await asyncio.sleep(0)
