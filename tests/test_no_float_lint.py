"""Bug class #1: `float` is banned in bot/core, bot/risk, bot/oms and bot/markets."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.check_no_float import (
    PRAGMA_ALLOWED_FILES,
    PROTECTED_DIRS,
    check_paths,
    check_source,
    main,
)

ROOT = Path(__file__).resolve().parent.parent


def messages(source: str, path: str = "bot/core/x.py") -> list[str]:
    return [str(v) for v in check_source(source, path)]


class TestCheckerCatchesFloats:
    @pytest.mark.parametrize(
        "source",
        [
            "x: float = 1",
            "def f(a: float) -> None: ...",
            "def f() -> float: ...",
            "y = float('1.5')",
            "z = 0.5",
            "z = 1e-9",
            "price = Decimal(0.1)",
            "import numpy as np\nv = np.float64(1)",
            "x = 1 / 3",
            "x: 'float' = 1",
            "def f(a: 'dict[str, float]') -> None: ...",
            "def f() -> 'float': ...",
            "isinstance(v, float)",
            "xs: list[float] = []",
            "t = (1, 2.0)",
        ],
    )
    def test_flagged(self, source: str) -> None:
        assert messages(source), f"expected a violation for: {source!r}"

    @pytest.mark.parametrize(
        "source",
        [
            "from decimal import Decimal\nx = Decimal('0.5') / Decimal(3)",
            "x = 10 // 3",
            "s = 'a float is banned'  # float in a comment and string is fine",
            "def floating_point_name() -> None: ...",
            "x = a / b",
            "'''docstring mentioning float'''",
        ],
    )
    def test_not_flagged(self, source: str) -> None:
        assert messages(source) == []

    def test_reports_location(self) -> None:
        (msg,) = messages("a = 1\nb = 2.5\n")
        assert msg.startswith("bot/core/x.py:2:") and "float literal" in msg

    def test_pragma_only_honoured_in_allow_listed_files(self) -> None:
        line = "ok = isinstance(v, float)  # nofloat: allow (boundary guard)"
        assert messages(line, "bot/core/decimals.py") == []
        (msg,) = messages(line, "bot/core/other.py")
        assert "pragma is not permitted" in msg
        assert messages(
            "ok = isinstance(v, float)  # nofloat: allow ()", "bot/core/decimals.py"
        )  # empty reason


class TestProtectedPackagesAreClean:
    def test_no_floats_in_protected_packages(self) -> None:
        targets = [ROOT / d for d in PROTECTED_DIRS if (ROOT / d).exists()]
        assert [str(v) for v in check_paths(targets, ROOT)] == []

    def test_cli_exit_codes(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        assert main([]) == 0
        bad = tmp_path / "bad.py"
        bad.write_text("x = 0.1\n")
        assert main([str(bad)]) == 1
        assert "float literal" in capsys.readouterr().out

    def test_pragma_usage_is_confined_to_the_allow_list(self) -> None:
        offenders = []
        for directory in PROTECTED_DIRS:
            for path in (ROOT / directory).rglob("*.py"):
                rel = path.relative_to(ROOT).as_posix()
                if (
                    "nofloat: allow" in path.read_text(encoding="utf-8")
                    and rel not in PRAGMA_ALLOWED_FILES
                ):
                    offenders.append(rel)
        assert offenders == []
        assert PRAGMA_ALLOWED_FILES == {"bot/core/decimals.py"}

    def test_no_float_annotations_reach_runtime_models(self) -> None:
        """Belt and braces: no pydantic model field in the protected packages is typed float."""
        import importlib
        import inspect
        import pkgutil

        from pydantic import BaseModel

        import bot.core
        import bot.markets

        for package in (bot.core, bot.markets):
            for info in pkgutil.walk_packages(package.__path__, package.__name__ + "."):
                module = importlib.import_module(info.name)
                for _, cls in inspect.getmembers(module, inspect.isclass):
                    if issubclass(cls, BaseModel) and cls.__module__ == module.__name__:
                        for name, field in cls.model_fields.items():
                            assert "float" not in repr(field.annotation), f"{cls.__name__}.{name}"
