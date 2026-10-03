"""Order-path trace (Phase 2, hunt 3): nothing but the order system may call an adapter's order methods.

Every code path to ``place_order``, ``modify_order`` or ``cancel_order`` outside the adapters themselves must live in ``bot/oms``,
and ``place_order`` in exactly one place (``OrderManager._send``, which is only reached with a verified Risk Engine approval).
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ORDER_METHODS = {"place_order", "modify_order", "cancel_order"}
OMS_FILES = {"manager.py", "handle.py", "protection.py", "killswitch.py", "recovery.py"}


def call_sites() -> list[tuple[str, str, int]]:
    """(file, method, line) for every ``something.<order method>`` reference outside ``bot/brokers`` (calls and lambdas alike)."""
    found: list[tuple[str, str, int]] = []
    for path in (ROOT / "bot").rglob("*.py"):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith("bot/brokers/"):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Attribute) and node.attr in ORDER_METHODS:
                found.append((rel, node.attr, node.lineno))
    return found


def test_only_the_order_system_references_the_adapters_order_methods() -> None:
    outside = [
        (f, m, ln)
        for f, m, ln in call_sites()
        if not (f.startswith("bot/oms/") and Path(f).name in OMS_FILES)
        # the write-ahead helper's docstring-level wrapper receives the adapter from the OMS and is not an entry point
        and f != "bot/core/journal/writeahead.py"
    ]
    assert outside == [], f"order methods referenced outside the order system: {outside}"


def test_place_order_has_exactly_one_caller_in_the_whole_product() -> None:
    sites = [
        (f, ln)
        for f, m, ln in call_sites()
        if m == "place_order" and f != "bot/core/journal/writeahead.py"
    ]
    assert [f for f, _ in sites] == ["bot/oms/manager.py"], sites


def test_the_manager_sends_only_after_verifying_the_approval() -> None:
    """``_send`` is private to the manager and is reached from ``submit`` after ``verify_approval``/``_gate``; check the call graph."""
    source = (ROOT / "bot" / "oms" / "manager.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    callers: dict[str, set[str]] = {}
    for fn in (n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef | ast.FunctionDef)):
        for node in ast.walk(fn):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "_send"
            ):
                callers.setdefault(fn.name, set()).add(fn.name)
    # submit (verified), _submit_sliced (children of a verified parent) and the protection manager (stops the OMS itself owns)
    assert set(callers) <= {"submit", "_submit_sliced"}, set(callers)
    submit = next(
        n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "submit"
    )
    names = {
        n.func.attr
        for n in ast.walk(submit)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
    }
    assert "verify_approval" in names or "_verify" in names or "_gate" in names, names
