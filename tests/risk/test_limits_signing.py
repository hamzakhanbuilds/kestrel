"""Limits schema, SPEC §8.2 profiles, seller ceilings and signed limits files."""

from __future__ import annotations

import sys
from decimal import Decimal as D
from pathlib import Path

import pytest

from bot.risk.ceilings import SellerCeilings, ceiling_violations, effective_limits
from bot.risk.errors import (
    CeilingViolationError,
    KeyUnavailableError,
    LimitsError,
    LimitsIntegrityError,
)
from bot.risk.keys import KeyringKeyProvider, StaticKeyProvider, key_fingerprint
from bot.risk.limits import (
    OptionsPolicy,
    ProfileName,
    RiskLimits,
    limits_from_mapping,
    profile_limits,
)
from bot.risk.signing import (
    SignedLimitsSource,
    load_signed_ceilings,
    read_verified,
    sign_file,
    write_signed_ceilings,
    write_signed_limits,
)

KEY = StaticKeyProvider(b"k" * 32)
OTHER_KEY = StaticKeyProvider(b"x" * 32)
MAX = SellerCeilings.product_maximums()

SPEC_TABLE = {
    # setting: (conservative, balanced, aggressive)  - SPEC §8.2 verbatim
    "risk_per_trade_pct": ("0.25", "0.5", "1.0"),
    "max_daily_loss_pct": ("1", "2", "3"),
    "max_weekly_loss_pct": ("2.5", "4", "6"),
    "max_drawdown_pct": ("8", "12", "20"),
    "max_gross_exposure": ("1.0", "1.5", "2.5"),
    "max_leverage": ("2", "3", "5"),
    "max_open_positions": ("8", "12", "20"),
    "max_per_instrument_pct": ("10", "15", "25"),
    "max_per_cluster_pct": ("25", "35", "50"),
}


class TestProfiles:
    @pytest.mark.parametrize("setting", sorted(SPEC_TABLE))
    def test_profiles_match_spec_table_exactly(self, setting: str) -> None:
        for index, name in enumerate(("conservative", "balanced", "aggressive")):
            assert D(str(getattr(profile_limits(name), setting))) == D(
                SPEC_TABLE[setting][index]
            ), (name, setting)

    def test_options_policy_per_profile(self) -> None:
        assert profile_limits("conservative").options_policy is OptionsPolicy.OFF
        assert profile_limits("balanced").options_policy is OptionsPolicy.SPREADS_ONLY
        assert profile_limits("aggressive").options_policy is OptionsPolicy.SPREADS_ONLY

    def test_balanced_is_the_default_and_custom_starts_from_it(self) -> None:
        assert RiskLimits().profile is ProfileName.BALANCED
        assert RiskLimits() == profile_limits("balanced")
        custom = limits_from_mapping({"profile": "custom", "risk_per_trade_pct": "0.3"})
        assert custom.risk_per_trade_pct == D("0.3") and custom.max_daily_loss_pct == D(2)

    def test_defaults_for_configurable_settings(self) -> None:
        lim = RiskLimits()
        assert lim.margin_safety_factor == D("0.8") and lim.ramp_up_multiplier == D("0.5")
        assert lim.ramp_up_days == 10 and lim.ramp_up_enabled
        assert lim.kelly_fraction_cap == D("0.25")

    @pytest.mark.parametrize(
        "bad",
        [
            {"risk_per_trade_pct": "0"},
            {"risk_per_trade_pct": "11"},
            {"max_daily_loss_pct": "5", "max_weekly_loss_pct": "4"},
            {"max_per_instrument_pct": "40"},
            {"margin_warning_pct": "95"},
            {"ramp_up_multiplier": "1.5"},
            {"kelly_fraction_cap": "0.5"},
            {"margin_safety_factor": "1.2"},
            {"max_net_exposure": "3"},
            {"max_orders_per_second": "100"},
            {"typo_field": 1},
            {"risk_per_trade_pct": 0.5},  # float
            {"risk_per_trade_pct": "NaN"},
        ],
    )
    def test_invalid_limits_rejected(self, bad: dict[str, object]) -> None:
        with pytest.raises(LimitsError):
            limits_from_mapping({"profile": "balanced", **bad})

    def test_not_a_mapping(self) -> None:
        with pytest.raises(LimitsError):
            limits_from_mapping(["x"])  # type: ignore[arg-type]

    def test_ops_cap_combines_jurisdiction_limit(self) -> None:
        assert RiskLimits(jurisdiction_ops_cap=3).orders_per_second_cap == 3
        assert RiskLimits().orders_per_second_cap == 5
        assert RiskLimits(currency_exposure_caps_pct={"INR": D(30)}).currency_cap_pct("INR") == D(
            30
        )
        assert RiskLimits().currency_cap_pct("EUR") == D(100)


