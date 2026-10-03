"""Circuit breakers trip at the right threshold on equity incl. unrealized P&L, persist across
restarts, and the drawdown halt needs a 2FA re-arm."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from bot.core.money import Money
from bot.risk.alerts import MemoryAlertSink
from bot.risk.breakers import BreakerBoard
from bot.risk.errors import StateError
from bot.risk.keys import StaticKeyProvider
from bot.risk.limits import profile_limits
from bot.risk.state import MemoryStateStore
from bot.risk.twofactor import TotpVerifier, totp_at
from tests.risk.harness import NOW, Harness

LIMITS = profile_limits("balanced")  # daily 2 %, weekly 4 %, drawdown 12 %, 4 losses
T = datetime(2026, 10, 1, 15, tzinfo=UTC)
MON, THU, FRI = date(2026, 9, 28), date(2026, 10, 1), date(2026, 10, 2)


def usd(x: str) -> Money:
    return Money.of(x, "USD")


def board(store: MemoryStateStore | None = None) -> BreakerBoard:
    return BreakerBoard(store or MemoryStateStore(), MemoryAlertSink())


class TestThresholds:
    def test_daily_loss_trips_exactly_at_the_limit(self) -> None:
        b = board()
        b.observe_equity(usd("100000"), THU, T, LIMITS)
        assert b.observe_equity(usd("98000.01"), THU, T, LIMITS) == []
        assert b.entry_block_reason("s", THU) is None
        assert b.observe_equity(usd("98000"), THU, T, LIMITS) == ["daily_loss"]
        assert "daily-loss" in (b.entry_block_reason("s", THU) or "")
        assert b.observe_equity(usd("97000"), THU, T, LIMITS) == []  # reported once
        b.observe_equity(usd("97000"), FRI, T, LIMITS)
        assert b.entry_block_reason("s", FRI) is None  # next session: clear (new day anchor)

    def test_weekly_loss_across_days_and_reset_next_week(self) -> None:
        b = board()
        b.observe_equity(usd("100000"), MON, T, LIMITS)
        b.observe_equity(usd("98500"), date(2026, 9, 29), T, LIMITS)  # -1.5 % that day
        b.observe_equity(usd("97100"), date(2026, 9, 30), T, LIMITS)  # day -1.42 %, week -2.9 %
        assert b.entry_block_reason("s", date(2026, 9, 30)) is None
        tripped = b.observe_equity(usd("96000"), THU, T, LIMITS)  # week -4.0 %
        assert "weekly_loss" in tripped
        assert "weekly" in (b.entry_block_reason("s", FRI) or "")
        b.observe_equity(usd("96000"), date(2026, 10, 5), T, LIMITS)
        assert b.entry_block_reason("s", date(2026, 10, 5)) is None

    def test_drawdown_from_high_water_mark_needs_2fa(self) -> None:
        b = board()
        b.observe_equity(usd("100000"), MON, T, LIMITS)
        b.observe_equity(usd("110000"), date(2026, 9, 29), T, LIMITS)  # new HWM
        for i, eq in enumerate(["108000", "106000", "104000", "102000", "100000", "98000"]):
            b.observe_equity(usd(eq), date(2026, 10, 5) + timedelta(days=i * 7), T, LIMITS)
        assert not b.drawdown_halted
        assert b.observe_equity(usd("96800"), date(2026, 12, 1), T, LIMITS) == [
            "drawdown"
        ]  # 12 % of 110k
        later = date(2027, 1, 5)
        b.observe_equity(usd("96800"), later, T, LIMITS)
        assert "re-armed with 2FA" in (
            b.entry_block_reason("s", later) or ""
        )  # sticky across days/weeks
        key = StaticKeyProvider(b"2" * 32)
        verifier = TotpVerifier(key)
        assert not b.rearm_drawdown("ops", "000000", verifier, T, usd("96800"))
        assert b.drawdown_halted
        assert b.rearm_drawdown("ops", totp_at(b"2" * 32, T), verifier, T, usd("96800"))
        assert not b.drawdown_halted and b.state(later).high_water_mark == D("96800")
        assert b.rearm_drawdown("ops", "", verifier, T, usd("1"))  # nothing to re-arm

    def test_unrealized_pnl_counts(self, h: Harness) -> None:
        """The engine feeds broker equity (which includes open P&L) into the breakers."""
        assert h.evaluate().approved
        losing = h.account(equity="98000", cash="100000")  # cash untouched, open positions down 2 %
        d = h.evaluate(h.signal(strategy_id="b"), h.ctx(accounts=(losing,)))
        assert not d.approved and "daily-loss" in d.reason

    def test_consecutive_losses_pause_only_that_strategy_for_the_day(self) -> None:
        b = board()
        for pnl in ("-1", "-1", "5", "-1", "-1", "-1"):
            paused = b.on_trade_closed("orb", usd(pnl), THU, T, LIMITS)
            assert not paused
        assert b.on_trade_closed("orb", usd("-2"), THU, T, LIMITS)  # 4th in a row
        assert "orb paused" in (b.entry_block_reason("orb", THU) or "")
        assert b.entry_block_reason("trend", THU) is None
        assert b.entry_block_reason("orb", FRI) is None
        assert b.state(THU).paused_strategies == ("orb",)

    def test_engine_record_trade_closed(self, h: Harness) -> None:
        for _ in range(4):
            h.engine.record_trade_closed("trend", usd("-10"), NOW, NOW.date())
        d = h.evaluate()
        assert not d.approved and "paused" in d.reason


class TestPersistence:
    def test_halts_survive_restart(self) -> None:
        store = MemoryStateStore()
        first = board(store)
        first.observe_equity(usd("100000"), THU, T, LIMITS)
        first.observe_equity(usd("87000"), THU, T, LIMITS)  # daily + weekly + drawdown(13 %)
        restarted = board(store)
        assert restarted.drawdown_halted
        assert restarted.entry_block_reason("s", THU) is not None
        assert restarted.state(THU).daily_halt and restarted.state(THU).weekly_halt

    def test_restart_through_the_journal(self, h: Harness) -> None:
        from bot.risk.state import JournalStateStore

        store = JournalStateStore(h.journal)
        b = BreakerBoard(store, MemoryAlertSink())
        b.observe_equity(usd("100000"), THU, T, LIMITS)
        b.observe_equity(usd("80000"), THU, T, LIMITS)
        again = BreakerBoard(JournalStateStore(h.journal), MemoryAlertSink())
        assert again.drawdown_halted
        assert h.journal.verify_chain().ok  # every change also went to the audit trail

    def test_persist_failure_keeps_the_halt_in_memory(self) -> None:
        store = MemoryStateStore()
        b = board(store)
        b.observe_equity(usd("100000"), THU, T, LIMITS)
        store.fail_writes = True
        with pytest.raises(StateError):
            b.observe_equity(usd("50000"), THU, T, LIMITS)
        assert b.drawdown_halted  # fail closed

    def test_currency_change_and_bad_equity(self) -> None:
        b = board()
        b.observe_equity(usd("100"), THU, T, LIMITS)
        with pytest.raises(StateError):
            b.observe_equity(Money.of("100", "EUR"), THU, T, LIMITS)
        with pytest.raises(StateError):
            b.observe_equity(usd("0"), THU, T, LIMITS)


class TestVolatilityBreaker:
    def test_halves_new_sizes_and_unknown_volatility_is_treated_as_high(self, h: Harness) -> None:
        calm = h.evaluate(h.signal(strategy_id="a"), h.ctx(volatility_percentile=D(50)))
        stressed = h.evaluate(h.signal(strategy_id="b"), h.ctx(volatility_percentile=D(96)))
        unknown = h.evaluate(h.signal(strategy_id="c"), h.ctx(volatility_percentile=None))
        q = [d.approved_order.request.quantity for d in (calm, stressed, unknown)]  # type: ignore[union-attr]
        assert q == [D(55), D(27), D(27)]
