"""Bug class #1 (float rounding) and #19 (currency mix-ups)."""

from __future__ import annotations

from decimal import Decimal as D

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from bot.core.decimals import (
    DecimalInputError,
    RoundDirection,
    ceil_to_multiple,
    floor_to_multiple,
    is_multiple_of,
    round_to_multiple,
    to_decimal,
)
from bot.core.money import CurrencyMismatchError, Money

decimals = st.decimals(min_value=D("-1e9"), max_value=D("1e9"), places=6, allow_nan=False)
steps = st.sampled_from([D("0.05"), D("0.01"), D("0.25"), D("1"), D("5"), D("0.0001"), D("75")])


class TestToDecimal:
    def test_accepts_int_str_decimal(self) -> None:
        assert to_decimal(5) == D(5)
        assert to_decimal("0.1") == D("0.1")
        assert to_decimal(D("2.50")) == D("2.5")

    @pytest.mark.parametrize("bad", [0.1, 1e-9, True, None, [], "abc", "NaN", "Infinity", D("NaN")])
    def test_rejects_unsafe_input(self, bad: object) -> None:
        with pytest.raises(DecimalInputError):
            to_decimal(bad)

    def test_float_rejected_at_model_boundary(self) -> None:
        with pytest.raises(ValidationError):
            Money(amount=0.1, currency="USD")  # type: ignore[arg-type]


class TestGridRounding:
    @given(decimals, steps)
    def test_floor_is_largest_multiple_not_above(self, value: D, step: D) -> None:
        result = floor_to_multiple(value, step)
        assert is_multiple_of(result, step)
        assert result <= value < result + step

    @given(decimals, steps)
    def test_ceil_is_smallest_multiple_not_below(self, value: D, step: D) -> None:
        result = ceil_to_multiple(value, step)
        assert is_multiple_of(result, step)
        assert result - step < value <= result

    @given(decimals, steps)
    def test_nearest_is_within_half_step(self, value: D, step: D) -> None:
        result = round_to_multiple(value, step, RoundDirection.NEAREST)
        assert abs(result - value) <= step / 2
        assert is_multiple_of(result, step)

    def test_negative_values_floor_toward_minus_infinity(self) -> None:
        assert floor_to_multiple(D("-7"), D("2")) == D("-8")
        assert ceil_to_multiple(D("-7"), D("2")) == D("-6")

    def test_decimal_exactness_where_float_fails(self) -> None:
        # 0.1 + 0.2 != 0.3 in binary floating point; must hold exactly here.
        assert D("0.1") + D("0.2") == D("0.3")
        assert floor_to_multiple(D("0.3"), D("0.1")) == D("0.3")

    def test_non_positive_step_rejected(self) -> None:
        with pytest.raises(ValueError):
            floor_to_multiple(D(1), D(0))


class TestMoney:
    def test_same_currency_arithmetic(self) -> None:
        a, b = Money.of("10.50", "USD"), Money.of(2, "USD")
        assert a + b == Money.of("12.50", "USD")
        assert a - b == Money.of("8.50", "USD")
        assert a * 3 == Money.of("31.50", "USD")
        assert a / 2 == Money.of("5.25", "USD")
        assert a / b == D("5.25")
        assert -a == Money.of("-10.50", "USD")

    @pytest.mark.parametrize("op", ["add", "sub", "lt", "le", "gt", "ge", "div"])
    def test_cross_currency_raises(self, op: str) -> None:
        usd, eur = Money.of(1, "USD"), Money.of(1, "EUR")
        operations = {
            "add": lambda: usd + eur,
            "sub": lambda: usd - eur,
            "lt": lambda: usd < eur,
            "le": lambda: usd <= eur,
            "gt": lambda: usd > eur,
            "ge": lambda: usd >= eur,
            "div": lambda: usd / eur,
        }
        with pytest.raises(CurrencyMismatchError):
            operations[op]()

    def test_different_currencies_are_simply_unequal(self) -> None:
        assert Money.of(1, "USD") != Money.of(1, "EUR")

    def test_money_times_money_is_meaningless(self) -> None:
        with pytest.raises(TypeError):
            Money.of(1, "USD") * Money.of(1, "USD")  # type: ignore[operator]

    def test_float_operands_rejected(self) -> None:
        with pytest.raises(TypeError):
            Money.of(1, "USD") * 0.5  # type: ignore[operator]

    def test_unknown_currency_rejected(self) -> None:
        with pytest.raises(ValidationError):
            Money(amount=D(1), currency="XXQ")

    def test_rounding_uses_currency_minor_unit(self) -> None:
        assert Money.of("1234.5678", "JPY").rounded().amount == D("1235")
        assert Money.of("1.005", "USD").rounded().amount == D("1.00")  # half-even
        assert Money.of("1.0005", "KWD").rounded().amount == D("1.000")

    def test_total_and_zero(self) -> None:
        assert Money.total([Money.of(1, "INR"), Money.of(2, "INR")], "INR") == Money.of(3, "INR")
        assert Money.total([], "INR").is_zero()
        with pytest.raises(CurrencyMismatchError):
            Money.total([Money.of(1, "USD")], "INR")

    def test_division_by_zero(self) -> None:
        with pytest.raises(ZeroDivisionError):
            Money.of(1, "USD") / 0

    @given(decimals, decimals)
    def test_addition_commutes_and_is_exact(self, x: D, y: D) -> None:
        a, b = Money.of(x, "USD"), Money.of(y, "USD")
        assert a + b == b + a
        assert (a + b).amount == x + y
