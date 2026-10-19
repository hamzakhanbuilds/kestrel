"""Several accounts (Task 9, Phase 2): an order is sized from its own account, checked against that account and against the whole
portfolio, and its approval is bound to the one account it was approved for."""

from __future__ import annotations

from decimal import Decimal as D

from bot.risk.tokens import ApprovalKind
from tests.risk.harness import ADAPTER, Harness, aapl

SPEC = aapl()
OTHER = "zerodha"


def two_accounts(h: Harness, mine: str = "100000", other: str = "100000"):  # type: ignore[no-untyped-def]
    return (h.account(mine), h.account(other, adapter=OTHER))


def test_an_order_is_sized_from_its_own_account_not_the_combined_equity(h: Harness) -> None:
    small = h.engine.evaluate(
        h.signal(), h.ctx(adapter=OTHER, accounts=two_accounts(h, "100000", "10000"))
    )
    big = h.engine.evaluate(
        h.signal(), h.ctx(adapter=ADAPTER, accounts=two_accounts(h, "100000", "10000"))
    )
    assert small.approved and big.approved
    q_small = small.approved_order.request.quantity  # type: ignore[union-attr]
    q_big = big.approved_order.request.quantity  # type: ignore[union-attr]
    assert q_big == D(
        55
    )  # 0.5% of its own 100,000 over the 9.00 stop distance: the 10,000 account does not shrink it
    assert q_small == D(
        5
    )  # the small account sizes from its own 10,000, not from the combined 110,000
    assert small.approved_order.request.account_id == OTHER  # type: ignore[union-attr]
    assert big.approved_order.request.account_id == ADAPTER  # type: ignore[union-attr]


def test_the_approval_is_bound_to_the_account_and_cannot_be_moved(h: Harness) -> None:
    d = h.engine.evaluate(h.signal(), h.ctx(accounts=two_accounts(h)))
    approved = d.approved_order
    assert approved is not None and approved.kind is ApprovalKind.ENTRY
    moved = approved.model_copy(
        update={"request": approved.request.model_copy(update={"account_id": OTHER})}
    )
    from bot.risk.tokens import verify_approval

    check = verify_approval(
        moved,
        key_provider=h.token_keys,
        now=h.clock.now(),
        nonce_store=h.nonces,
        consume=False,
    )
    assert not check.ok and "acct" in check.reason


def test_combined_exposure_stops_an_order_even_when_its_own_account_is_within_the_cap(
    h: Harness,
) -> None:
    held = h.position(
        SPEC, "140", "189.35", adapter=OTHER
    )  # 26.5k at the other account: over the 15% cap on its own
    alone = h.engine.evaluate(h.signal(), h.ctx(accounts=two_accounts(h)))
    assert alone.approved  # without that holding, the order is fine
    d = h.engine.evaluate(h.signal(), h.ctx(accounts=two_accounts(h), book=(held,)))
    assert not d.approved and "all accounts together" in d.reason


def test_an_unreconciled_or_stale_account_anywhere_refuses_new_entries(h: Harness) -> None:
    accounts = (h.account("100000"), h.account("100000", adapter=OTHER, reconciled=False))
    d = h.engine.evaluate(h.signal(), h.ctx(accounts=accounts))
    assert not d.approved and "not reconciled" in d.reason


def test_a_loss_at_one_account_halts_that_account_only(h: Harness) -> None:
    ok = h.engine.evaluate(h.signal(), h.ctx(accounts=two_accounts(h, "100000", "10000")))
    assert ok.approved
    # the small account loses 15% of its own equity in the day: 1,500 of 110,000 is only 1.4% of the portfolio
    hit = h.engine.evaluate(
        h.signal(strategy_id="other"),
        h.ctx(adapter=OTHER, accounts=two_accounts(h, "100000", "8500")),
    )
    assert not hit.approved and f"account {OTHER}" in hit.reason and "breaker" in hit.reason
    still = h.engine.evaluate(
        h.signal(strategy_id="third"), h.ctx(accounts=two_accounts(h, "100000", "94000"))
    )
    assert (
        still.approved
    )  # the healthy account keeps trading: 6,000 of 200,000 is only 3% of the total


def test_the_portfolio_breaker_halts_every_account(h: Harness) -> None:
    assert h.engine.evaluate(h.signal(), h.ctx(accounts=two_accounts(h))).approved
    low = two_accounts(h, "92000", "92000")  # both fall 8%: the whole portfolio is down 8%
    for adapter in (ADAPTER, OTHER):
        d = h.engine.evaluate(
            h.signal(strategy_id=f"s-{adapter}"), h.ctx(adapter=adapter, accounts=low)
        )
        assert not d.approved and "breaker" in d.reason


def test_a_preview_runs_the_real_checks_but_approves_and_records_nothing(h: Harness) -> None:
    ctx = h.ctx(accounts=two_accounts(h))
    first = h.engine.preview(h.signal(), ctx)
    again = h.engine.preview(h.signal(), ctx)  # a real approval would make this a duplicate
    assert first.shadow_would_approve and again.shadow_would_approve
    assert first.approved_order is None and not first.approved
    assert first.preview_request is not None and first.preview_request.account_id == ADAPTER
    assert first.preview_request.quantity == D(55) and first.sizing is not None
    assert h.engine.evaluate(h.signal(), ctx).approved  # still free to approve for real afterwards
    assert not h.engine.evaluate(h.signal(), ctx).approved  # ... and then it IS a duplicate
    rejected = h.engine.preview(
        h.signal(), h.ctx(accounts=(h.account("100000", reconciled=False),))
    )
    assert rejected.shadow_would_approve is False and "not reconciled" in rejected.reason


def test_a_newly_connected_account_starts_its_own_ramp_up_and_old_ones_do_not(h: Harness) -> None:
    from datetime import date

    from bot.core.enums import Mode

    ramp, limits = h.system.ramp, h.limits
    days = [date(2026, 9, d) for d in range(1, 16)]
    for d in days:  # the installation has traded for 15 live days
        ramp.record_approval(Mode.LIVE, "trend", "1.0", d, account=ADAPTER)
    today = date(2026, 9, 20)
    assert ramp.status(limits, Mode.LIVE, "trend", "1.0", today, account=ADAPTER).multiplier == D(1)
    ramp.register_account(OTHER)
    fresh = ramp.status(limits, Mode.LIVE, "trend", "1.0", today, account=OTHER)
    assert fresh.multiplier < D(1) and fresh.account_days == 1
    assert ramp.status(limits, Mode.LIVE, "trend", "1.0", today, account=ADAPTER).multiplier == D(1)
