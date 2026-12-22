"""The precaution taken for the multidict advisory (CVE-2026-104874), and the list of accepted advisories."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def run(code: str, env: dict[str, str] | None = None) -> str:
    import os  # noqa: PLC0415

    done = subprocess.run(  # noqa: S603 - fixed arguments
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={
            **{k: v for k, v in os.environ.items() if k != "MULTIDICT_NO_EXTENSIONS"},
            **(env or {}),
        },
        timeout=60,
        check=True,
    )
    return done.stdout.strip()


def test_importing_the_product_selects_the_pure_python_multidict() -> None:
    assert (
        run("import bot, multidict; print(multidict.CIMultiDict.__module__)")
        == "multidict._multidict_py"
    )


def test_the_pure_python_implementation_does_not_leak() -> None:
    probe = (
        "import sys, gc, bot\n"
        "from multidict import CIMultiDict\n"
        "d = CIMultiDict(); d['seed'] = 'x'; v = object()\n"
        "operand = [('k%d' % i, v) for i in range(20000)]\n"
        "gc.collect(); before = sys.getrefcount(v)\n"
        "_ = operand | d.items(); del _; gc.collect()\n"
        "print(sys.getrefcount(v) - before)\n"
    )
    assert run(probe) == "0"


def test_the_container_sets_it_too_and_every_accepted_advisory_is_explained() -> None:
    assert "MULTIDICT_NO_EXTENSIONS=1" in (ROOT / "deploy" / "Dockerfile").read_text()
    sys.path.insert(0, str(ROOT))
    from tools.security_check import ACCEPTED_ADVISORIES  # noqa: PLC0415

    assert ACCEPTED_ADVISORIES and all(len(why) > 40 for why in ACCEPTED_ADVISORIES.values())
