"""Versioned rule data (daily refresh via override directory) and assorted edge cases."""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

from bot.core.currency import is_known_currency, minor_unit_step, register_currency
from bot.core.dataio import dump_json
from bot.core.enums import OrderStatus, Side, Timeframe
from bot.core.money import Money
from bot.markets import build_registry
from bot.markets.loader import BUNDLED_RULES_DIR, RuleDataError, available_packs, load_pack_data

INDIA_OVERRIDE = """\
schema_version: 1
pack: india
name: India (seller update)
effective_from: 2026-09-01
source: seller daily refresh
exchanges:
  XNSE:
    name: NSE
    currency: INR
    timezone: Asia/Kolkata
    order_types: [LIMIT]
    schedules:
      - id: x
        kind: daily
        holiday_coverage_years: [2026]
        sessions:
          - {name: continuous, kind: continuous, start: "09:15", end: "15:30"}
"""


class TestRuleDataLoader:
    def test_bundled_packs_present(self) -> None:
        assert {"india", "us", "uk", "eu", "jp", "hk", "au", "ca", "sg", "crypto", "forex"} <= set(
            available_packs()
        )

    def test_override_directory_replaces_bundled_data_by_effective_date(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "india").mkdir()
        (tmp_path / "india" / "exchanges_update.yaml").write_text(INDIA_OVERRIDE)
        before = load_pack_data("india", date(2026, 8, 31), tmp_path)
        after = load_pack_data("india", date(2026, 9, 1), tmp_path)
        assert before.data.name == "India" and set(before.data.exchanges) == {
            "XNSE",
            "XBOM",
            "XMCX",
        }
        assert after.data.name == "India (seller update)" and set(after.data.exchanges) == {"XNSE"}
        assert before.content_hash != after.content_hash  # audit trail records which data was used
        registry = build_registry(date(2026, 9, 15), tmp_path, packs=["india"])
        pack = registry.pack_for_exchange("XNSE")
        assert (
            pack is not None and "seller update" not in pack.data_version
        )  # version is pack@date#hash
        assert pack.data_version.startswith("india@2026-09-01#")

    def test_same_filename_in_override_dir_wins(self, tmp_path: Path) -> None:
        (tmp_path / "india").mkdir()
        (tmp_path / "india" / "exchanges.yaml").write_text(INDIA_OVERRIDE)
        assert (
            load_pack_data("india", date(2026, 10, 1), tmp_path).data.source
            == "seller daily refresh"
        )

    def test_no_data_effective_yet(self) -> None:
        with pytest.raises(RuleDataError, match="no data effective"):
            load_pack_data("india", date(2020, 1, 1))

    def test_unknown_pack_and_malformed_file(self, tmp_path: Path) -> None:
        with pytest.raises(RuleDataError, match="no rule data found"):
            load_pack_data("atlantis", date(2026, 1, 1))
        (tmp_path / "india").mkdir()
        (tmp_path / "india" / "exchanges_bad.yaml").write_text("pack: india\nnonsense: true\n")
        with pytest.raises(RuleDataError, match="invalid rule data file"):
            load_pack_data("india", date(2026, 10, 1), tmp_path)
        (tmp_path / "india" / "exchanges_bad.yaml").write_text(
            INDIA_OVERRIDE.replace("pack: india", "pack: us")
        )
        with pytest.raises(RuleDataError, match="declares pack"):
            load_pack_data("india", date(2026, 10, 1), tmp_path)

    def test_malformed_fee_file(self, tmp_path: Path) -> None:
        (tmp_path / "us").mkdir()
        (tmp_path / "us" / "fees_bad.yaml").write_text(
            "pack: us\nversions: [{effective_from: 2026-01-01}]\n"
        )
        with pytest.raises(RuleDataError, match="fee data"):
            load_pack_data("us", date(2026, 10, 1), tmp_path)

    def test_no_rule_value_is_a_float_in_any_bundled_file(self) -> None:
        """Every number in every data file must load as Decimal/int, never float (bug #1)."""
        from bot.core.dataio import load_yaml

        def walk(node: object) -> None:
            if isinstance(node, dict):
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)
            else:
                assert not isinstance(node, float)

        for path in BUNDLED_RULES_DIR.rglob("*.yaml"):
            walk(load_yaml(path))

    def test_duplicate_exchange_definition_rejected(self, tmp_path: Path) -> None:
        from bot.markets.registry import RulePackRegistry

        registry = build_registry(date(2026, 10, 1), packs=["india"])
        with pytest.raises(ValueError, match="two rule packs"):
            RulePackRegistry([registry.packs["india"], registry.packs["india"]])


class TestMisc:
    def test_register_currency(self) -> None:
        assert not is_known_currency("ZZTEST")
        register_currency("ZZTEST", 4)
        assert is_known_currency("ZZTEST") and minor_unit_step("zztest") == D("0.0001")
        Money.of("1.23456", "ZZTEST")
        for bad in (("x", 2), ("ABCDE1234567", 2), ("OKAY", 40)):
            with pytest.raises(ValueError):
                register_currency(*bad)

    def test_dump_json_is_deterministic_and_decimal_safe(self) -> None:
        a = dump_json({"b": D("1.50"), "a": [Side.BUY, OrderStatus.FILLED], "t": Timeframe.M5})
        assert a == dump_json(
            {"t": Timeframe.M5, "a": [Side.BUY, OrderStatus.FILLED], "b": D("1.50")}
        )
        assert '"b":"1.50"' in a
        with pytest.raises(TypeError):
            dump_json({"x": object()})

    def test_timeframe_helpers(self) -> None:
        assert Timeframe.M15.duration.total_seconds() == 900 and Timeframe.M15.is_intraday
        assert not Timeframe.D1.is_intraday
