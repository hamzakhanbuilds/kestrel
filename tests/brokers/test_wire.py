"""Numbers sent to brokers: exact or refused (BUG-018)."""

from __future__ import annotations

import ast
from decimal import Decimal as D
from pathlib import Path

import pytest

from bot.brokers.base import OrderRejectedError
from bot.brokers.wire import wire_number

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "text", ["189.35", "0.05", "1", "100000", "0.00012345", "12345.6789", "0.1", "99999999.99"]
)
def test_ordinary_prices_and_quantities_pass_unchanged(text: str) -> None:
    assert D(repr(wire_number(D(text)))) == D(text)


@pytest.mark.parametrize(
    "text",
    [
        "0.1000000000000000055511151231257827",
        "123456789012345678.123456789",
        "1.00000000000000000001",
    ],
)
def test_values_a_float_cannot_hold_are_refused_before_anything_is_sent(text: str) -> None:
    with pytest.raises(OrderRejectedError) as raised:
        wire_number(D(text))
    assert raised.value.code == "UNREPRESENTABLE" and "without changing it" in str(raised.value)


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_values_are_refused(bad: str) -> None:
    with pytest.raises(OrderRejectedError):
        wire_number(D(bad))


def test_non_decimal_inputs_are_converted_without_a_check() -> None:
    assert wire_number(0) == 0.0 and wire_number("1.5") == 1.5 and wire_number(2) == 2.0


def test_no_adapter_converts_an_order_field_with_a_bare_float() -> None:
    """Every conversion of a request or change field to a number goes through ``wire_number``."""
    offenders: list[str] = []
    for path in (ROOT / "bot" / "brokers").rglob("*.py"):
        if path.name == "wire.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "float"
            ):
                source = ast.unparse(node)
                if any(
                    token in source
                    for token in (
                        "req.",
                        "changes.",
                        "limit_price",
                        "stop_price",
                        "strike",
                        "quantity",
                    )
                ):
                    offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}: {source}")
    assert offenders == [], "\n".join(offenders)
