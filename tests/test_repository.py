"""Repository hygiene: nothing the product needs may be hidden from version control by an ignore rule (BUG-031).

A rule such as ``data/`` (meant for the runtime ``data`` folder) also matches ``bot/data/``, the data-layer *package*: it was never committed, and a
fresh clone could not even import the bot.  Runtime-state rules must be anchored to the repository root.
"""

from __future__ import annotations

import fnmatch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE_DIRS = ("bot", "tests", "tools", "docs", "deploy")
CACHE_NAMES = {
    ".venv",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    ".hypothesis",
    "htmlcov",
    "dist",
    "build",
}


def ignore_patterns() -> list[str]:
    lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    return [ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("#")]


def test_no_unanchored_ignore_rule_hides_a_source_folder_or_file() -> None:
    """An unanchored rule matches at any depth: it must not match anything inside the source folders."""
    unanchored = [p for p in ignore_patterns() if not p.startswith("/")]
    hidden: list[str] = []
    for top in SOURCE_DIRS:
        for path in (ROOT / top).rglob("*"):
            if any(
                part in CACHE_NAMES or part.endswith(".egg-info")
                for part in path.relative_to(ROOT).parts
            ):
                continue
            for pattern in unanchored:
                name = pattern.rstrip("/")
                if pattern.endswith("/"):
                    if path.is_dir() and fnmatch.fnmatch(path.name, name):
                        hidden.append(f"{path.relative_to(ROOT)} (rule {pattern})")
                elif (
                    path.is_file() and fnmatch.fnmatch(path.name, name) and path.name != ".DS_Store"
                ):
                    hidden.append(f"{path.relative_to(ROOT)} (rule {pattern})")
    assert hidden == [], "ignored by an unanchored rule: anchor it with a leading /\n" + "\n".join(
        hidden
    )


def test_the_runtime_state_rules_are_anchored_to_the_repository_root() -> None:
    patterns = ignore_patterns()
    for needed in ("/data/", "/logs/", "/config.yaml", "/.env"):
        assert needed in patterns, f"{needed} must be anchored"
    assert "data/" not in patterns and "logs/" not in patterns


def test_every_package_the_code_imports_exists_as_a_folder_with_an_init() -> None:
    """The data layer went missing from the repository once: every ``bot.<package>`` that is imported must be a real package."""
    import ast  # noqa: PLC0415

    imported: set[str] = set()
    for path in (ROOT / "bot").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = [node.module] if isinstance(node, ast.ImportFrom) and node.module else []
            names += [a.name for a in node.names] if isinstance(node, ast.Import) else []
            imported.update(
                n.split(".")[1] for n in names if n.startswith("bot.") and len(n.split(".")) > 1
            )
    missing = sorted(
        p
        for p in imported
        if not ((ROOT / "bot" / p / "__init__.py").exists() or (ROOT / "bot" / f"{p}.py").exists())
    )
    assert missing == []
