"""The transparency pack: out-of-sample periods are labelled and the numbers reproduce, or the pack is rejected."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path

import pytest

from bot.backtest.synthetic import SyntheticConfig, generate_series
from bot.backtest.walkforward import WalkForwardConfig
from bot.data.calendars import exchange_calendars_factory
from bot.markets import build_registry
from tools import copy_check
from tools import strategy_reports as sr
from tools import transparency_pack as tp


def small_job() -> sr.Job:
    registry = build_registry(date(2026, 10, 1), baseline_factory=exchange_calendars_factory)
    spec = sr.spec("SYN1")
    bars = generate_series(spec.key, sr.starts(registry, 520), config=SyntheticConfig(seed=11)).bars
    wf = WalkForwardConfig(
        in_sample_bars=200, out_of_sample_bars=60, warmup_bars=60, max_combinations=2
    )
    return sr.Job("trend_following", [spec], {spec.key: bars}, wf)


@pytest.fixture(scope="module")
def pack(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("pack")
    tp.build(out, jobs=[small_job()])
    return out


def fresh_copy(pack: Path, tmp_path: Path) -> Path:
    import shutil  # noqa: PLC0415

    target = tmp_path / "pack"
    shutil.copytree(pack, target)
    return target


def test_the_pack_has_the_promised_files_and_labels_out_of_sample(pack: Path) -> None:
    for name in (
        "MANIFEST.json",
        "numbers.json",
        "PACK.md",
        "reports/trend_following.html",
        "reports/trend_following.pdf",
    ):
        assert (pack / name).is_file(), name
    text = (pack / "PACK.md").read_text()
    assert "Out-of-sample** (labelled)" in text and "never used to choose them" in text
    assert (
        "synthetic" in text.lower() and "Past performance does not predict future results" in text
    )
    numbers = json.loads((pack / "numbers.json").read_text())
    window = numbers[0]["windows"][0]
    assert (
        window["in_sample"][1] <= window["out_of_sample"][0]
    )  # the out-of-sample period follows the in-sample one
    assert set(window["chosen_in_sample"]) and numbers[0]["data"].startswith("synthetic")


def test_the_manifest_records_versions_and_a_hash_of_every_file(pack: Path) -> None:
    manifest = json.loads((pack / "MANIFEST.json").read_text())
    assert manifest["strategies"] == ["trend_following"] and manifest["versions"]["python"]
    for name, digest in manifest["files"].items():
        assert hashlib.sha256((pack / name).read_bytes()).hexdigest() == digest
    assert "MANIFEST.json" not in manifest["files"]


def test_an_untouched_pack_verifies_and_its_numbers_reproduce(pack: Path) -> None:
    assert tp.verify(pack, jobs=[small_job()]) == []


def test_an_edited_report_or_page_is_detected(pack: Path, tmp_path: Path) -> None:
    copy = fresh_copy(pack, tmp_path)
    (copy / "PACK.md").write_text("better numbers")
    assert any(
        "changed since the pack was built: PACK.md" in p
        for p in tp.verify(copy, jobs=[small_job()])
    )


def test_edited_numbers_are_detected_even_if_the_manifest_is_regenerated(
    pack: Path, tmp_path: Path
) -> None:
    copy = fresh_copy(pack, tmp_path)
    numbers = json.loads((copy / "numbers.json").read_text())
    numbers[0]["stitched_out_of_sample"]["total_return"] = "9.99"
    (copy / "numbers.json").write_text(json.dumps(numbers, indent=2, sort_keys=True))
    assert any("edited after" in p for p in tp.verify(copy, jobs=[small_job()]))
    manifest = json.loads((copy / "MANIFEST.json").read_text())
    manifest["files"]["numbers.json"] = hashlib.sha256(
        (copy / "numbers.json").read_bytes()
    ).hexdigest()
    (copy / "MANIFEST.json").write_text(json.dumps(manifest))
    assert tp.verify(copy, jobs=[small_job()]) == ["trend_following: the numbers do not reproduce"]


def test_a_missing_or_unreadable_pack_is_reported(tmp_path: Path) -> None:
    assert tp.verify(tmp_path)[0].startswith("cannot read the pack")


def test_the_pack_text_passes_the_copy_check(pack: Path) -> None:
    assert copy_check.scan_text((pack / "PACK.md").read_text(), "PACK.md") == []
