"""Exits skip entry-only checks but can never increase exposure; kill-switch flatten orders pass
only market-rule validation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from bot.core.enums import OrderType, Side
from bot.markets import MarketState
from bot.risk.switch_state import KillSwitchState
from bot.risk.tokens import ApprovalKind
from tests.risk.harness import NOW, Harness, aapl, quote_for, replace

SPEC = aapl()


def long_book(h: Harness, qty: str = "100") -> tuple:  # type: ignore[type-arg]
    return (h.position(SPEC, qty, "189.35"),)


class TestExits:
    def test_exit_is_approved_even_when_entries_are_halted(self, h: Harness) -> None:
        h.system.breakers.observe_equity(
            __import__("bot.core.money", fromlist=["Money"]).Money.of(100000, "USD"),
            NOW.date(),
            NOW,
            h.limits,
        )
        h.system.breakers.observe_equity(
            __import__("bot.core.money", fromlist=["Money"]).Money.of(80000, "USD"),
            NOW.date(),
            NOW,
            h.limits,
        )  # drawdown halt
        assert not h.evaluate().approved
        d = h.engine.evaluate_exit(h.exit_request(SPEC, Side.SELL, "100"), h.ctx(book=long_book(h)))
        assert d.approved and d.approved_order.kind is ApprovalKind.EXIT  # type: ignore[union-attr]
        assert [c.name for c in d.checks] == [
            "inputs",
            "account",
            "exit_state",
            "exit_integrity",
            "market_rules",
            "fat_finger",
            "order_rate",
        ]

    def test_exit_skips_blackout_and_sizing_but_not_market_rules(self, h: Harness) -> None:
        from bot.data.events import MarketEvent, StaticEventCalendar

        cal = StaticEventCalendar([MarketEvent(name="FOMC", ts=NOW, markets=frozenset({"XNAS"}))])
        ok = h.engine.evaluate_exit(
            h.exit_request(SPEC, Side.SELL, "40"), h.ctx(book=long_book(h), events=cal)
        )
        assert ok.approved
        after_hours = datetime(2026, 10, 1, 22, 0, tzinfo=UTC)
        h.at(after_hours)
        market_exit = h.engine.evaluate_exit(
            h.exit_request(SPEC, Side.SELL, "40"), h.ctx(book=long_book(h))
        )
        assert (
            not market_exit.approved and market_exit.rejected_by == "market_rules"
        )  # extended: LIMIT only

    def test_exit_that_would_increase_or_reverse_is_rejected(self, h: Harness) -> None:
        ctx = h.ctx(book=long_book(h))
        assert (
            "increase" in h.engine.evaluate_exit(h.exit_request(SPEC, Side.BUY, "10"), ctx).reason
        )
        assert (
            "reverse" in h.engine.evaluate_exit(h.exit_request(SPEC, Side.SELL, "101"), ctx).reason
        )
        assert (
            "reduce-only"
            in h.engine.evaluate_exit(
                h.exit_request(SPEC, Side.SELL, "10", reduce_only=False), ctx
            ).reason
        )
        assert (
            "no open position"
            in h.engine.evaluate_exit(h.exit_request(SPEC, Side.SELL, "10"), h.ctx()).reason
        )

    def test_pending_exits_count(self, h: Harness) -> None:
        pending = (h.pending(SPEC, Side.SELL, "70", "190", reduce_only=True),)
        ctx = h.ctx(book=long_book(h), pending=pending)
        assert h.engine.evaluate_exit(h.exit_request(SPEC, Side.SELL, "30"), ctx).approved
        assert not h.engine.evaluate_exit(h.exit_request(SPEC, Side.SELL, "31"), ctx).approved

    def test_limit_exit_fat_finger_and_freshness(self, h: Harness) -> None:
        ctx = h.ctx(book=long_book(h))
        far = h.exit_request(SPEC, Side.SELL, "10", order_type=OrderType.LIMIT, limit="150.00")
        assert h.engine.evaluate_exit(far, ctx).rejected_by == "fat_finger"
        near = h.exit_request(SPEC, Side.SELL, "10", order_type=OrderType.LIMIT, limit="189.00")
        assert h.engine.evaluate_exit(near, ctx).approved
        stale = quote_for(SPEC, at=NOW - timedelta(seconds=30))
        stale_ctx = h.ctx(book=long_book(h), quote=stale)
        assert not h.engine.evaluate_exit(near, stale_ctx).approved
        assert h.engine.evaluate_exit(
            h.exit_request(SPEC, Side.SELL, "10"), stale_ctx
        ).approved  # market exit

    def test_exit_blocked_by_kill_switch_reconciliation_and_heartbeat(self, h: Harness) -> None:
        req = h.exit_request(SPEC, Side.SELL, "10")
        ctx = h.ctx(book=long_book(h))
        h.system.reconciliation.flag("alpaca", "mismatch")
        assert not h.engine.evaluate_exit(req, ctx).approved
        h.system.reconciliation.clear("alpaca")
        h.system.kill_holder.set(KillSwitchState.FROZEN, reason="t", source="t", at="t")
        assert "kill switch" in h.engine.evaluate_exit(req, ctx).reason
        h.system.kill_holder.set(KillSwitchState.ARMED, reason="t", source="t", at="t")
        h.clock.set(NOW + timedelta(seconds=60))
        assert "heartbeat" in h.engine.evaluate_exit(req, replace(ctx, now=h.clock.now())).reason

    def test_an_unreachable_flag_still_allows_a_protective_exit(self, h: Harness) -> None:
        """DECISIONS 93 (SPEC priority 1): "could not compare" is not "the books differ"."""
        req = h.exit_request(SPEC, Side.SELL, "10")
        ctx = h.ctx(book=long_book(h))
        h.system.reconciliation.flag("alpaca", "unreachable * (timeout)", exits_allowed=True)
        assert h.engine.evaluate_exit(req, ctx).approved
        entry = h.evaluate()  # entries stay blocked by the same flag
        assert not entry.approved and "reconciliation" in entry.reason
        h.system.reconciliation.flag("alpaca", "position_quantity AAPL (ours 10, broker 0)")
        assert not h.engine.evaluate_exit(req, ctx).approved  # a real difference blocks exits

    def test_the_exit_permission_of_a_flag_survives_a_restart(self, h: Harness) -> None:
        from bot.risk.heartbeat import ReconciliationFlags  # noqa: PLC0415

        h.system.reconciliation.flag("alpaca", "unreachable", exits_allowed=True)
        h.system.reconciliation.flag("ibkr", "position_quantity X")
        reloaded = ReconciliationFlags(h.store)
        assert reloaded.reason("alpaca") and not reloaded.blocks_exits("alpaca")
        assert reloaded.blocks_exits("ibkr")
        reloaded.clear("alpaca")
        assert not ReconciliationFlags(h.store).blocks_exits("alpaca")

    def test_a_silent_market_data_feed_blocks_entries_but_not_exits(self, h: Harness) -> None:
        h.system.heartbeats.register("feed", max_silence=timedelta(seconds=30), gates_exits=False)
        h.at(NOW)
        later = NOW + timedelta(seconds=45)
        h.clock.set(later)
        for name in h.system.heartbeats.components:
            if name != "feed":
                h.system.heartbeats.beat(name, later)
        ctx = replace(h.ctx(book=long_book(h)), now=later)
        assert h.engine.evaluate_exit(h.exit_request(SPEC, Side.SELL, "10"), ctx).approved
        entry = h.evaluate(ctx=replace(h.ctx(), now=later))
        assert not entry.approved and "feed" in entry.reason

    def test_exit_rejects_foreign_mode_context(self, h: Harness) -> None:
        from bot.core.enums import Mode

        d = h.engine.evaluate_exit(
            h.exit_request(SPEC, Side.SELL, "10"), replace(h.ctx(book=long_book(h)), mode=Mode.LIVE)
        )
        assert d.fault and not d.approved


class TestFlatten:
    def test_only_while_flattening(self, h: Harness) -> None:
        req = h.exit_request(SPEC, Side.SELL, "100")
        assert (
            "only accepted while"
            in h.engine.evaluate_flatten(req, h.flatten_ctx(SPEC, "100")).reason
        )
        h.system.kill_holder.set(KillSwitchState.FLATTENING, reason="t", source="t", at="t")
        d = h.engine.evaluate_flatten(req, h.flatten_ctx(SPEC, "100"))
        assert d.approved and d.approved_order.kind is ApprovalKind.FLATTEN  # type: ignore[union-attr]

    def test_flatten_bypasses_entry_checks_but_not_market_rules(self, h: Harness) -> None:
        h.system.kill_holder.set(KillSwitchState.FLATTENING, reason="t", source="t", at="t")
        h.limits_path.write_text("tampered")  # even broken limits do not stop the kill switch
        h.clock.set(NOW + timedelta(minutes=10))  # no heartbeats, stale everything
        req = h.exit_request(SPEC, Side.SELL, "100")
        assert h.engine.evaluate_flatten(
            req, h.flatten_ctx(SPEC, "100", now=h.clock.now())
        ).approved
        weekend = datetime(2026, 10, 3, 15, tzinfo=UTC)
        closed = h.engine.evaluate_flatten(
            req, h.flatten_ctx(SPEC, "100", now=weekend, market=MarketState(as_of=weekend))
        )
        assert not closed.approved and closed.rejected_by == "market_rules"
        increase = h.exit_request(SPEC, Side.BUY, "10")
        assert not h.engine.evaluate_flatten(
            increase, h.flatten_ctx(SPEC, "100", now=h.clock.now())
        ).approved

    def test_freeze_quantity_is_flagged_for_slicing(self, h: Harness) -> None:
        from tests.samples import nifty_future

        spec = nifty_future()
        h.system.kill_holder.set(KillSwitchState.FLATTENING, reason="t", source="t", at="t")
        when = datetime(2026, 10, 1, 5, 0, tzinfo=UTC)
        req = h.exit_request(spec, Side.SELL, "3600")
        req = req.model_copy(
            update={
                "product": __import__("bot.core.enums", fromlist=["ProductType"]).ProductType.NRML
            }
        )
        d = h.engine.evaluate_flatten(
            req, h.flatten_ctx(spec, "3600", now=when, market=MarketState(as_of=when))
        )
        assert d.approved and d.approved_order.requires_slicing  # type: ignore[union-attr]
        assert d.approved_order.freeze_quantity == D(1800)  # type: ignore[union-attr]


@settings(max_examples=300, deadline=None, suppress_health_check=list(HealthCheck))
@given(
    position=st.integers(min_value=-500, max_value=500),
    pending=st.integers(min_value=0, max_value=500),
    qty=st.integers(min_value=1, max_value=1200),
    side=st.sampled_from([Side.BUY, Side.SELL]),
)
def test_property_an_approved_exit_never_increases_exposure(
    tmp_path_factory: object, position: int, pending: int, qty: int, side: Side
) -> None:
    import tempfile
    from datetime import date
    from pathlib import Path

    from bot.data.calendars import exchange_calendars_factory
    from bot.markets import build_registry

    global _REG  # noqa: PLW0603 - build the registry once for all examples
    try:
        registry = _REG
    except NameError:
        registry = _REG = build_registry(
            date(2026, 10, 1), baseline_factory=exchange_calendars_factory
        )
    with tempfile.TemporaryDirectory() as tmp:
        h = Harness(Path(tmp), registry)
        book = (h.position(SPEC, str(position), "189.35"),) if position else ()
        closing = Side.SELL if position > 0 else Side.BUY
        pend = (
            (h.pending(SPEC, closing, str(pending), "189.35", reduce_only=True),)
            if pending and position
            else ()
        )
        d = h.engine.evaluate_exit(
            h.exit_request(SPEC, side, str(qty)), h.ctx(book=book, pending=pend)
        )
        if d.approved:
            signed = qty if side is Side.BUY else -qty
            other_exits = -pending if position > 0 else pending
            after = position + signed + (other_exits if pend else 0)
            assert abs(after) <= abs(position) and (after == 0 or (after > 0) == (position > 0))
        h.journal.dispose()
