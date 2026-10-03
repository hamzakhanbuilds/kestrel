"""Property-based tests (Phase 2, hunt 9): the order state machine, position arithmetic and the fee models."""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from bot.core.enums import OrderStatus, ProductType, Side
from bot.markets import RulePackRegistry
from bot.oms.errors import IllegalTransitionError
from bot.oms.states import LEGAL, check_transition, is_legal
from bot.oms.store import apply_fill_to_position
from tests import samples

S = OrderStatus
TERMINAL = {S.FILLED, S.CANCELLED, S.REJECTED, S.EXPIRED}


# ------------------------------------------------------------------------------ the order state machine
class OrderLife(RuleBasedStateMachine):
    """Random walks through the order lifecycle: legal moves are accepted, illegal ones refused, terminal states absorb."""

    def __init__(self) -> None:
        super().__init__()
        self.state = S.APPROVED
        self.history = [S.APPROVED]

    @rule(new=st.sampled_from(list(OrderStatus)))
    def move(self, new: OrderStatus) -> None:
        if new is self.state:
            return  # a repeat is not a transition (``check_transition`` ignores it)
        if is_legal(self.state, new):
            check_transition("cid", self.state, new)  # must not raise
            self.state = new
            self.history.append(new)
        else:
            with pytest.raises(IllegalTransitionError):
                check_transition("cid", self.state, new)

    @invariant()
    def terminal_states_are_absorbing(self) -> None:
        if self.state in TERMINAL:
            assert all(not is_legal(self.state, other) for other in OrderStatus)

    @invariant()
    def nothing_goes_back_to_an_earlier_stage(self) -> None:
        assert S.PENDING_RISK not in self.history[1:] and self.history.count(S.APPROVED) == 1


TestOrderLife = OrderLife.TestCase
TestOrderLife.settings = settings(max_examples=200, stateful_step_count=40, deadline=None)


def test_every_state_can_reach_a_final_outcome_and_no_state_is_a_dead_end() -> None:
    for start in OrderStatus:
        seen, frontier = {start}, [start]
        while frontier:
            nxt = [t for s in frontier for t in LEGAL[s] if t not in seen]
            seen.update(nxt)
            frontier = nxt
        assert seen & TERMINAL, f"{start} cannot reach a final state"
    assert all(LEGAL[t] == frozenset() for t in TERMINAL)


# ------------------------------------------------------------------------------ position arithmetic
PRICE = st.decimals(min_value=D("0.01"), max_value=D("100000"), places=2)
QTY = st.decimals(min_value=D(1), max_value=D(10000), places=0)
FILL = st.tuples(st.sampled_from([Side.BUY, Side.SELL]), QTY, PRICE)


@given(st.lists(FILL, min_size=1, max_size=30))
@settings(max_examples=400, deadline=None)
def test_position_arithmetic_conserves_quantity_and_money(fills: list[tuple[Side, D, D]]) -> None:
    """After any sequence: quantity is the signed sum, and cash + mark-to-market equals realized + unrealized (to rounding of the average)."""
    qty, avg, realized, cash = D(0), D(0), D(0), D(0)
    for side, q, price in fills:
        signed = q if side is Side.BUY else -q
        new_qty, new_avg, pnl, closed = apply_fill_to_position(qty, avg, side, q, price)
        assert new_qty == qty + signed
        assert 0 <= closed <= min(abs(qty), q)
        if new_qty == 0:
            assert new_avg == 0  # flat means no average
        realized += pnl
        cash -= signed * price
        qty, avg = new_qty, new_avg
    mark = fills[-1][2]
    unrealized = qty * (mark - avg)
    # the average price is a quotient (28 significant digits), so the books balance to well below a hundredth of a cent
    gap = abs((cash + qty * mark) - (realized + unrealized))
    assert gap <= D("1e-18") * (1 + sum(q * p for _, q, p in fills)), gap


@given(st.lists(FILL, min_size=2, max_size=20))
@settings(max_examples=300, deadline=None)
def test_a_position_that_closes_fully_forgets_its_old_price(fills: list[tuple[Side, D, D]]) -> None:
    qty, avg = D(0), D(0)
    for side, q, price in fills:
        qty_after, avg_after, _, _ = apply_fill_to_position(qty, avg, side, q, price)
        if qty != 0 and qty_after == 0:
            assert avg_after == 0
        if qty == 0:
            assert avg_after == price  # a fresh position opens at the fill price
        qty, avg = qty_after, avg_after


# ------------------------------------------------------------------------------ fee models
@pytest.fixture(scope="module")
def nse(registry_module: RulePackRegistry):  # type: ignore[no-untyped-def]
    return registry_module.pack_for_exchange("XNSE"), samples.nse_equity()


@pytest.fixture(scope="module")
def registry_module() -> RulePackRegistry:
    from bot.markets import build_registry  # noqa: PLC0415

    return build_registry(date(2026, 10, 1))


@given(
    qty=st.integers(min_value=1, max_value=5000),
    price=PRICE,
    side=st.sampled_from([Side.BUY, Side.SELL]),
)
@settings(max_examples=250, deadline=None)
def test_fees_are_never_negative_and_never_shrink_when_the_order_grows(
    nse, qty: int, price: D, side: Side
) -> None:  # type: ignore[no-untyped-def]
    pack, spec = nse
    small = pack.estimate_fees(
        spec, side, D(qty), price, date(2026, 10, 1), product=ProductType.CNC
    )
    bigger = pack.estimate_fees(
        spec, side, D(qty * 2), price, date(2026, 10, 1), product=ProductType.CNC
    )
    assert small.total.amount >= 0 and all(line.amount.amount >= 0 for line in small.lines)
    assert bigger.total.amount >= small.total.amount
    assert small.total.currency == spec.instrument.currency
    assert (
        sum((line.amount.amount for line in small.lines), D(0)) == small.total.amount
    )  # the lines add up to the total
