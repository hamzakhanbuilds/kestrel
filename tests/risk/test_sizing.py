"""Position sizing: worked examples and the release-blocking property test (>= 100,000 cases)."""

from __future__ import annotations

from decimal import Decimal as D
from decimal import localcontext

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from bot.core.money import Money
from bot.risk.sizing import KellyInputs, SizingError, SizingInputs, VolTargetInputs, size_position


def inputs(**kw: object) -> SizingInputs:
    base: dict[str, object] = dict(
        equity=Money.of(100_000, "USD"),
        risk_pct=D("0.5"),
        entry=D("189.35"),
        stop=D("180.35"),
        multiplier=D(1),
        price_divisor=D(1),
        fx_to_base=D(1),
        quantity_step=D(1),
    )
    base.update(kw)
    return SizingInputs(**base)  # type: ignore[arg-type]


class TestExamples:
    def test_fixed_fractional(self) -> None:
        r = size_position(inputs())
        assert (
            r.quantity == D(55)
            and r.risk_at_stop.amount == D(495)
            and r.risk_budget.amount == D(500)
        )
        assert r.limited_by == "risk_budget" and r.ok

    def test_futures_multiplier_fx_and_lots(self) -> None:
        # NIFTY-like: lot 75, multiplier 1, INR instrument, USD base at 1 INR = 0.012 USD
        r = size_position(
            inputs(
                entry=D(25000),
                stop=D(24900),
                quantity_step=D(75),
                fx_to_base=D("0.012"),
                equity=Money.of(1_000_000, "USD"),
            )
        )
        # budget 5000 USD / (100 * 0.012) = 4166.67 -> 4125 (55 lots of 75)
        assert r.quantity == D(4125) and r.risk_at_stop.amount <= D(5000)

    def test_pence_quoted_instrument(self) -> None:
        r = size_position(inputs(entry=D(250), stop=D(240), price_divisor=D(100)))  # 10p = 0.10 GBP
        assert r.quantity == D(5000)

    def test_too_small_for_risk_budget(self) -> None:
        r = size_position(inputs(equity=Money.of(1000, "USD"), quantity_step=D(75)))
        assert r.quantity == 0 and not r.ok

    def test_min_quantity(self) -> None:
        assert size_position(inputs(min_quantity=D(100))).quantity == 0

    def test_multipliers_only_reduce(self) -> None:
        assert size_position(inputs(ramp_multiplier=D("0.5"))).quantity == D(27)
        assert size_position(
            inputs(ramp_multiplier=D("0.5"), volatility_multiplier=D("0.5"))
        ).quantity == D(13)
        assert size_position(inputs(allocator_weight=D(0))).quantity == 0
        for name in ("ramp_multiplier", "volatility_multiplier", "allocator_weight"):
            with pytest.raises(SizingError):
                size_position(inputs(**{name: D("1.01")}))
            with pytest.raises(SizingError):
                size_position(inputs(**{name: D("-0.1")}))

    def test_kelly_caps_but_never_raises_size(self) -> None:
        # p=0.55, b=1 -> full Kelly 10 %, quarter Kelly 2.5 % > 0.5 % limit: limit binds
        assert size_position(inputs(kelly=KellyInputs(D("0.55"), D(1)))).limited_by == "risk_budget"
        # p=0.51, b=1 -> full 2 %, 0.25x -> 0.5 %... use smaller edge: p=0.505 -> 1 % -> 0.25 %
        r = size_position(inputs(kelly=KellyInputs(D("0.505"), D(1))))
        assert r.limited_by == "kelly" and r.effective_risk_pct == D("0.25") and r.quantity == D(27)
        # the fraction is capped at 0.25 even if a caller asks for full Kelly
        r_full = size_position(inputs(kelly=KellyInputs(D("0.505"), D(1), fraction=D(1))))
        assert r_full.effective_risk_pct == D("0.25")
        # negative expectancy -> zero size
        assert size_position(inputs(kelly=KellyInputs(D("0.4"), D(1)))).quantity == 0
        with pytest.raises(SizingError):
            size_position(inputs(kelly=KellyInputs(D("1.2"), D(1))))

    def test_volatility_target_caps(self) -> None:
        r = size_position(inputs(vol_target=VolTargetInputs(D(10), D(100))))  # max notional 10,000
        assert r.limited_by == "volatility_target" and r.quantity == D(52)  # 10000 / 189.35
        loose = size_position(inputs(vol_target=VolTargetInputs(D(100), D(10))))
        assert loose.quantity == D(55)
        with pytest.raises(SizingError):
            size_position(inputs(vol_target=VolTargetInputs(D(10), D(0))))

    @pytest.mark.parametrize(
        "bad",
        [
            {"entry": D("180.35")},  # zero distance
            {"equity": Money.of(0, "USD")},
            {"equity": Money.of(-5, "USD")},
            {"risk_pct": D(0)},
            {"multiplier": D(0)},
            {"fx_to_base": D(0)},
            {"quantity_step": D(0)},
            {"entry": D("NaN")},
            {"fx_to_base": D("Infinity")},
        ],
    )
    def test_invalid_inputs_raise(self, bad: dict[str, object]) -> None:
        with pytest.raises(SizingError):
            size_position(inputs(**bad))

    def test_rounding_edge_where_naive_division_would_round_up(self) -> None:
        # 1 / 0.33333333333333333333333333334 = 2.99999999999999999999999999994...: a 28-digit
        # division rounds that to 3, and 3 units would risk 1.00000000000000000000000000002 > 1.
        per_unit = D("0.33333333333333333333333333334")  # built from a string: exact, 29 digits
        r = size_position(
            inputs(equity=Money.of(100, "USD"), risk_pct=D(1), entry=per_unit, stop=D(0))
        )
        with localcontext() as ctx:
            ctx.prec = 80
            assert r.quantity * per_unit <= D(1)
        assert r.quantity == D(2)


