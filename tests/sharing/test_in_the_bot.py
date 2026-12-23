"""The shared message against records the real order manager writes, and the loop inside the real app."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bot.core.enums import Mode
from bot.sharing.tester import build_batches, shared_trade
from tests.learning.helpers import trade
from tests.oms.conftest import make_rig, rig  # noqa: F401
from tests.oms.rig import Rig
from tests.oms.test_trade_journal import close, opened
from tests.runtime.test_feeds_app import make_app


async def test_a_trade_closed_by_the_order_manager_can_be_shared(rig: Rig) -> None:  # noqa: F811
    await opened(rig, attribution={"ai_verdict": "approve", "ai_thesis": "PRIVATE-THESIS"})
    await close(rig)
    records = rig.h.journal.trades()
    assert records, "the round trip was not recorded"
    batches, skipped = build_batches(records, Mode.PAPER)
    assert skipped == 0
    assert batches[0].trades[0].symbol == rig.spec.key
    assert "PRIVATE-THESIS" not in batches[0].model_dump_json()


@pytest.mark.parametrize(
    "key",
    [
        "XNSE:RELIANCE", "XNSE:M&M", "XNSE:BAJAJ-AUTO", "XNYS:BRK.B", "XNYS:BRK B",
        "BINANCE:BTC/USDT", "CRYPTO:BTC/USDT", "OANDA:EUR_USD", "XNFO:NIFTY26DEC24000CE",
        "MT5:EURUSD.a",
    ],
)  # fmt: skip
def test_real_world_symbols_fit(key: str) -> None:
    record = trade(pnl="1", day=1).model_copy(update={"instrument_key": key})
    assert shared_trade(record) is not None


async def test_the_app_runs_the_sharing_loop(tmp_path: Path, registry: Any) -> None:
    app, _ = make_app(tmp_path, registry)
    await app.start()
    try:
        assert "sharing" in app.supervisor.status()
    finally:
        await app.stop()
