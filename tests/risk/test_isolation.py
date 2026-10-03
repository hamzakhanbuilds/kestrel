"""AI and learning packages cannot write limits or read the signing keys (TASK 2 rule 6)."""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

from bot.risk import reporting
from bot.risk.ceilings import SellerCeilings
from bot.risk.errors import ForbiddenCallerError
from bot.risk.keys import FORBIDDEN_PACKAGES, StaticKeyProvider, assert_trusted_caller
from bot.risk.limits import profile_limits
from bot.risk.reporting import RiskReadOnlyView

ROOT = Path(__file__).resolve().parents[2]
ALLOWED_RISK_IMPORTS = {"bot.risk.reporting"}
FORBIDDEN_MODULES = {"keyring", "bot.core.secrets"}


def imports_of(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names.update(f"{node.module}.{a.name}" for a in node.names)
        elif isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
    return names


@pytest.mark.parametrize("package", ["ai", "learning"])
def test_ai_and_learning_import_only_the_read_only_view(package: str) -> None:
    offenders: list[str] = []
    for path in (ROOT / "bot" / package).rglob("*.py"):
        for name in imports_of(path):
            if name.startswith("bot.risk") and not any(
                name == a or name.startswith(a + ".") for a in ALLOWED_RISK_IMPORTS
            ):
                offenders.append(f"{path.relative_to(ROOT)}: {name}")
            if any(name == f or name.startswith(f + ".") for f in FORBIDDEN_MODULES):
                offenders.append(f"{path.relative_to(ROOT)}: {name}")
    assert offenders == []


def _run_as(module_name: str, code: str, **env: object) -> None:
    exec(compile(code, f"<{module_name}>", "exec"), {"__name__": module_name, **env})  # noqa: S102


@pytest.mark.parametrize(
    "module", ["bot.ai.reviewer", "bot.learning.optimizer", "bot.ai", "bot.learning"]
)
def test_runtime_guard_blocks_key_access_and_limit_writes(module: str, tmp_path: Path) -> None:
    keys = StaticKeyProvider(b"k" * 32)
    from bot.risk.signing import write_signed_limits

    with pytest.raises(ForbiddenCallerError):
        _run_as(module, "keys.get_key()", keys=keys)
    with pytest.raises(ForbiddenCallerError):
        _run_as(
            module,
            "write(limits, path, keys, ceilings)",
            write=write_signed_limits,
            limits=profile_limits("aggressive"),
            path=tmp_path / "l.yaml",
            keys=keys,
            ceilings=SellerCeilings.product_maximums(),
        )
    assert not (tmp_path / "l.yaml").exists()


def test_guard_sees_indirect_calls_through_helpers() -> None:
    keys = StaticKeyProvider(b"k" * 32)

    def innocent_helper() -> bytes:  # lives in tests, but is *called from* bot.learning
        return keys.get_key()

    with pytest.raises(ForbiddenCallerError):
        _run_as("bot.learning.tuner", "helper()", helper=innocent_helper)


def test_trusted_callers_and_lookalike_names_are_allowed() -> None:
    assert_trusted_caller()
    _run_as("bot.aiden", "assert_trusted_caller()", assert_trusted_caller=assert_trusted_caller)
    _run_as(
        "bot.learningcurve", "assert_trusted_caller()", assert_trusted_caller=assert_trusted_caller
    )
    assert FORBIDDEN_PACKAGES == ("bot.ai", "bot.learning")


def test_read_only_view_has_no_mutators_and_hides_keys() -> None:
    public = {
        n
        for n, _ in inspect.getmembers(RiskReadOnlyView, inspect.isfunction)
        if not n.startswith("_")
    }
    assert public == {
        "limits",
        "breakers",
        "kill_switch",
        "ramp_up",
        "recent_decisions",
        "utilization",
        "strategy_risk",
    }
    risky = {
        "bot.risk.keys",
        "bot.risk.signing",
        "bot.risk.tokens",
        "bot.risk.state",
        "bot.risk.killswitch",
        "bot.risk.engine",
        "bot.risk.system",
        "keyring",
        "bot.core.secrets",
    }
    used = imports_of(Path(inspect.getfile(reporting)))
    assert not {m for m in used if any(m == r or m.startswith(r + ".") for r in risky)}
