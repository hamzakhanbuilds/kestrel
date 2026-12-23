"""Copy check: fail the build if code, UI strings, docs or marketing text promise returns (SPEC section 16, TASK_5 Part C).

Banned: promised or guaranteed returns/profits, win-rate promises, "risk-free", "can't lose", get-rich and passive-income
language.  Negated statements ("not risk-free", "no guaranteed returns", "does not guarantee") are fine: the disclaimer
itself has to be able to say them.  Historical results with dates are fine; *forward-looking* percentage claims are not.

Usage:  python tools/copy_check.py [PATH ...]      (defaults to the repository)
Escape hatch (use sparingly, a reviewer must agree):  ``copy-check: allow (<reason>)`` on the line.
Exit status 1 if anything is found.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCAN_SUFFIXES = {
    ".py",
    ".md",
    ".txt",
    ".html",
    ".htm",
    ".yaml",
    ".yml",
    ".toml",
    ".j2",
    ".rst",
    ".json",
}
SKIP_DIRS = {
    ".git",
    ".venv",
    "node_modules",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    ".hypothesis",
    "htmlcov",
    "site",
    "data",
}
# Files that must be able to quote the banned phrases (this script, its tests, specs and task briefs).
SKIP_FILES = {
    "tools/copy_check.py",
    "tests/test_copy_check.py",
    "SPEC.md",
    "docs/bug-matrix.md",
    "DECISIONS.md",
    "archive/HANDOFF.md",
    "archive/RELEASE_REPORT.md",
}
PRAGMA = re.compile(r"copy-check:\s*allow\s*\(([^)]+)\)")
NEGATION = re.compile(
    r"\b(no|not|never|nor|neither|without|cannot|can't|cant|isn't|aren't|doesn't|don't|won't|"
    r"does\s+not|do\s+not|is\s+not|are\s+not|will\s+not|cannot|none|nothing|avoid|beware|"
    r"unrealistic|myth|false|misleading|promise\s+no|make\s+no|makes\s+no|offer\s+no|offers\s+no|"
    r"banned|forbidden|prohibited|must\s+not|should\s+not|never\s+claims?)\b",
    re.IGNORECASE,
)
MONEY = r"(returns?|profits?|gains?|income|wins?|winning|money|performance|results?|earnings?|safe|profitable)"
FORWARD = re.compile(
    r"\b(will|always|consistently|guarantee[ds]?|expect(?:ed)?|target|typically|deliver(?:s|ed)?|achieve[sd]?|earn(?:s|ed)?|"
    r"make[sd]?|generate[sd]?|promise[sd]?|every\s+(?:day|week|month))\b",
    re.IGNORECASE,
)

RULES: tuple[tuple[str, re.Pattern[str], bool], ...] = (
    # (name, pattern, allow_negation)
    (
        "guaranteed-returns",
        re.compile(
            rf"\bguarantee[ds]?\b.{{0,60}}\b{MONEY}\b|\b{MONEY}\b.{{0,60}}\bguarantee[ds]?\b", re.I
        ),
        True,
    ),
    (
        "risk-free",
        re.compile(
            r"\brisk[- ]?free\b(?!\s+(rate|return|asset|interest|yield|benchmark|proxy))|\brisk[- ]?less\b|\bzero[- ]risk\b|\bno\s+risk\s+(at\s+all|involved)\b",
            re.I,
        ),
        True,
    ),
    (
        "cant-lose",
        re.compile(
            r"\b(can'?t|cannot|never|won'?t)\s+lose\b|\bnever\s+loses?\b|\bloss[- ]?free\b|\bno\s+losing\b",
            re.I,
        ),
        True,
    ),
    (
        "sure-thing",
        re.compile(r"\bsure[- ]?fire\b|\bsure\s+(win|profit|thing|bet)s?\b|\bfoolproof\b", re.I),
        True,
    ),
    (
        "get-rich",
        re.compile(
            r"\bget\s+rich\b|\bpassive\s+income\b|\bfinancial\s+freedom\b|\bmake\s+money\s+(while|fast|easily)\b|\bdouble\s+your\s+(money|account|capital)\b",
            re.I,
        ),
        True,
    ),
    (
        "always-profitable",
        re.compile(
            r"\balways\s+(be\s+)?(profitable|makes?\s+money)\b|\balways\s+wins?\s+(trades?|money)\b|\b100\s*%\s*(accura|profit|win|safe|success)",
            re.I,
        ),
        True,
    ),
    (
        "win-rate-promise",
        re.compile(
            r"\bwin[- ]?rates?\b.{0,40}\d{2,3}\s*%|\b\d{2,3}\s*%\s*win[- ]?rate|\b\d{2,3}\s*%\s*(accuracy|success\s+rate)\b",
            re.I,
        ),
        False,
    ),
    (
        "return-promise",
        re.compile(
            r"\b\d{1,4}(\.\d+)?\s*%\s*(per|a|/|each)\s*(day|week|month|year|annum)\b|\b(monthly|weekly|daily|annual)\s+returns?\s+of\s+\d",
            re.I,
        ),
        False,
    ),
)


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str
    text: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: [{self.rule}] {self.text.strip()[:140]}"


def scan_text(text: str, path: str = "<text>") -> list[Finding]:
    out: list[Finding] = []
    for no, line in enumerate(text.splitlines(), 1):
        if PRAGMA.search(line):
            continue
        for name, pattern, allow_negation in RULES:
            for m in pattern.finditer(line):
                before = line[
                    max(0, m.start() - 60) : (
                        m.end() if name == "guaranteed-returns" else m.start()
                    )
                ]
                if allow_negation and NEGATION.search(before):
                    continue
                if not allow_negation and not FORWARD.search(line):
                    continue  # a dated historical figure, not a promise
                out.append(Finding(path, no, name, line))
                break
    return out


def _walk(base: Path) -> Iterable[Path]:
    if base.is_file():
        yield base
        return
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(
            d for d in dirnames if d not in SKIP_DIRS
        )  # prune: never enter .venv and friends
        for name in sorted(filenames):
            yield Path(dirpath) / name


def iter_files(paths: Iterable[Path]) -> Iterable[Path]:
    for base in paths:
        for f in _walk(base):
            if f.suffix.lower() not in SCAN_SUFFIXES:
                continue
            rel = f.relative_to(ROOT).as_posix() if f.is_relative_to(ROOT) else f.as_posix()
            if rel in SKIP_FILES or rel.startswith("tests/") or re.match(r"TASK_?\d", f.name):
                continue
            yield f


def scan_paths(paths: Iterable[Path]) -> list[Finding]:
    findings: list[Finding] = []
    for f in iter_files(paths):
        rel = f.relative_to(ROOT).as_posix() if f.is_relative_to(ROOT) else f.as_posix()
        try:
            findings.extend(scan_text(f.read_text(encoding="utf-8"), rel))
        except UnicodeDecodeError:
            continue
    return findings


def main(argv: list[str]) -> int:
    targets = [Path(a).resolve() for a in argv] or [ROOT]
    findings = scan_paths(targets)
    for f in findings:
        print(f)
    if findings:
        print(
            f"\ncopy check failed: {len(findings)} promise-like phrase(s). Describe features and risk controls, not outcomes."
        )
        return 1
    print("copy check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
