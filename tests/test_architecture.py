"""Layering rules from docs/architecture.md, enforced by scanning imports."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# package -> bot packages it may import from (besides itself)
ALLOWED: dict[str, set[str]] = {
    "core": set(),
    "markets": {"core"},
    "data": {"core", "markets"},
    "risk": {"core", "markets", "data"},
    "brokers": {"core", "markets", "data"},
    "strategies": {"core"},
    "webhooks": {"core"},
    "backtest": {"core", "markets", "data", "risk", "strategies"},
    "oms": {"core", "markets", "data", "risk", "brokers"},
    "licensing": {"core", "risk"},
    "accounts": {"core", "risk"},  # the model and registry; the licence check is passed in
    "learning": {
        "core",
        "markets",
        "data",
        "backtest",
        "strategies",
        "ai",
        "risk",
    },  # risk: reporting only (test_isolation)
    "compliance": {"core", "markets", "data", "risk", "brokers", "strategies"},  # strategy docs
    "runtime": {
        "core",
        "markets",
        "data",
        "risk",
        "brokers",
        "oms",
        "strategies",
        "backtest",
        "ai",
        "licensing",
        "accounts",
        "learning",
        "interfaces",
        "compliance",
        "telemetry",  # opt-in reporter (bot/telemetry.py)
        "updates",  # signed releases (bot/updates.py)
        "sharing",  # a beta tester's opt-in (bot/sharing)
    },
    "sharing": {"core", "interfaces"},  # interfaces: the atomic file writer
    "monitor": {"sharing"},  # stands alone: never the trading bot's runtime
    "interfaces": {
        "core",
        "markets",
        "data",
        "risk",
        "brokers",
        "oms",
        "strategies",
        "backtest",
        "ai",
        "licensing",
        "accounts",
        "webhooks",
        "learning",
        "compliance",
    },
}


def imported_bot_packages(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        names: list[str] = []
        if isinstance(node, ast.ImportFrom) and node.module:
            names = [node.module]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        for name in names:
            parts = name.split(".")
            if parts[0] == "bot" and len(parts) > 1:
                found.add(parts[1])
    return found


def test_layering() -> None:
    violations: list[str] = []
    for package, allowed in ALLOWED.items():
        for path in (ROOT / "bot" / package).rglob("*.py"):
            for used in imported_bot_packages(path) - allowed - {package}:
                violations.append(f"{path.relative_to(ROOT)} imports bot.{used}")
    assert violations == [], "\n".join(violations)


def test_markets_is_the_only_place_that_converts_to_local_time() -> None:
    """Bug #5: zoneinfo/astimezone to an exchange zone may only appear in bot/markets."""
    offenders: list[str] = []
    for path in (ROOT / "bot").rglob("*.py"):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith("bot/markets/"):
            continue
        source = path.read_text(encoding="utf-8")
        if "zoneinfo" in source or "pytz" in source:
            offenders.append(rel)
    assert offenders == []