class TestCeilings:
    def test_customer_may_tighten_but_not_exceed(self) -> None:
        tight = SellerCeilings.product_maximums().model_copy(
            update={"risk_per_trade_pct": D("0.4")}
        )
        assert ceiling_violations(profile_limits("conservative"), tight) == []
        problems = ceiling_violations(profile_limits("balanced"), tight)
        assert problems == ["risk_per_trade_pct=0.5 exceeds the seller ceiling 0.4"]
        with pytest.raises(CeilingViolationError):
            effective_limits(profile_limits("balanced"), tight)

    def test_effective_is_min_of_customer_and_ceiling(self) -> None:
        eff = effective_limits(profile_limits("conservative"), MAX)
        assert eff.risk_per_trade_pct == D("0.25") and eff.max_orders_per_second == 5

    def test_options_policy_and_ramp_up_ceilings(self) -> None:
        no_options = MAX.model_copy(update={"options_policy": OptionsPolicy.OFF})
        assert "options_policy" in ceiling_violations(profile_limits("balanced"), no_options)[0]
        must_ramp = MAX.model_copy(update={"ramp_up_required": True})
        lim = RiskLimits(ramp_up_enabled=False)
        assert ceiling_violations(lim, must_ramp) == [
            "the license requires the live ramp-up to stay enabled"
        ]
        assert effective_limits(RiskLimits(), must_ramp).ramp_up_enabled
        net = RiskLimits(max_gross_exposure=D("1.5"), max_net_exposure=D("1.5"))
        assert ceiling_violations(net, MAX.model_copy(update={"max_gross_exposure": D(1)}))


