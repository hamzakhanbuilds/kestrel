"""Stops registry (bug #9), synthetic stops, margin monitor, ramp-up, rate limiter, ledger,
heartbeats, TOTP (RFC 6238 vectors), spreads and the reporting view."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from bot.core.enums import AssetClass, Mode, OptionType, OrderType, ProductType, Side
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.money import Money
from bot.risk.heartbeat import HeartbeatRegistry, ReconciliationFlags
from bot.risk.keys import StaticKeyProvider
from bot.risk.ledger import PendingSettlement, SettlementLedger
from bot.risk.limits import RiskLimits, profile_limits
from bot.risk.margin import MarginLevel, margin_level, margin_usage_pct, reduce_actions
from bot.risk.options import SpreadError, SpreadLeg, VerticalSpread, vertical_max_loss_per_share
from bot.risk.rampup import RampUpTracker
from bot.risk.ratelimit import DuplicateGuard, OrderRateLimiter
from bot.risk.state import MemoryStateStore
from bot.risk.stops import (
    GapMode,
    ProtectiveStopRegistry,
    StopAction,
    StopKind,
    StopPolicy,
    StopRecord,
    SyntheticStop,
    check_synthetic_stop,
    trail_stop,
)
from bot.risk.tokens import ApprovalKind
from bot.risk.twofactor import TotpVerifier, hotp, totp_at
from tests.risk.harness import NOW, Harness, aapl, quote_for

T0 = datetime(2026, 10, 1, 15, tzinfo=UTC)


def stop(qty: str, side: Side = Side.BUY, adapter: str = "a", key: str = "XNAS:AAPL") -> StopRecord:
    return StopRecord(adapter, key, side, D(180), D(qty), StopKind.NATIVE, "S1", T0)


class TestProtectiveStops:
    def test_stop_must_cover_every_partial_fill(self) -> None:
        reg = ProtectiveStopRegistry(grace=timedelta(seconds=10))
        reg.upsert(stop("10"))
        fills = [D(10), D(20), D(35)]  # fragmented fills grow the position
        results = [
            reg.audit([("a", "XNAS:AAPL", q)], T0 + timedelta(seconds=i * 4))[0]
            for i, q in enumerate(fills)
        ]
        assert [r.action for r in results] == [StopAction.OK, StopAction.ALERT, StopAction.ALERT]
        assert results[2].unprotected_quantity == D(25)
        late = reg.audit([("a", "XNAS:AAPL", D(35))], T0 + timedelta(seconds=20))[0]
        assert late.action is StopAction.FLATTEN  # uncovered longer than the grace period
        reg.upsert(stop("35"))
        assert (
            reg.audit([("a", "XNAS:AAPL", D(35))], T0 + timedelta(seconds=21))[0].action
            is StopAction.OK
        )

    def test_wrong_side_oversized_and_leftover_stops(self) -> None:
        reg = ProtectiveStopRegistry(grace=timedelta(seconds=10))
        reg.upsert(stop("10", Side.BUY))
        assert reg.audit([("a", "XNAS:AAPL", D(-10))], T0)[0].unprotected_quantity == D(
            10
        )  # protects a long
        reg.upsert(stop("50"))
        assert (
            reg.audit([("a", "XNAS:AAPL", D(10))], T0)[0].action is StopAction.RESIZE
        )  # could flip the book
        leftover = reg.audit([("a", "XNAS:AAPL", D(0))], T0)
        assert leftover[0].action is StopAction.RESIZE and "flat" in leftover[0].message
        reg.remove("a", "XNAS:AAPL")
        assert reg.get("a", "XNAS:AAPL") is None and reg.audit([], T0) == []
        with pytest.raises(ValueError):
            reg.upsert(stop("0"))

    def test_trailing_stop_only_tightens(self) -> None:
        s = SyntheticStop(Side.BUY, D(95), T0, D(100))
        policy = StopPolicy(trailing_amount=D(5))
        s = trail_stop(s, D(110), policy)
        assert s.stop_price == D(105) and s.best_price == D(110)
        assert trail_stop(s, D(101), policy).stop_price == D(105)  # never loosens
        short = trail_stop(SyntheticStop(Side.SELL, D(105), T0, D(100)), D(90), policy)
        assert short.stop_price == D(95)
        atr_policy = StopPolicy(trailing_amount=D(10), trailing_atr_multiple=D(2))
        assert trail_stop(
            SyntheticStop(Side.BUY, D(80), T0, D(100)), D(100), atr_policy, atr=D(3)
        ).stop_price == D(94)
        assert trail_stop(
            SyntheticStop(Side.BUY, D(80), T0, D(100)), D(120), StopPolicy()
        ).stop_price == D(80)

    def test_synthetic_stop_triggers_time_stop_and_gaps(self) -> None:
        long = SyntheticStop(Side.BUY, D(95), T0, D(100))
        policy = StopPolicy()
        assert check_synthetic_stop(long, price=D(96), now=T0, policy=policy) is None
        assert (
            check_synthetic_stop(long, price=D(95), now=T0, policy=policy).order_type
            is OrderType.MARKET
        )  # type: ignore[union-attr]
        timed = StopPolicy(time_stop_seconds=3600)
        assert (
            check_synthetic_stop(
                long, price=D(99), now=T0 + timedelta(hours=1), policy=timed
            ).reason
            == "time stop"
        )  # type: ignore[union-attr]
        gap = check_synthetic_stop(
            long, price=D(90), now=T0, policy=policy, session_open_price=D(90)
        )
        assert gap is not None and gap.order_type is OrderType.MARKET and "gap" in gap.reason
        illiquid = StopPolicy(gap_mode=GapMode.LIMIT_WITH_OFFSET, limit_offset_ticks=4)
        limit = check_synthetic_stop(
            long, price=D(90), now=T0, policy=illiquid, session_open_price=D(90), tick=D("0.05")
        )
        assert (
            limit is not None
            and limit.order_type is OrderType.LIMIT
            and limit.limit_price == D("89.80")
        )
        short = SyntheticStop(Side.SELL, D(105), T0, D(100))
        short_gap = check_synthetic_stop(
            short, price=D(110), now=T0, policy=illiquid, session_open_price=D(110), tick=D("0.05")
        )
        assert short_gap.limit_price == D("110.20")  # type: ignore[union-attr]
        assert (
            check_synthetic_stop(
                short, price=D(104), now=T0, policy=policy, session_open_price=D(101)
            )
            is None
        )


class TestMarginMonitor:
    def test_levels_and_reduce_order(self, h: Harness) -> None:
        lim = profile_limits("balanced")
        acct = h.account(equity="100000", margin_used="75000", margin_available="25000").summary
        assert margin_usage_pct(acct) == D(75) and margin_level(acct, lim) is MarginLevel.WARNING
        crit = h.account(margin_used="95000", margin_available="5000").summary
        assert margin_level(crit, lim) is MarginLevel.CRITICAL
        assert (
            margin_level(h.account(margin_used="0", margin_available="0").summary, lim)
            is MarginLevel.NORMAL
        )
        assert margin_usage_pct(h.account(margin_used="10", margin_available="-10").summary) == D(
            100
        )
        spec_b = aapl().model_copy(
            update={"instrument": aapl().instrument.model_copy(update={"symbol": "B"})}
        )
        book = [
            h.position(aapl(), "10", "100", stop_price=D(99)),  # risk 10
            h.position(spec_b, "5", "100"),  # no stop: whole 500 at risk
            h.position(
                aapl().model_copy(
                    update={"instrument": aapl().instrument.model_copy(update={"symbol": "Z"})}
                ),
                "0",
                "1",
            ),
        ]
        actions = reduce_actions(book, h.fx, "USD")
        assert [a.instrument_key for a in actions] == ["XNAS:B", "XNAS:AAPL"]
        assert actions[0].risk.amount == D(500)

    def test_engine_blocks_entries_at_warning(self, h: Harness) -> None:
        acct = h.account(margin_used="75000", margin_available="25000")
        d = h.evaluate(ctx=h.ctx(accounts=(acct,)))
        assert not d.approved and "margin usage" in d.reason


class TestRampUp:
    def test_first_ten_live_days_and_version_change(self) -> None:
        tracker, lim = RampUpTracker(MemoryStateStore()), RiskLimits()
        days = [date(2026, 10, 1) + timedelta(days=i) for i in range(12)]
        for i, day in enumerate(days[:10]):
            st = tracker.status(lim, Mode.LIVE, "s", "1", day)
            assert st.multiplier == D("0.5") and st.account_days == i + 1
            tracker.record_approval(Mode.LIVE, "s", "1", day)
        assert tracker.status(lim, Mode.LIVE, "s", "1", days[10]).multiplier == D(1)
        new_version = tracker.status(lim, Mode.LIVE, "s", "2", days[10])
        assert new_version.multiplier == D("0.5") and "v2" in new_version.reason
        tracker.record_approval(Mode.LIVE, "s", "2", days[10])
        tracker.record_approval(Mode.LIVE, "s", "2", days[10])  # same day twice counts once
        assert tracker.status(lim, Mode.LIVE, "s", "2", days[11]).strategy_days == 2
        assert tracker.status(lim, Mode.PAPER, "s", "9", days[0]).multiplier == D(1)
        tracker.record_approval(Mode.PAPER, "p", "1", days[0])  # ignored

    def test_disable_needs_acknowledgment(self) -> None:
        store = MemoryStateStore()
        tracker = RampUpTracker(store)
        off = RiskLimits(ramp_up_enabled=False)
        st = tracker.status(off, Mode.LIVE, "s", "1", date(2026, 10, 1))
        assert st.multiplier == D("0.5") and "not acknowledged" in st.reason
        with pytest.raises(ValueError):
            tracker.acknowledge_disable("", "short", T0)
        tracker.acknowledge_disable("owner", "I understand live positions will be full size", T0)
        assert RampUpTracker(store).status(
            off, Mode.LIVE, "s", "1", date(2026, 10, 1)
        ).multiplier == D(1)
        tracker.withdraw_disable()
        assert RampUpTracker(store).status(
            off, Mode.LIVE, "s", "1", date(2026, 10, 1)
        ).multiplier == D("0.5")

    def test_engine_halves_live_size(self, tmp_path: object, registry: object) -> None:
        from pathlib import Path

        h = Harness(Path(str(tmp_path)), registry, mode=Mode.LIVE)  # type: ignore[arg-type]
        d = h.evaluate()
        assert d.approved and d.approved_order.request.quantity == D(27)  # type: ignore[union-attr]
        assert d.approved_order.request.client_order_id.startswith("L-")  # type: ignore[union-attr]
        h.journal.dispose()


class TestRateLedgerHeartbeat:
    def test_rate_limiter_windows(self) -> None:
        rl = OrderRateLimiter()
        for i in range(3):
            assert rl.check(T0, 3, 10) is None
            rl.record(T0 + timedelta(milliseconds=i))
        assert "per second" in (rl.check(T0 + timedelta(milliseconds=500), 3, 10) or "")
        assert rl.check(T0 + timedelta(seconds=2), 3, 10) is None
        assert "per minute" in (rl.check(T0 + timedelta(seconds=2), 30, 3) or "")
        assert rl.count_last_minute(T0 + timedelta(minutes=2)) == 0
        assert "per second" in (rl.check(T0, 3, 10, orders=4) or "")

    def test_duplicate_guard_normalises_and_expires(self) -> None:
        g = DuplicateGuard()
        g.record("X", "BUY", D("10.0"), "s", T0)
        assert g.check("X", "BUY", D(10), "s", T0 + timedelta(seconds=5), timedelta(seconds=10))
        assert (
            g.check("X", "BUY", D(10), "s", T0 + timedelta(seconds=10), timedelta(seconds=10))
            is None
        )
        assert g.check("X", "SELL", D(10), "s", T0, timedelta(seconds=10)) is None
        g.record("Y", "BUY", D(1), "s", T0 + timedelta(hours=2))  # prunes the old entry
        assert (
            g.check("X", "BUY", D(10), "s", T0 + timedelta(seconds=1), timedelta(hours=5)) is None
        )

    def test_settlement_ledger(self) -> None:
        ledger = SettlementLedger(Money.of(1000, "USD"))
        ledger.add_pending(PendingSettlement(Money.of(500, "USD"), date(2026, 10, 2), "sale"))
        ledger.add_pending(PendingSettlement(Money.of(-200, "USD"), date(2026, 10, 3), "purchase"))
        ledger.reserve(Money.of(100, "USD"))
        assert ledger.available_to_buy(date(2026, 10, 1)).amount == D(
            700
        )  # unsettled credit excluded
        assert ledger.available_to_buy(date(2026, 10, 2)).amount == D(1200)
        assert ledger.unsettled_credits(date(2026, 10, 1)).amount == D(500)
        with pytest.raises(ValueError):
            ledger.add_pending(PendingSettlement(Money.of(1, "EUR"), date(2026, 10, 2)))

    def test_heartbeats(self) -> None:
        hb = HeartbeatRegistry()
        hb.register(
            "feed",
            max_silence=timedelta(seconds=5),
            prolonged_after=timedelta(seconds=30),
            auto_flatten=True,
        )
        hb.register("broker:x", max_silence=timedelta(seconds=5), adapter="x")
        assert hb.status(T0).missing == ("broker:x", "feed")  # never beat = missing
        hb.beat("feed", T0)
        hb.beat("broker:x", T0)
        hb.beat("feed", T0 - timedelta(seconds=10))  # older beat ignored
        assert hb.status(T0 + timedelta(seconds=4)).healthy
        late = hb.status(T0 + timedelta(seconds=40))
        assert late.missing == ("broker:x", "feed") and late.flatten_requested == ("feed",)
        assert hb.status(T0 + timedelta(seconds=4), adapter="y").missing == ()
        with pytest.raises(KeyError):
            hb.beat("nope", T0)

    def test_reconciliation_flags_persist(self) -> None:
        store = MemoryStateStore()
        ReconciliationFlags(store).flag("x", "diff")
        assert ReconciliationFlags(store).flagged == {"x": "diff"}


class TestTotp:
    SECRET = b"12345678901234567890"

    @pytest.mark.parametrize(
        ("ts", "code"),
        [
            (59, "94287082"),
            (1111111109, "07081804"),
            (1234567890, "89005924"),
            (2000000000, "69279037"),
            (20000000000, "65353130"),
        ],
    )
    def test_rfc6238_sha1_vectors(self, ts: int, code: str) -> None:
        at = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(seconds=ts)
        assert totp_at(self.SECRET, at, digits=8) == code

    def test_rfc4226_hotp(self) -> None:
        assert [hotp(self.SECRET, c) for c in range(3)] == ["755224", "287082", "359152"]

    def test_verifier_window_replay_and_format(self) -> None:
        key = StaticKeyProvider(self.SECRET, min_bytes=16)
        v = TotpVerifier(key)
        assert not v.verify("u", "12345", T0) and not v.verify("u", "abcdef", T0)
        prev = totp_at(self.SECRET, T0 - timedelta(seconds=30))
        assert v.verify("u", prev, T0)  # one step of clock skew allowed
        assert not v.verify("u", prev, T0)  # replay refused
        assert not v.verify("u", totp_at(self.SECRET, T0 - timedelta(minutes=5)), T0)
        assert TotpVerifier.secret_from_base32("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ") == self.SECRET

        class Broken:
            def get_key(self) -> bytes:
                raise RuntimeError("keychain")

        assert not TotpVerifier(Broken()).verify("u", "123456", T0)  # type: ignore[arg-type]


def option(strike: str, kind: OptionType = OptionType.CALL, **kw: object) -> InstrumentSpec:
    fields: dict[str, object] = {"multiplier": D(100), "allows_short": True, **kw}
    return InstrumentSpec(
        instrument=Instrument(
            symbol=f"AAPL261120{kind.value[0]}{strike}",
            exchange="XCBO",
            asset_class=AssetClass.OPTION,
            currency="USD",
            underlying="AAPL",
            expiry=date(2026, 11, 20),
            strike=D(strike),
            option_type=kind,
        ),
        **fields,  # type: ignore[arg-type]
    )


class TestSpreads:
    def spread(
        self,
        long_k: str,
        short_k: str,
        long_px: str,
        short_px: str,
        kind: OptionType = OptionType.CALL,
    ) -> VerticalSpread:
        return VerticalSpread(
            SpreadLeg(option(long_k, kind), Side.BUY, D(long_px)),
            SpreadLeg(option(short_k, kind), Side.SELL, D(short_px)),
            "credit",
            "1",
            "test",
        )

    def test_max_loss_for_every_vertical(self) -> None:
        assert vertical_max_loss_per_share(self.spread("190", "200", "5", "2")) == D(
            3
        )  # bull call debit
        assert vertical_max_loss_per_share(self.spread("200", "190", "2", "5")) == D(
            7
        )  # bear call credit
        assert vertical_max_loss_per_share(
            self.spread("200", "190", "8", "4", OptionType.PUT)
        ) == D(4)  # bear put debit
        assert vertical_max_loss_per_share(
            self.spread("190", "200", "4", "8", OptionType.PUT)
        ) == D(6)  # bull put credit

    def test_invalid_spreads(self) -> None:
        with pytest.raises(SpreadError):
            vertical_max_loss_per_share(self.spread("190", "190", "5", "2"))
        with pytest.raises(SpreadError):
            vertical_max_loss_per_share(self.spread("190", "200", "1", "5"))  # impossible prices
        mixed = VerticalSpread(
            SpreadLeg(option("190"), Side.BUY, D(5)),
            SpreadLeg(option("200", OptionType.PUT), Side.SELL, D(2)),
            "s",
            "1",
            "r",
        )
        with pytest.raises(SpreadError):
            vertical_max_loss_per_share(mixed)
        reversed_sides = VerticalSpread(
            SpreadLeg(option("190"), Side.SELL, D(5)),
            SpreadLeg(option("200"), Side.BUY, D(2)),
            "s",
            "1",
            "r",
        )
        with pytest.raises(SpreadError):
            vertical_max_loss_per_share(reversed_sides)
        with pytest.raises(SpreadError):
            vertical_max_loss_per_share(
                VerticalSpread(
                    SpreadLeg(aapl(), Side.BUY, D(5)),
                    SpreadLeg(option("200"), Side.SELL, D(2)),
                    "s",
                    "1",
                    "r",
                )
            )
        with pytest.raises(SpreadError):
            vertical_max_loss_per_share(
                VerticalSpread(
                    SpreadLeg(option("190"), Side.BUY, D(5)),
                    SpreadLeg(option("200", multiplier=D(10)), Side.SELL, D(2)),
                    "s",
                    "1",
                    "r",
                )
            )
        with pytest.raises(SpreadError):
            vertical_max_loss_per_share(self.spread("190", "200", "-1", "2"))

    def ctxs(self, h: Harness, spread: VerticalSpread, **kw: object):  # type: ignore[no-untyped-def]
        out = []
        for leg in (spread.long_leg, spread.short_leg):
            q = quote_for(leg.spec, last=str(leg.limit_price), spread="0.05")
            out.append(
                h.ctx(
                    leg.spec,
                    quote=q,
                    freshness=h.guard.evaluate(q, NOW),
                    atr=D(1),
                    options_opt_in=True,
                    **kw,
                )
            )
        return out

    def test_engine_sizes_a_credit_spread_by_its_max_loss(self, h: Harness) -> None:
        spread = self.spread("200", "190", "2.00", "5.00")  # bear call: credit 3, max loss 7 x 100
        small = h.engine.evaluate_spread(spread, *self.ctxs(h, spread))
        assert not small.approved and "too small" in small.reason  # 500 / 700 rounds down to 0
        rich = (h.account(equity="1000000"),)
        d = h.engine.evaluate_spread(spread, *self.ctxs(h, spread, accounts=rich))
        assert d.approved, d.reason
        legs = d.approved_orders
        assert len(legs) == 2 and all(a.kind is ApprovalKind.SPREAD_LEG for a in legs)
        assert legs[0].group_id == legs[1].group_id == d.decision_id
        assert [a.request.side for a in legs] == [Side.BUY, Side.SELL]
        assert [a.request.quantity for a in legs] == [D(7), D(7)]  # 5,000 risk / 700 per spread
        assert legs[0].risk_amount.amount == D(4900)  # type: ignore[union-attr]
        assert all(h.system.verify_approval(a, NOW).ok for a in legs)
        again = h.engine.evaluate_spread(spread, *self.ctxs(h, spread, accounts=rich))
        assert again.rejected_by == "duplicate"

    def test_spread_rejections(self, h: Harness) -> None:
        spread = self.spread("200", "190", "2.00", "5.00")
        long_ctx, short_ctx = self.ctxs(h, spread)
        from tests.risk.harness import replace

        assert (
            "opted into options"
            in h.engine.evaluate_spread(
                spread, replace(long_ctx, options_opt_in=False), short_ctx
            ).reason
        )
        bad = self.spread("190", "190", "5", "2")
        assert "not a supported" in h.engine.evaluate_spread(bad, *self.ctxs(h, bad)).reason
        assert h.engine.evaluate_spread(spread, short_ctx, long_ctx).fault  # contexts swapped
        h.rewrite_limits(profile_limits("conservative"))
        assert "switched off" in h.engine.evaluate_spread(spread, long_ctx, short_ctx).reason


class TestReporting:
    def test_utilization_and_strategy_risk(self, h: Harness) -> None:
        view = h.system.read_only_view()
        h.evaluate()  # seeds the breaker anchors (day start / HWM)
        book = (
            h.position(aapl(), "50", "200", stop_price=D(190), strategy_id="trend"),
            h.position(
                aapl().model_copy(
                    update={"instrument": aapl().instrument.model_copy(update={"symbol": "F"})}
                ),
                "-20",
                "100",
                product=ProductType.MARGIN,
            ),
        )
        util = {
            u.name: u
            for u in view.utilization(h.ctx(book=book, accounts=(h.account(equity="99000"),)))
        }
        assert util["gross_exposure"].current == D(12000) / D(99000)
        assert util["open_positions"].current == D(2) and util["open_positions"].unit == "count"
        assert util["leverage"].current == D(2000) / D(99000)
        assert util["daily_loss"].current == D(1) and util["daily_loss"].used_pct == D(50)
        assert util["drawdown"].limit == D(12)
        risk = view.strategy_risk(h.ctx(book=book))
        assert risk["trend"] == D("0.5") and risk["unassigned"] == D(2)
        assert view.breakers(NOW.date()).high_water_mark == D(100000)
        assert view.kill_switch().value == "armed"
        assert view.ramp_up(Mode.LIVE, "trend", "1.0", NOW.date()).multiplier == D("0.5")
        assert view.utilization(h.ctx(accounts=(h.account(equity="0"),))) == []
        assert view.strategy_risk(h.ctx(accounts=(h.account(equity="0"),))) == {}
