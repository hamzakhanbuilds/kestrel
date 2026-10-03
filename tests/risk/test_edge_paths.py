"""Error paths that must still fail closed or degrade safely."""

from __future__ import annotations

import base64
import os
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest

from bot.core.dataio import dump_json
from bot.core.enums import Side
from bot.core.journal import EventType
from bot.core.money import Money
from bot.markets import MarketState
from bot.risk.ceilings import SellerCeilings
from bot.risk.errors import StateError
from bot.risk.keys import StaticKeyProvider, key_fingerprint
from bot.risk.limits import profile_limits
from bot.risk.signing import SignedLimitsSource, read_verified, write_signed_limits
from bot.risk.sizing import SizingInputs, VolTargetInputs, size_position
from bot.risk.state import JournalStateStore
from bot.risk.switch_state import KillSwitchState
from bot.risk.tokens import (  # noqa: PLC2701 - craft valid-MAC tokens
    MemoryNonceStore,
    _mac,
    verify_approval,
)
from tests.risk.harness import ADAPTER, NOW, TOKEN_KEY, Harness, aapl
from tests.risk.test_killswitch import MockOMS, target


class TestKillSwitchDegradedPaths:
    async def test_adapter_errors_zero_positions_and_no_fallback_price(self, h: Harness) -> None:
        weekend = NOW.replace(day=3)
        h.at(NOW)

        class Flaky(MockOMS):
            async def flatten_targets(self, adapter: str) -> list[Any]:
                if adapter == "broken":
                    raise ConnectionError("positions unavailable")
                return await super().flatten_targets(adapter)

            async def submit(self, approved: Any, adapter: str) -> None:
                if approved.request.instrument.symbol == "BADSUBMIT":
                    raise TimeoutError("broker timeout")
                await super().submit(approved, adapter)

        bad_submit = aapl().model_copy(
            update={"instrument": aapl().instrument.model_copy(update={"symbol": "BADSUBMIT"})}
        )
        oms = Flaky(
            {
                ADAPTER: [target(aapl(), "0"), target(bad_submit, "5")],
                "broken": [],
                "closed": [
                    target(aapl(), "5", adapter="closed", market=MarketState(as_of=weekend))
                ],
            },
            latency=0.01,
        )
        report = await h.system.kill_switch(oms, h.clock).flatten("t", "t")
        assert report.state is KillSwitchState.FLATTEN_INCOMPLETE
        assert "positions:broken" in report.errors
        assert any("BADSUBMIT" in k for k in report.errors)
        assert oms.submitted == []

    async def test_freeze_cancellation_timeout_is_reported(self, h: Harness) -> None:
        oms = MockOMS({ADAPTER: []}, latency=1.5)
        report = await h.system.kill_switch(oms, h.clock, budget=timedelta(seconds=1)).freeze(
            "t", "t"
        )
        assert report.state is KillSwitchState.FROZEN and "cancel" in report.errors

    async def test_no_fallback_price_leaves_position_pending(self, h: Harness) -> None:
        from datetime import UTC, datetime

        from tests.samples import nse_equity

        when = datetime(2026, 10, 1, 3, 35, tzinfo=UTC)  # NSE pre-open: market orders refused
        h.at(when)
        spec = nse_equity().model_copy(update={"circuit_pct": None})
        oms = MockOMS({ADAPTER: [target(spec, "10", market=MarketState(as_of=when))]}, latency=0.01)
        report = await h.system.kill_switch(oms, h.clock).flatten("t", "t")
        assert report.pending and "ORDER_TYPE_NOT_ALLOWED" in report.pending[0]


def craft(approved: Any, **payload_changes: Any) -> Any:
    v, body, _ = approved.token.split(".")
    payload = __import__("json").loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    payload.update(payload_changes)
    raw = payload_changes.pop("__raw__", None) if "__raw__" in payload_changes else None
    text = raw if raw is not None else dump_json(payload)
    new_body = base64.urlsafe_b64encode(text.encode()).rstrip(b"=").decode()
    signed = f"{v}.{new_body}"
    return approved.model_copy(update={"token": f"{signed}.{_mac(TOKEN_KEY, signed)}"})


class TestTokensWithValidMac:
    """Even a token with a correct MAC (e.g. from a compromised issuer) must be internally consistent."""

    def check(self, approved: Any) -> str:
        return verify_approval(
            approved,
            key_provider=StaticKeyProvider(TOKEN_KEY),
            now=NOW,
            nonce_store=MemoryNonceStore(),
        ).reason

    def test_bad_timestamps_key_id_and_payload_shape(self, h: Harness) -> None:
        approved = h.evaluate().approved_order
        assert "no valid timestamps" in self.check(craft(approved, iat="not-a-date"))
        assert "no valid timestamps" in self.check(craft(approved, exp=None))
        assert "key id mismatch" in self.check(craft(approved, kid=key_fingerprint(b"z" * 32)))
        v, _, _ = approved.token.split(".")
        for raw in (b"[1, 2]", b"\xff\xfe"):
            body = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
            forged = approved.model_copy(
                update={"token": f"{v}.{body}.{_mac(TOKEN_KEY, f'{v}.{body}')}"}
            )
            assert "unreadable" in self.check(forged)
        missing_nonce = craft(approved, nonce=None)
        assert "no nonce" in self.check(missing_nonce)