prices = st.decimals(
    min_value=D("0.0001"), max_value=D("100000"), places=4, allow_nan=False, allow_infinity=False
)
multipliers = st.sampled_from([D(1), D(10), D(25), D(50), D(100), D(1000), D("0.1")])
steps = st.sampled_from(
    [D(1), D(10), D(25), D(50), D(75), D(100), D("0.001"), D("0.0001"), D("0.5")]
)
unit = st.decimals(min_value=D(0), max_value=D(1), places=4, allow_nan=False)


@pytest.mark.slow
@settings(
    max_examples=100_000, deadline=None, suppress_health_check=list(HealthCheck), derandomize=True
)
@given(
    equity=st.decimals(min_value=D(1), max_value=D("1e10"), places=2, allow_nan=False),
    risk=st.decimals(min_value=D("0.01"), max_value=D(3), places=2, allow_nan=False),
    entry=prices,
    stop=prices,
    multiplier=multipliers,
    divisor=st.sampled_from([D(1), D(100)]),
    fx=st.decimals(min_value=D("0.0001"), max_value=D(500), places=6, allow_nan=False),
    step=steps,
    ramp=unit,
    vol=unit,
    alloc=unit,
)
def test_property_risk_at_stop_never_exceeds_limit_and_qty_never_rounds_up(
    equity: D,
    risk: D,
    entry: D,
    stop: D,
    multiplier: D,
    divisor: D,
    fx: D,
    step: D,
    ramp: D,
    vol: D,
    alloc: D,
) -> None:
    if entry == stop:
        return
    result = size_position(
        SizingInputs(
            equity=Money(amount=equity, currency="USD"),
            risk_pct=risk,
            entry=entry,
            stop=stop,
            multiplier=multiplier,
            price_divisor=divisor,
            fx_to_base=fx,
            quantity_step=step,
            ramp_multiplier=ramp,
            volatility_multiplier=vol,
            allocator_weight=alloc,
        )
    )
    with localcontext() as ctx:
        ctx.prec = 120  # exact for these magnitudes
        limit = equity * risk / D(100)  # the profile limit: multipliers may only reduce it
        effective_limit = limit * ramp * vol * alloc
        realized = result.quantity * abs(entry - stop) * multiplier / divisor * fx
        assert realized <= effective_limit <= limit, (realized, effective_limit)
        ideal = effective_limit / (abs(entry - stop) * multiplier / divisor * fx)
        assert result.quantity <= ideal  # never rounded up
        assert (
            result.quantity >= 0
            and (result.quantity / step) == (result.quantity / step).to_integral_value()
        )


