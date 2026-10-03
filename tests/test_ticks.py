"""Tick and lot rounding properties (TASK 1 'Tests required')."""

from __future__ import annotations

from decimal import Decimal as D

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from bot.core.decimals import RoundDirection, floor_to_multiple
from bot.core.enums import Side
from bot.core.ticks import TickBand, TickTable

HKEX = TickTable.from_pairs([
    ("0", "0.001"), ("0.25", "0.005"), ("0.50", "0.01"), ("10", "0.02"), ("20", "0.05"),
    ("100", "0.1"), ("200", "0.2"), ("500", "0.5"), ("1000", "1"), ("2000", "2"), ("5000", "5"),
])  # fmt: skip
US = TickTable.from_pairs([("0", "0.0001"), ("1", "0.01")])
TABLES = [TickTable.flat("0.05"), TickTable.flat("0.25"), HKEX, US]
prices = st.decimals(min_value=D("0.0001"), max_value=D("20000"), places=6, allow_nan=False)


class TestTickTable:
    @given(st.sampled_from(TABLES), prices, st.sampled_from(list(RoundDirection)))
    def test_rounding_always_yields_a_valid_tick(
        self, table: TickTable, price: D, direction: RoundDirection
    ) -> None:
        assert table.is_valid(table.round(price, direction))

    @given(st.sampled_from(TABLES), prices)
    def test_down_never_exceeds_and_up_never_undershoots(self, table: TickTable, price: D) -> None:
        assert table.round(price, RoundDirection.DOWN) <= price
        assert table.round(price, RoundDirection.UP) >= price

    @given(st.sampled_from(TABLES), prices)
    def test_valid_prices_are_unchanged(self, table: TickTable, price: D) -> None:
        valid = table.round(price, RoundDirection.NEAREST)
        for direction in RoundDirection:
            assert table.round(valid, direction) == valid

    @given(st.sampled_from(TABLES), prices)
    def test_safe_direction_never_worse_for_the_trader(self, table: TickTable, price: D) -> None:
        assert table.round_for_side(price, Side.BUY) <= price  # never pay more
        assert table.round_for_side(price, Side.SELL) >= price  # never receive less

    def test_band_boundaries(self) -> None:
        assert US.tick_for(D("0.9999")) == D("0.0001")
        assert US.tick_for(D("1")) == D("0.01")
        assert US.round(D("0.99995"), RoundDirection.UP) == D("1")
        assert HKEX.round(D("0.2501"), RoundDirection.DOWN) == D("0.25")
        assert HKEX.round(D("10.01"), RoundDirection.UP) == D("10.02")

    def test_invalid_tables_rejected(self) -> None:
        with pytest.raises(ValidationError):
            TickTable(bands=())
        with pytest.raises(ValidationError):  # lower bound not on its own tick
            TickTable.from_pairs([("0", "0.01"), ("1.005", "0.01")])
        with pytest.raises(ValidationError):
            TickTable.from_pairs([("5", "0.01"), ("1", "0.01")])
        with pytest.raises(ValidationError):
            TickBand(lower=D(0), tick=D(0))

    def test_negative_price_uses_first_band(self) -> None:
        table = TickTable.flat("0.01")
        assert table.round(D("-37.634"), RoundDirection.DOWN) == D("-37.64")


class TestLotRounding:
    @given(
        st.decimals(min_value=D("0"), max_value=D("1000000"), places=4, allow_nan=False),
        st.sampled_from([D(1), D(25), D(75), D(100), D("0.001")]),
    )
    def test_quantity_never_rounds_up(self, qty: D, lot: D) -> None:
        rounded = floor_to_multiple(qty, lot)
        assert rounded <= qty
        assert qty - rounded < lot
