"""The bug-class matrix is only worth having if every row is done and every test it names really exists."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MATRIX = ROOT / "docs" / "bug-matrix.md"
ROW = re.compile(r"^\|\s*(\d+)\s*\|(.*)\|\s*$")
TOKEN = re.compile(r"`([^`]+)`")


def split_row(text: str) -> list[str]:
    """Split a Markdown table row on ``|`` except inside backticks (parametrised test ids contain pipes)."""
    cells, current, in_code = [], [], False
    for ch in text:
        if ch == "`":
            in_code = not in_code
        if ch == "|" and not in_code:
            cells.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    cells.append("".join(current).strip())
    return cells


def rows() -> dict[int, list[str]]:
    out: dict[int, list[str]] = {}
    for line in MATRIX.read_text(encoding="utf-8").splitlines():
        match = ROW.match(line)
        if match:
            out[int(match.group(1))] = split_row(match.group(2))
    return out


def names_defined(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        n.name
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
    }


def references(covered_by: str) -> list[tuple[str, list[str]]]:
    """(test file, [names asked for]) for each backticked reference; ``::name`` alone continues the previous file."""
    refs: list[tuple[str, list[str]]] = []
    current: str | None = None
    for raw in TOKEN.findall(covered_by):
        token = re.sub(r"\[[^\]]*\]", "", raw)  # parametrisation
        if token.startswith("tests/"):
            current, *names = token.split("::")
            refs.append((current, [n for n in names if n]))
        elif token.startswith("::") and current is not None:
            refs.append((current, [n for n in token.split("::") if n]))
        elif "(" in token or " " in token:
            continue  # prose in code font
    return refs


def test_the_matrix_has_every_row_done() -> None:
    table = rows()
    assert sorted(table) == list(
        range(1, 35)
    )  # SPEC §15's thirty, plus four for several accounts (Task 9)
    not_done = {n: cells[2] for n, cells in table.items() if cells[2] != "done"}
    assert not_done == {}, f"rows that are not done: {not_done}"


@pytest.mark.parametrize("number", range(1, 35))
def test_every_row_names_tests_that_exist(number: int) -> None:
    cells = rows()[number]
    covered_by = cells[3]
    refs = references(covered_by)
    assert refs, f"row {number} names no test"
    missing: list[str] = []
    for file, names in refs:
        path = ROOT / file
        if not (path.is_file() or path.is_dir()):
            missing.append(file)
            continue
        if names:
            defined = names_defined(path)
            missing += [f"{file}::{n}" for n in names if n not in defined]
    assert missing == [], f"row {number}: {missing}"
