"""``assert`` is stripped under ``python -O``, so in the safety-critical packages it may only narrow a type, never enforce a rule.

A rule that matters is an ``if ...: raise`` or a rejection.  This test keeps every ``assert`` in risk, oms, core and markets to the forms that are
only type narrowing (``x is not None``, ``isinstance``, and ``and`` of those), plus one import-time table check that is checked again by a test.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGES = ("risk", "oms", "core", "markets")
ALLOWED_OTHER = {
    ("bot/oms/states.py", "set(LEGAL) == set(OrderStatus)")
}  # import-time table check, re-checked in tests/oms/test_properties.py


def narrowing(test: ast.expr) -> bool:
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        return all(narrowing(v) for v in test.values)
    if isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.IsNot):
        return isinstance(test.comparators[0], ast.Constant) and test.comparators[0].value is None
    return (
        isinstance(test, ast.Call)
        and isinstance(test.func, ast.Name)
        and test.func.id == "isinstance"
    )


def test_asserts_in_the_safety_critical_packages_only_narrow_types() -> None:
    offenders: list[str] = []
    for package in PACKAGES:
        for path in sorted((ROOT / "bot" / package).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if (
                    isinstance(node, ast.Assert)
                    and not narrowing(node.test)
                    and (rel, ast.unparse(node.test)) not in ALLOWED_OTHER
                ):
                    offenders.append(f"{rel}:{node.lineno}: assert {ast.unparse(node.test)}")
    assert offenders == [], (
        "an assert is doing a rule's job (it vanishes under python -O):\n" + "\n".join(offenders)
    )
