"""Chaos tests: whatever breaks, the engine fails closed - it never approves."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D

import pytest

from bot.risk.engine import RiskEngine
from bot.risk.errors import KeyUnavailableError
from bot.risk.state import MemoryStateStore
from tests.risk.harness import NOW, Harness, replace

ENTRY_CHECK_METHODS = [
    "_c_inputs",
    "_c_mode_and_state",
    "_c_instrument",
    "_c_market_rules_provisional",
    "_c_stop",
    "_c_sizing",
    "_c_exposure",
    "_c_margin",
    "_c_cash",
    "_c_fat_finger",
    "_c_rate",
    "_c_duplicate",
    "_c_event_blackout",
    "_c_correlation",
    "_c_options",
]


class Unavailable:
    def get_key(self) -> bytes:
        raise KeyUnavailableError("keychain locked")


@pytest.mark.parametrize("method", ENTRY_CHECK_METHODS)
def test_exception_inside_any_check_rejects(
    h: Harness, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(self: RiskEngine, work: object, *args: object) -> None:
        raise RuntimeError("unexpected bug")

    monkeypatch.setattr(RiskEngine, method, boom)
    d = h.evaluate()
    assert not d.approved and d.fault and "internal error" in d.reason
    assert d.approved_orders == ()
    assert f"risk.reject.{d.rejected_by}" in h.system.alerts.codes()  # type: ignore[attr-defined]


def test_journal_write_failure_rejects_even_a_perfect_order(h: Harness) -> None:
    h.decision_journal.fail = True
    d = h.evaluate()
    assert not d.approved and d.rejected_by == "journal" and d.fault and d.approved_orders == ()
    h.decision_journal.fail = False
    assert h.evaluate(h.signal(strategy_id="after")).approved


def test_keychain_unavailable_for_limits_rejects(h: Harness) -> None:
    h.system.limits_source._keys = Unavailable()  # type: ignore[attr-defined]
    h.limits_path.touch()  # force re-verification
    h.limits_path.write_bytes(h.limits_path.read_bytes() + b"\n")
    d = h.evaluate()
    assert not d.approved and d.fault


def test_keychain_unavailable_for_tokens_rejects(h: Harness) -> None:
    h.engine._issuer._keys = Unavailable()
    d = h.evaluate()
    assert not d.approved and d.rejected_by == "approval" and d.fault


def test_limits_file_corrupted_mid_run(h: Harness) -> None:
    assert h.evaluate().approved
    h.limits_path.write_text("risk_per_trade_pct: [broken")
    d = h.evaluate(h.signal(strategy_id="b"))
    assert not d.approved and d.rejected_by == "mode_and_state"
    h.rewrite_limits(h.limits)
    assert h.evaluate(h.signal(strategy_id="c")).approved


def test_clock_jump_backwards_rejects(h: Harness) -> None:
    assert h.evaluate().approved
    h.at(NOW - timedelta(minutes=5))
    d = h.evaluate(h.signal(strategy_id="b"), h.ctx())
    assert not d.approved and "clock jumped backwards" in d.reason


def test_clock_check_failed_or_stale(h: Harness) -> None:
    from bot.core.clock import ClockCheck

    bad = ClockCheck(False, D(900), "ntp", D(500), "drift too large")
    assert "drift check failed" in h.evaluate(ctx=h.ctx(clock_check=bad)).reason
    old = h.evaluate(ctx=h.ctx(clock_checked_at=NOW - timedelta(hours=3)))
    assert not old.approved and "out of date" in old.reason


def test_heartbeat_loss_rejects(h: Harness) -> None:
    h.clock.set(NOW + timedelta(seconds=30))  # nobody beat for 30 s
    d = h.evaluate(h.signal(), h.ctx())
    assert not d.approved and "missing heartbeat" in d.reason


def test_heartbeat_of_another_adapter_does_not_block(h: Harness) -> None:
    h.clock.set(NOW + timedelta(seconds=30))
    h.system.heartbeats.beat("feed", h.clock.now())
    h.system.heartbeats.beat("broker:alpaca", h.clock.now())  # zerodha is silent
    h.fx.set_rate(
        __import__("bot.data.fx", fromlist=["FXRate"]).FXRate(
            "USD", "INR", D("83.25"), h.clock.now(), "t"
        )
    )
    assert h.evaluate(h.signal(), h.ctx()).approved


def test_reconciliation_mismatch_blocks_that_adapter(h: Harness) -> None:
    h.system.reconciliation.flag("alpaca", "positions differ")
    d = h.evaluate()
    assert not d.approved and "reconciliation" in d.reason
    h.system.reconciliation.clear("alpaca")
    assert h.evaluate(h.signal(strategy_id="b")).approved


def test_breaker_state_cannot_be_persisted(h: Harness) -> None:
    assert isinstance(h.store, MemoryStateStore)
    h.store.fail_writes = True
    d = h.evaluate()
    assert not d.approved and d.fault and "cannot persist" in d.reason


def test_account_snapshot_problems(h: Harness) -> None:
    unreconciled = h.account(reconciled=False)
    assert "not reconciled" in h.evaluate(ctx=h.ctx(accounts=(unreconciled,))).reason
    old = h.account(snapshot_at=NOW - timedelta(minutes=10))
    assert "old" in h.evaluate(ctx=h.ctx(accounts=(old,))).reason
    other = h.account(adapter="zerodha")
    assert "no account snapshot" in h.evaluate(ctx=h.ctx(accounts=(other,))).reason
    assert "no account snapshot" in h.evaluate(ctx=h.ctx(accounts=())).reason


def test_unknown_exchange_rejects(h: Harness) -> None:
    from tests.risk.harness import aapl

    spec = aapl().model_copy(
        update={"instrument": aapl().instrument.model_copy(update={"exchange": "XTAI"})}
    )
    d = h.evaluate(h.signal(spec), replace(h.ctx(), spec=spec))
    assert not d.approved and d.fault


def test_mismatched_spec_rejects(h: Harness) -> None:
    from tests.risk.harness import nse_equity

    d = h.evaluate(ctx=replace(h.ctx(), spec=nse_equity()))
    assert not d.approved and d.fault
