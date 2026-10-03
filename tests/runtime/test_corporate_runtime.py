"""Corporate actions reach the running bot (SPEC §15 bug class #20, gap G-23)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path

from bot.core.enums import Timeframe
from bot.core.market import Bar
from bot.runtime.corporate import CorporateActionFile, CorporateActionRunner
from bot.runtime.state import BarStore
from tests.oms.conftest import make_rig, rig  # noqa: F401
from tests.oms.rig import Rig
from tests.risk.harness import ADAPTER

KEY = "XNAS:AAPL"


def history(rig: Rig) -> BarStore:
    bars = BarStore()
    for i in range(10, 0, -1):
        ts = rig.h.clock.now() - timedelta(days=i)
        px = D(190)
        bars.add(
            Bar(instrument_key=KEY, timeframe=Timeframe.D1, open=px, high=px, low=px, close=px,
                volume=D(1000), exchange_ts=ts, receive_ts=ts + timedelta(days=1))
        )  # fmt: skip
    return bars


def write_split(path: Path, rig: Rig, *, hours_ahead: float) -> None:
    eff = (rig.h.clock.now() + timedelta(hours=hours_ahead)).strftime("%Y-%m-%dT%H:%M:%SZ")
    path.write_text(
        "actions:\n"
        f"  - {{instrument_key: '{KEY}', action_type: split, ex_date: {date(2026, 10, 2)},"
        f" effective_ts: '{eff}', ratio_new: 2, ratio_old: 1, source: test}}\n",
        encoding="utf-8",
    )


async def holding(make_rig: Callable[..., Rig]) -> Rig:  # noqa: F811
    r = make_rig()
    await r.start()
    await r.manager.submit(r.approve(), adapter=ADAPTER)
    assert r.position() > 0
    return r


async def test_a_due_split_rescales_position_stop_and_history_once(
    make_rig: Callable[..., Rig],  # noqa: F811
    tmp_path: Path,
) -> None:
    r = await holding(make_rig)
    before_qty = r.position()
    stop_before = r.manager.store.protection(ADAPTER, KEY).stop_price  # type: ignore[union-attr]
    bars = history(r)
    path = tmp_path / "corporate_actions.yaml"
    write_split(path, r, hours_ahead=2)
    runner = CorporateActionRunner(r.manager, bars, [CorporateActionFile(path)])
    assert await runner.tick() == []  # not due yet: nothing changes
    assert r.position() == before_qty
    r.h.at(r.h.clock.now() + timedelta(hours=1, minutes=50))  # 10 minutes before: inside the lead
    applied = await runner.tick()
    assert len(applied) == 1
    assert r.position() == before_qty * 2
    prot = r.manager.store.protection(ADAPTER, KEY)
    assert prot is not None and prot.stop_price <= stop_before / 2 + D("0.01")
    assert all(b.close == D(95) for b in bars.get(KEY))  # history back-adjusted
    assert await runner.tick() == []  # handled once
    assert r.position() == before_qty * 2


async def test_an_action_found_after_a_restart_adjusts_the_book_but_not_reloaded_history(
    make_rig: Callable[..., Rig],  # noqa: F811
    tmp_path: Path,
) -> None:
    r = await holding(make_rig)
    qty = r.position()
    bars = history(r)
    path = tmp_path / "corporate_actions.yaml"
    write_split(path, r, hours_ahead=-1)  # took effect before this process started
    runner = CorporateActionRunner(r.manager, bars, [CorporateActionFile(path)])
    await runner.tick()
    assert r.position() == qty * 2  # the order system's own record had not been adjusted yet
    assert all(b.close == D(190) for b in bars.get(KEY))  # broker history is served adjusted


async def test_a_broken_file_is_reported_and_the_last_good_list_kept(
    rig: Rig,  # noqa: F811
    tmp_path: Path,
) -> None:
    path = tmp_path / "corporate_actions.yaml"
    write_split(path, rig, hours_ahead=48)
    source = CorporateActionFile(path)
    runner = CorporateActionRunner(rig.manager, BarStore(), [source])
    await runner.tick()
    path.write_text("actions: [{instrument_key: broken", encoding="utf-8")
    await runner.tick()
    assert rig.alerts("runtime.corporate_actions_unreadable")
    assert len(await source()) == 1


async def test_a_failing_source_does_not_stop_the_others(rig: Rig, tmp_path: Path) -> None:  # noqa: F811
    async def broken() -> list:  # type: ignore[type-arg]
        raise ConnectionError("provider down")

    path = tmp_path / "corporate_actions.yaml"
    write_split(path, rig, hours_ahead=-1)
    runner = CorporateActionRunner(rig.manager, BarStore(), [broken, CorporateActionFile(path)])
    assert len(await runner.tick()) == 1
    assert rig.alerts("runtime.corporate_actions_unreadable")