class TestSigningAndStateFailures:
    def test_atomic_write_cleans_up_on_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(src: str, dst: Any) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(os, "replace", boom)
        with pytest.raises(OSError):
            write_signed_limits(
                profile_limits("balanced"),
                tmp_path / "l.yaml",
                StaticKeyProvider(b"k" * 32),
                SellerCeilings.product_maximums(),
            )
        assert list(tmp_path.iterdir()) == []

    def test_unreadable_limits_file(self, tmp_path: Path) -> None:
        folder = tmp_path / "risk_limits.yaml"
        folder.mkdir()
        with pytest.raises(Exception, match="cannot read"):
            read_verified(folder, StaticKeyProvider(b"k" * 32))
        source = SignedLimitsSource(
            tmp_path / "x.yaml", StaticKeyProvider(b"k" * 32), SellerCeilings.product_maximums()
        )
        assert source.path == tmp_path / "x.yaml"

    def test_journal_state_store_translates_failures(self) -> None:
        class BrokenJournal:
            def get_state(self, key: str) -> Any:
                raise OSError("db locked")

            def put_state(self, key: str, value: Any) -> Any:
                raise OSError("db locked")

        store = JournalStateStore(BrokenJournal())  # type: ignore[arg-type]
        with pytest.raises(StateError):
            store.load("x")
        with pytest.raises(StateError):
            store.save("x", {})


class TestMisc:
    def test_vol_target_with_zero_entry_does_not_cap(self) -> None:
        r = size_position(
            SizingInputs(
                equity=Money.of(100000, "USD"),
                risk_pct=D("0.5"),
                entry=D(0),
                stop=D(-1),
                multiplier=D(1),
                price_divisor=D(1),
                fx_to_base=D(1),
                quantity_step=D(1),
                vol_target=VolTargetInputs(D(10), D(20)),
            )
        )
        assert r.quantity == D(500) and r.limited_by == "risk_budget"

    def test_flatten_decisions_are_journalled(self, h: Harness) -> None:
        h.system.kill_holder.set(KillSwitchState.FLATTENING, reason="t", source="t", at="t")
        d = h.engine.evaluate_flatten(
            h.exit_request(aapl(), Side.SELL, "10"), h.flatten_ctx(aapl(), "10")
        )
        assert d.approved
        payload = h.journal.events(event_type=EventType.RISK_DECISION)[-1].payload
        assert payload["inputs"]["flatten_context"]["position"] == "10"
        assert payload["decision"]["kind"] == "flatten"


class TestMoreBehaviour:
    def test_crypto_entry_on_a_24_7_venue(self, h: Harness) -> None:
        from bot.core.enums import AssetClass
        from bot.core.instruments import Instrument, InstrumentSpec
        from bot.core.ticks import TickTable
        from bot.data.fx import FXRate
        from tests.risk.harness import quote_for

        spec = InstrumentSpec(
            instrument=Instrument(
                symbol="BTCUSDT", exchange="CRYPTO", asset_class=AssetClass.CRYPTO, currency="USDT"
            ),
            tick_table=TickTable.flat("0.01"),
            qty_step=D("0.00001"),
            allows_fractional=True,
        )
        h.fx.set_rate(FXRate("USDT", "USD", D("1.0001"), NOW, "t"))
        q = quote_for(spec, last="65000.00")
        d = h.evaluate(
            h.signal(
                spec, entry_price=D("65000.00"), stop_price=D("60000.00"), target_price=D(75000)
            ),
            h.ctx(spec, quote=q, freshness=h.guard.evaluate(q, NOW), atr=D(1000), adv=D(50000)),
        )
        assert d.approved, d.reason
        # 500 USD / (5000 USDT x 1.0001) = 0.099990... -> 0.09999 BTC (step 0.00001), never rounded up
        assert d.approved_order.request.quantity == D("0.09999")  # type: ignore[union-attr]

    def test_min_adv_met_exactly(self, h: Harness) -> None:
        h.rewrite_limits(
            profile_limits("balanced").model_copy(update={"min_average_daily_volume": D(1_000_000)})
        )
        assert h.evaluate(ctx=h.ctx(adv=D(1_000_000))).approved

    def test_reporting_before_any_breaker_anchor(self, h: Harness) -> None:
        names = {u.name for u in h.system.read_only_view().utilization(h.ctx())}
        assert "daily_loss" not in names and "gross_exposure" in names

    def test_ledger_with_explicit_reservation_and_adapter_filter(self, h: Harness) -> None:
        from bot.risk.ledger import SettlementLedger

        ledger = SettlementLedger(Money.of(1000, "USD"), reserved=Money.of(300, "USD"))
        assert ledger.available_to_buy(NOW.date()).amount == D(700)
        ctx = h.ctx(
            book=(h.position(aapl(), "5", "10"), h.position(aapl(), "7", "10", adapter="other"))
        )
        assert ctx.position_quantity("XNAS:AAPL", "other") == D(7) and ctx.position_quantity(
            "XNAS:AAPL"
        ) == D(12)