class TestSignedFiles:
    def test_roundtrip_and_source(self, tmp_path: Path) -> None:
        path = tmp_path / "risk_limits.yaml"
        write_signed_limits(profile_limits("conservative"), path, KEY, MAX)
        snap = SignedLimitsSource(path, KEY, MAX).current()
        assert snap.customer == profile_limits("conservative") == snap.effective
        assert len(snap.content_sha256) == 64
        assert (tmp_path / "risk_limits.yaml.sig").exists()
        if sys.platform != "win32":  # Windows has no POSIX file modes
            assert oct(path.stat().st_mode)[-3:] == "600"

    def test_refuses_to_write_limits_above_ceiling(self, tmp_path: Path) -> None:
        with pytest.raises(CeilingViolationError):
            write_signed_limits(
                profile_limits("aggressive"),
                tmp_path / "l.yaml",
                KEY,
                MAX.model_copy(update={"max_leverage": D(2)}),
            )
        assert not (tmp_path / "l.yaml").exists()

    def test_tampered_file_is_rejected(self, tmp_path: Path) -> None:
        path = tmp_path / "risk_limits.yaml"
        write_signed_limits(profile_limits("balanced"), path, KEY, MAX)
        path.write_text(
            path.read_text().replace("risk_per_trade_pct: '0.5'", "risk_per_trade_pct: '0.9'")
        )
        with pytest.raises(LimitsIntegrityError, match="does not match its signature"):
            SignedLimitsSource(path, KEY, MAX).current()

    def test_missing_or_garbled_signature(self, tmp_path: Path) -> None:
        path = tmp_path / "risk_limits.yaml"
        write_signed_limits(profile_limits("balanced"), path, KEY, MAX)
        sig = tmp_path / "risk_limits.yaml.sig"
        original = sig.read_text()
        sig.unlink()
        with pytest.raises(LimitsIntegrityError, match="missing"):
            read_verified(path, KEY)
        for body in ("{not json", '{"alg": "none"}', '{"alg": "HMAC-SHA256"}', "[]"):
            sig.write_text(body)
            with pytest.raises(LimitsIntegrityError):
                read_verified(path, KEY)
        sig.write_text(original)
        assert read_verified(path, KEY)

    def test_signed_with_another_key(self, tmp_path: Path) -> None:
        path = tmp_path / "risk_limits.yaml"
        write_signed_limits(profile_limits("balanced"), path, OTHER_KEY, MAX)
        with pytest.raises(LimitsIntegrityError):
            SignedLimitsSource(path, KEY, MAX).current()

    def test_hand_signed_file_above_ceiling_is_rejected_at_load(self, tmp_path: Path) -> None:
        """Even a correctly signed file cannot exceed the seller ceilings."""
        path = tmp_path / "risk_limits.yaml"
        write_signed_limits(profile_limits("aggressive"), path, KEY, MAX)
        tight = MAX.model_copy(update={"risk_per_trade_pct": D("0.5")})
        with pytest.raises(CeilingViolationError):
            SignedLimitsSource(path, KEY, tight).current()

    def test_signed_but_invalid_content(self, tmp_path: Path) -> None:
        path = tmp_path / "risk_limits.yaml"
        for body in ("risk_per_trade_pct: [1, 2\n", "risk_per_trade_pct: 'abc'\n", "\xff\xfe"):
            path.write_bytes(body.encode("latin-1") if body.startswith("\xff") else body.encode())
            sign_file(path, KEY)
            with pytest.raises(LimitsError):
                SignedLimitsSource(path, KEY, MAX).current()

    def test_source_rechecks_on_every_change_and_never_falls_back(self, tmp_path: Path) -> None:
        path = tmp_path / "risk_limits.yaml"
        write_signed_limits(profile_limits("balanced"), path, KEY, MAX)
        source = SignedLimitsSource(path, KEY, MAX)
        first = source.current()
        assert source.current() is first  # unchanged files: cached
        path.write_text("garbage: [")
        with pytest.raises(LimitsError):
            source.current()
        with pytest.raises(LimitsError):  # still broken: no fallback to the old good copy
            source.current()
        write_signed_limits(profile_limits("conservative"), path, KEY, MAX)
        assert source.current().effective.profile is ProfileName.CONSERVATIVE
        path.unlink()
        with pytest.raises(LimitsIntegrityError):
            source.current()

    def test_signed_ceilings_file(self, tmp_path: Path) -> None:
        path = tmp_path / "ceilings.yaml"
        write_signed_ceilings(MAX, path, KEY)
        assert load_signed_ceilings(path, KEY) == MAX
        path.write_text(path.read_text().replace("max_leverage: '5'", "max_leverage: '50'"))
        with pytest.raises(LimitsIntegrityError):
            load_signed_ceilings(path, KEY)
        path.write_text("nonsense: 1\n")
        sign_file(path, KEY)
        with pytest.raises(LimitsError):
            load_signed_ceilings(path, KEY)


class TestKeys:
    def test_static_key_minimum_and_fingerprint(self) -> None:
        with pytest.raises(ValueError):
            StaticKeyProvider(b"short")
        assert key_fingerprint(b"k" * 32) != key_fingerprint(b"x" * 32)
        assert len(key_fingerprint(b"k" * 32)) == 16

    def test_keyring_provider_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import keyring as kr
        from keyring.errors import KeyringError

        store: dict[tuple[str, str], str] = {}
        monkeypatch.setattr(kr, "get_password", lambda s, n: store.get((s, n)))
        monkeypatch.setattr(kr, "set_password", lambda s, n, v: store.__setitem__((s, n), v))
        with pytest.raises(KeyUnavailableError, match="no key"):
            KeyringKeyProvider("svc", "limits").get_key()
        created = KeyringKeyProvider("svc", "limits", create_if_missing=True).get_key()
        assert len(created) == 32 and KeyringKeyProvider("svc", "limits").get_key() == created
        store[("svc", "bad")] = "!!notbase64!!"
        with pytest.raises(KeyUnavailableError, match="base64"):
            KeyringKeyProvider("svc", "bad").get_key()
        store[("svc", "short")] = "c2hvcnQ="
        with pytest.raises(KeyUnavailableError, match="shorter"):
            KeyringKeyProvider("svc", "short").get_key()

        def broken(*_: object) -> None:
            raise KeyringError("locked")

        monkeypatch.setattr(kr, "get_password", broken)
        with pytest.raises(KeyUnavailableError, match="unavailable"):
            KeyringKeyProvider("svc", "limits").get_key()

        def weird(*_: object) -> None:
            raise RuntimeError("backend crashed")

        monkeypatch.setattr(kr, "get_password", weird)
        with pytest.raises(KeyUnavailableError, match="error"):
            KeyringKeyProvider("svc", "limits").get_key()
