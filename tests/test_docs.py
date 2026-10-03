"""The documentation site: every page in the navigation exists, every local link resolves, and the per-broker quick-starts are
generated from (and consistent with) the adapters."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from bot.brokers.registry import default_registry
from bot.runtime.credentials import credential_specs
from tools import copy_check, gen_quickstarts

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
INDIAN = ("zerodha", "upstox", "angelone", "dhan", "fyers", "breeze", "kotakneo")


def nav_files(node: object) -> list[str]:
    if isinstance(node, str):
        return [node]
    if isinstance(node, list):
        return [f for item in node for f in nav_files(item)]
    if isinstance(node, dict):
        return [f for value in node.values() for f in nav_files(value)]
    return []


def test_every_page_in_the_navigation_exists() -> None:
    config = yaml.safe_load((ROOT / "mkdocs.yml").read_text())
    missing = [f for f in nav_files(config["nav"]) if not (DOCS / f).is_file()]
    assert missing == []


def test_every_new_page_is_reachable_from_the_navigation() -> None:
    config = yaml.safe_load((ROOT / "mkdocs.yml").read_text())
    listed = set(nav_files(config["nav"]))
    for folder in ("guides", "quickstart", "transparency"):
        for page in (DOCS / folder).glob("*.md"):
            assert page.relative_to(DOCS).as_posix() in listed, (
                f"{page.name} is not in the navigation"
            )


def local_links(page: Path) -> list[str]:
    out = []
    for target in LINK.findall(page.read_text(encoding="utf-8")):
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        out.append(target.split("#", 1)[0])
    return out


@pytest.mark.parametrize("folder", ["guides", "quickstart", "transparency"])
def test_local_links_in_the_customer_pages_resolve(folder: str) -> None:
    broken = []
    for page in sorted((DOCS / folder).glob("*.md")):
        for target in local_links(page):
            if target and not (page.parent / target).resolve().exists():
                broken.append(f"{page.relative_to(ROOT)} -> {target}")
    assert broken == []


def test_the_index_links_resolve() -> None:
    broken = [t for t in local_links(DOCS / "index.md") if t and not (DOCS / t).exists()]
    assert broken == []


def test_every_adapter_has_a_quick_start_that_matches_its_credentials() -> None:
    registry = default_registry()
    for name in registry.names:
        page = DOCS / "quickstart" / f"{name}.md"
        assert page.is_file(), f"no quick-start for {name}"
        cls = registry.adapter_class(name)
        if cls is None:
            continue
        text = page.read_text()
        for spec in credential_specs(cls):
            if spec.parameter not in ("paper", "name", "clock", "specs"):
                assert f"`{spec.parameter}`" in text, (
                    f"{name}: quick-start does not mention {spec.parameter}"
                )


def test_every_indian_broker_is_covered_and_mentions_the_static_ip() -> None:
    for name in INDIAN:
        text = (DOCS / "quickstart" / f"{name}.md").read_text()
        assert "static IP" in text and "Algo-ID" in text, name


def test_quick_starts_are_up_to_date_with_the_generator() -> None:
    assert gen_quickstarts.main(["--check"]) == 0


def test_every_quick_start_is_honest_about_verification() -> None:
    for name in gen_quickstarts.FACTS:
        text = (DOCS / "quickstart" / f"{name}.md").read_text()
        assert "Verification status:" in text
        assert (
            "PAPER" in text and "minimum size" in text.lower()
        ) or "smallest size" in text.lower()


def test_the_legal_pages_in_the_site_are_the_same_as_the_root_files() -> None:
    assert (DOCS / "disclaimer.md").read_text() == (ROOT / "DISCLAIMER.md").read_text()
    assert (DOCS / "privacy.md").read_text() == (ROOT / "PRIVACY.md").read_text()


def test_the_customer_documentation_passes_the_copy_check() -> None:
    findings = copy_check.scan_paths([DOCS, ROOT / "README.md", ROOT / "SELLING_CHECKLIST.md"])
    assert findings == [], "\n".join(str(f) for f in findings[:10])


@pytest.mark.skipif(sys.platform == "win32", reason="shell")
def test_the_quickstart_generator_runs_as_a_script() -> None:
    out = subprocess.run(
        [sys.executable, "tools/gen_quickstarts.py", "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert out.returncode == 0, out.stdout + out.stderr
