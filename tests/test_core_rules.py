"""Core-rules sweep (Phase 2, hunt 2): the rules that can be checked mechanically are checked on every run."""

from __future__ import annotations

import ast
from pathlib import Path

import yaml

from bot.core.config import AppConfig
from bot.core.enums import Mode

ROOT = Path(__file__).resolve().parents[1]
BOT = ROOT / "bot"


def modules() -> list[tuple[str, ast.AST]]:
    return [
        (p.relative_to(ROOT).as_posix(), ast.parse(p.read_text(encoding="utf-8")))
        for p in sorted(BOT.rglob("*.py"))
    ]


# ------------------------------------------------------------------------- rule 1: LIVE is the default
def test_live_is_the_default_everywhere_it_is_set() -> None:
    assert AppConfig().mode is Mode.LIVE
    for name in ("config.example.yaml", "deploy/config.docker.yaml"):
        assert yaml.safe_load((ROOT / name).read_text())["mode"] == "live", name


# ------------------------------------------------------------------------- rule 5: UTC internally
def test_no_naive_or_local_clock_reads_anywhere_in_the_product() -> None:
    """``datetime.now()`` without a zone, ``utcnow``, ``today`` and ``time.localtime`` are banned: use the injected clock."""
    offenders: list[str] = []
    for rel, tree in modules():
        if rel.startswith(
            "bot/markets/"
        ):  # exchange-local conversion lives only here (see test_architecture)
            continue
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            attr, base = node.func.attr, ast.unparse(node.func.value)
            if attr == "now" and base.endswith("datetime") and not node.args and not node.keywords:
                offenders.append(f"{rel}:{node.lineno}: datetime.now() without a zone")
            if attr in ("utcnow", "today") and base.endswith(("datetime", "date")):
                offenders.append(f"{rel}:{node.lineno}: {base}.{attr}()")
            if attr in ("localtime", "ctime") and base == "time":
                offenders.append(f"{rel}:{node.lineno}: time.{attr}()")
    assert offenders == [], "\n".join(offenders)


def test_every_wall_clock_read_in_the_trading_packages_goes_through_the_injected_clock() -> None:
    """risk, oms and learning never read the wall clock themselves (tests could not control it)."""
    allowed_timers = ("bot/oms/handle.py", "bot/risk/killswitch.py")
    offenders: list[str] = []
    for rel, tree in modules():
        if not rel.startswith(("bot/risk/", "bot/oms/", "bot/learning/", "bot/compliance/")):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            called = ast.unparse(node.func)
            timer = called in ("time.time", "time.monotonic") and not rel.endswith(allowed_timers)
            if called.endswith("datetime.now") or timer:
                offenders.append(f"{rel}:{node.lineno}: {ast.unparse(node)}")
    assert offenders == [], "\n".join(offenders)


# ------------------------------------------------------------------------- rule 10: no promised returns (the copy check runs in test_docs and test_copy_check)
def test_the_copy_check_covers_every_text_suffix_the_product_ships() -> None:
    from tools import copy_check  # noqa: PLC0415

    for suffix in (".py", ".md", ".html", ".yaml", ".toml"):
        assert suffix in copy_check.SCAN_SUFFIXES
