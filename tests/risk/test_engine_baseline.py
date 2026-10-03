"""The baseline entry is approved; the decision is complete, journalled and carries a valid token."""

from __future__ import annotations

from decimal import Decimal as D

from bot.core.enums import OrderType
from bot.core.journal import EventType
from bot.risk.decision import CheckOutcome
from bot.risk.tokens import ApprovalKind
from tests.risk.harness import NOW, Harness

ENTRY_CHECKS = [
    "inputs",
    "mode_and_state",
    "instrument",
    "market_rules",
    "stop",
    "sizing",
    "exposure",
    "margin",
    "cash_settlement",
    "fat_finger",
    "order_rate",
    "duplicate",
    "event_blackout",
    "correlation",
    "options",
]


def test_baseline_entry_is_approved_with_expected_size(h: Harness) -> None:
    decision = h.evaluate()
    assert decision.approved, decision.reason
    assert [c.name for c in decision.checks] == ENTRY_CHECKS
    outcomes = {c.name: c.outcome for c in decision.checks}
    assert (
        outcomes["margin"] is CheckOutcome.SKIPPED and outcomes["options"] is CheckOutcome.SKIPPED
    )
    assert all(c.outcome in (CheckOutcome.PASS, CheckOutcome.SKIPPED) for c in decision.checks)
    approved = decision.approved_order
    assert approved is not None and approved.kind is ApprovalKind.ENTRY
    req = approved.request
    # 0.5 % of 100,000 = 500 USD risk; stop distance 9 -> 55.5 -> rounded DOWN to 55 shares
    assert req.quantity == D(55) and req.limit_price == D("189.35") and not req.reduce_only
    assert approved.stop_price == D("180.35") and approved.target_price == D(210)
    assert approved.risk_amount is not None and approved.risk_amount.amount == D(495)
    assert decision.sizing is not None and decision.sizing.risk_at_stop.amount <= D(500)
    assert req.client_order_id.startswith("P-")


def test_token_verifies_once(h: Harness) -> None:
    approved = h.evaluate().approved_order
    assert h.system.verify_approval(approved, NOW).ok
    assert not h.system.verify_approval(approved, NOW).ok  # single use


def test_every_decision_is_journalled_with_inputs_checks_and_sizing(h: Harness) -> None:
    decision = h.evaluate()
    events = h.journal.events(event_type=EventType.RISK_DECISION)
    assert len(events) == 1 and events[0].entity_id == decision.decision_id
    payload = events[0].payload
    assert payload["decision"]["approved"] is True
    assert [c["name"] for c in payload["checks"]] == ENTRY_CHECKS
    assert (
        payload["sizing"]["quantity"] == "55" and payload["sizing"]["limited_by"] == "risk_budget"
    )
    assert payload["inputs"]["signal"]["stop_price"] == "180.35"
    assert payload["inputs"]["context"]["equity_base"] == "100000"
    assert (
        payload["limits_sha256"] == decision.limits_sha256
        and payload["limits_profile"] == "balanced"
    )
    rejected = h.evaluate(
        h.signal(entry_type=OrderType.MARKET, entry_price=None, stop_price=D("190"))
    )
    assert not rejected.approved
    last = h.journal.events(event_type=EventType.RISK_DECISION)[-1].payload
    assert last["decision"]["rejected_by"] == "stop" and last["decision"]["approved"] is False


def test_recent_decisions_and_read_only_view(h: Harness) -> None:
    h.evaluate()
    view = h.system.read_only_view()
    recent = view.recent_decisions(5)
    assert recent[-1]["approved"] is True and recent[-1]["quantity"] == "55"
    assert view.limits().risk_per_trade_pct == D("0.5")
