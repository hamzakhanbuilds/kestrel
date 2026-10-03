#!/usr/bin/env python3
"""Ban ``float`` in the safety-critical packages (bug class #1: float rounding in money).

Protected packages: bot/core, bot/risk, bot/oms, bot/markets.

What is flagged (by AST, so comments and docstrings are fine):
  * the name ``float`` anywhere in code or in string annotations (``x: "float"``)
  * float literals (``0.5``, ``1e-9``) - write ``Decimal("0.5")``
  * ``float32`` / ``float64`` attributes (numpy)
  * true division of two integer literals (``1 / 3`` is a float)

The single escape hatch is a line comment ``# nofloat: allow (<reason>)``, permitted only in the
files listed in ``PRAGMA_ALLOWED_FILES`` (the boundary guard that *rejects* floats).

Usage:  python tools/check_no_float.py [PATH ...]      (defaults to the protected packages)
Exit status 1 if any violation is found.
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

PROTECTED_DIRS = ("bot/core", "bot/risk", "bot/oms", "bot/markets")
PRAGMA_ALLOWED_FILES = frozenset({"bot/core/decimals.py"})
_PRAGMA = re.compile(r"#\s*nofloat:\s*allow\s*\((?P<reason>[^)]+)\)")
_NUMPY_FLOATS = {"float16", "float32", "float64", "float128", "float_", "floating"}


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    col: int
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}:{self.col}: NOFLOAT {self.message}"


class _Visitor(ast.NodeVisitor):
    def __init__(self, path: str, lines: list[str]) -> None:
        self.path = path
        self.lines = lines
        self.violations: list[Violation] = []
        self._pragma_allowed = path in PRAGMA_ALLOWED_FILES

    # -- helpers
    def _flag(self, node: ast.AST, message: str) -> None:
        line = getattr(node, "lineno", 0)
        col = getattr(node, "col_offset", 0)
        text = self.lines[line - 1] if 0 < line <= len(self.lines) else ""
        match = _PRAGMA.search(text)
        if match:
            if self._pragma_allowed:
                return
            self.violations.append(
                Violation(self.path, line, col, "nofloat pragma is not permitted in this file")
            )
            return
        self.violations.append(Violation(self.path, line, col, message))

    def _check_string_annotation(self, node: ast.expr | None) -> None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            try:
                tree = ast.parse(node.value, mode="eval")
            except SyntaxError:
                return
            for inner in ast.walk(tree):
                if isinstance(inner, ast.Name) and inner.id == "float":
                    self._flag(node, "float in a string annotation")

    # -- visitors
    def visit_Name(self, node: ast.Name) -> None:
        if node.id == "float":
            self._flag(node, "use of float; use Decimal")
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, float):
            self._flag(node, f"float literal {node.value!r}; use Decimal('...')")

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr in _NUMPY_FLOATS:
            self._flag(node, f"float type {node.attr}; use Decimal")
        self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp) -> None:
        if (
            isinstance(node.op, ast.Div)
            and isinstance(node.left, ast.Constant)
            and isinstance(node.right, ast.Constant)
            and isinstance(node.left.value, int)
            and isinstance(node.right.value, int)
        ):
            self._flag(node, "integer literal true-division yields float; use Decimal")
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._check_string_annotation(node.annotation)
        self.generic_visit(node)

    def visit_arg(self, node: ast.arg) -> None:
        self._check_string_annotation(node.annotation)
        self.generic_visit(node)

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._check_string_annotation(node.returns)
        self.generic_visit(node)

    visit_FunctionDef = _visit_function
    visit_AsyncFunctionDef = _visit_function


def check_source(source: str, path: str = "<string>") -> list[Violation]:
    """Return the violations found in ``source`` (``path`` is used for messages/allow-listing)."""
    tree = ast.parse(source, filename=path)
    visitor = _Visitor(path, source.splitlines())
    visitor.visit(tree)
    return visitor.violations


def check_paths(paths: list[Path], root: Path) -> list[Violation]:
    violations: list[Violation] = []
    for base in paths:
        files = [base] if base.is_file() else sorted(base.rglob("*.py"))
        for file in files:
            try:
                rel = file.resolve().relative_to(root.resolve()).as_posix()
            except ValueError:
                rel = file.as_posix()
            violations.extend(check_source(file.read_text(encoding="utf-8"), rel))
    return violations


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    root = Path(__file__).resolve().parent.parent
    targets = [Path(a) for a in args] if args else [root / d for d in PROTECTED_DIRS]
    violations = check_paths([t for t in targets if t.exists()], root)
    for violation in violations:
        print(violation)
    if violations:
        print(f"\n{len(violations)} float violation(s) in protected packages.", file=sys.stderr)
        return 1
    print("check_no_float: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