long_prices = st.decimals(
    min_value=D("0.000001"), max_value=D("100000"), places=30, allow_nan=False, allow_infinity=False
)


@settings(
    max_examples=20_000, deadline=None, suppress_health_check=list(HealthCheck), derandomize=True
)
@given(
    equity=st.decimals(min_value=D(1), max_value=D("1e10"), places=20, allow_nan=False),
    risk=st.decimals(min_value=D("0.01"), max_value=D(3), places=20, allow_nan=False),
    entry=long_prices,
    stop=long_prices,
    multiplier=multipliers,
    fx=st.decimals(min_value=D("0.0001"), max_value=D(500), places=28, allow_nan=False),
    step=steps,
    ramp=st.decimals(min_value=D(0), max_value=D(1), places=25, allow_nan=False),
)
def test_property_high_precision_inputs_never_exceed_the_limit(
    equity: D, risk: D, entry: D, stop: D, multiplier: D, fx: D, step: D, ramp: D
) -> None:
    """Regression for a real bug: inputs with more digits than the default 28-digit context
    (inverse FX rates, 30-decimal prices) must still never be rounded into extra risk."""
    if entry == stop:
        return
    result = size_position(
        SizingInputs(
            equity=Money(amount=equity, currency="USD"),
            risk_pct=risk,
            entry=entry,
            stop=stop,
            multiplier=multiplier,
            price_divisor=D(1),
            fx_to_base=fx,
            quantity_step=step,
            ramp_multiplier=ramp,
        )
    )
    with localcontext() as ctx:
        ctx.prec = 200
        realized = result.quantity * abs(entry - stop) * multiplier * fx
        assert realized <= equity * risk / D(100) * ramp


account_equity = st.decimals(min_value=D(100), max_value=D("1e9"), places=2, allow_nan=False)


@pytest.mark.slow
@settings(
    max_examples=100_000, deadline=None, suppress_health_check=list(HealthCheck), derandomize=True
)
@given(
    equities=st.lists(account_equity, min_size=2, max_size=5),
    fxs=st.lists(
        st.decimals(min_value=D("0.001"), max_value=D(500), places=6, allow_nan=False),
        min_size=5,
        max_size=5,
    ),
    steps_=st.lists(steps, min_size=5, max_size=5),
    risk=st.decimals(min_value=D("0.01"), max_value=D(3), places=2, allow_nan=False),
    entry=prices,
    stop=prices,
)
def test_property_a_basket_never_risks_more_than_any_account_or_the_total_allows(
    equities: list[D], fxs: list[D], steps_: list[D], risk: D, entry: D, stop: D
) -> None:
    """Task 9: each account sizes from its own equity, so no account and no total can exceed the effective limit."""
    if entry == stop:
        return
    total_risk = D(0)
    for i, equity in enumerate(equities):
        result = size_position(
            SizingInputs(
                equity=Money(amount=equity, currency="USD"), risk_pct=risk, entry=entry, stop=stop,
                multiplier=D(1), price_divisor=D(1), fx_to_base=fxs[i], quantity_step=steps_[i],
            )
        )  # fmt: skip
        with localcontext() as ctx:
            ctx.prec = 80
            limit = equity * risk / 100
            assert result.risk_at_stop.amount <= limit  # this account never borrows from another
            total_risk += result.risk_at_stop.amount
    with localcontext() as ctx:
        ctx.prec = 80
        assert total_risk <= sum(equities) * risk / 100
