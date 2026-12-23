from __future__ import annotations

import ast
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bot.core.enums import Mode
from bot.licensing import (
    CORE_STRATEGY_IDS,
    BadSignatureError,
    Feature,
    LicenseManager,
    LicenseStateName,
    MalformedLicenseError,
    NoTrustedKeyError,
    Tier,
    fingerprint_of,
    verify_license,
    verify_revocations,
)
from bot.licensing.codec import b64d, b64e, split_signed
from bot.licensing.models import Branding, LicenseClaims
from bot.risk.ceilings import SellerCeilings
from tools.seller import licensectl
from tools.seller import signing as sg

NOW = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[2]
MINE = fingerprint_of("this-machine")


@pytest.fixture(scope="module")
def pair() -> sg.KeyPair:
    return sg.generate_keypair()


def claims(**over: object) -> LicenseClaims:
    kw: dict[str, object] = {
        "license_id": "acme-001",
        "customer_id": "acme",
        "tier": Tier.PRO,
        "days": 365,
        "now": NOW,
        "machine_ids": [MINE],
        "jurisdictions": ["IN"],
    }
    kw.update(over)
    return sg.build_claims(**kw)  # type: ignore[arg-type]


def manager(
    pair: sg.KeyPair, tmp_path: Path, c: LicenseClaims | None = None, **over: object
) -> LicenseManager:
    text = (
        sg.sign_license(c or claims(), pair)
        if "license_text" not in over
        else over.pop("license_text")
    )
    kw: dict[str, object] = {
        "license_text": text,
        "trusted_keys": {pair.kid: pair.public},
        "state_file": tmp_path / "state.json",
        "fingerprint": lambda: MINE,
    }
    kw.update(over)
    return LicenseManager(**kw)  # type: ignore[arg-type]


# ---------------------------------------------------------------------- signing and format
def test_round_trip_and_ceilings_are_stamped_with_the_license_id(pair: sg.KeyPair) -> None:
    c = claims()
    got = verify_license(sg.sign_license(c, pair), {pair.kid: pair.public})
    assert got == c and got.ceilings.license_id == "acme-001"
    assert isinstance(got.ceilings, SellerCeilings) and got.features == sg.TIER_FEATURES[Tier.PRO]


def test_any_edit_of_the_payload_or_signature_is_rejected(pair: sg.KeyPair) -> None:
    text = sg.sign_license(claims(), pair)
    parsed = split_signed(text, "BLK1")
    edited = json.loads(parsed.payload)
    edited["tier"] = "enterprise"
    forged = f"BLK1.{pair.kid}.{b64e(json.dumps(edited).encode())}.{b64e(parsed.signature)}"
    with pytest.raises(BadSignatureError):
        verify_license(forged, {pair.kid: pair.public})
    flipped = bytearray(parsed.signature)
    flipped[0] ^= 1
    with pytest.raises(BadSignatureError):
        verify_license(
            f"BLK1.{pair.kid}.{b64e(parsed.payload)}.{b64e(bytes(flipped))}",
            {pair.kid: pair.public},
        )
    other = sg.generate_keypair()
    with pytest.raises(BadSignatureError):  # signed by someone else under the same key id
        verify_license(
            sg.sign_license(claims(), other).replace(other.kid, pair.kid), {pair.kid: pair.public}
        )


def test_malformed_unknown_key_and_missing_key(pair: sg.KeyPair) -> None:
    for junk in ["", "hello", "BLK1.a.b", "XXX1.a.b.c", "BLK1.a.!!!.c"]:
        with pytest.raises(MalformedLicenseError):
            verify_license(junk, {pair.kid: pair.public})
    text = sg.sign_license(claims(), pair)
    with pytest.raises(NoTrustedKeyError):
        verify_license(text, {})
    with pytest.raises(NoTrustedKeyError):
        verify_license(text, {"deadbeef": pair.public})
    assert b64d(b64e(b"\x00\xff")) == b"\x00\xff"


def test_whitespace_wrapped_license_text_still_verifies(pair: sg.KeyPair) -> None:
    text = sg.sign_license(claims(), pair)
    wrapped = "\n".join(text[i : i + 60] for i in range(0, len(text), 60)) + "\n"
    assert verify_license(wrapped, {pair.kid: pair.public}).license_id == "acme-001"


def test_claim_consistency_rules() -> None:
    with pytest.raises(ValueError, match="one broker"):
        claims(tier=Tier.STANDARD, max_brokers=2)
    with pytest.raises(ValueError, match="white-label"):
        claims(tier=Tier.PRO, branding=Branding(product_name="X"))
    ok = claims(tier=Tier.ENTERPRISE, branding=Branding(product_name="Acme Algo"))
    assert Feature.WHITE_LABEL in ok.features and Feature.MULTI_ACCOUNT in ok.features
    with pytest.raises(ValueError, match="before it was issued"):
        claims(days=-1)
    with pytest.raises(ValueError):  # ceilings carry another license id
        LicenseClaims(
            **{**claims().model_dump(), "ceilings": SellerCeilings.product_maximums("other")}
        )


def test_tiers_features_and_adapters() -> None:
    std, pro = claims(tier=Tier.STANDARD, adapters=["zerodha"]), claims(tier=Tier.PRO)
    assert Feature.AI_LAYER not in std.features and Feature.LEARNING_LOOP not in std.features
    assert std.max_brokers == 1 and std.allows_adapter("zerodha") and not std.allows_adapter("ibkr")
    assert (
        pro.allows_adapter("anything") and Feature.AI_LAYER in pro.features and pro.max_brokers >= 2
    )


def test_ai_autonomy_is_in_no_tier_and_only_added_by_hand() -> None:
    for tier in Tier:
        assert Feature.AI_AUTONOMY not in claims(tier=tier).features
    assert Feature.AI_AUTONOMY in claims(tier=Tier.PRO, live_autonomy=True).features


# ---------------------------------------------------------------------- the manager
def test_valid_license_allows_everything_its_tier_allows(pair: sg.KeyPair, tmp_path: Path) -> None:
    m = manager(pair, tmp_path)
    status = m.evaluate(NOW)
    assert (
        status.state is LicenseStateName.VALID
        and status.entries_allowed
        and status.days_left == 365
    )
    assert m.entry_gate(Mode.LIVE, NOW) is None and m.check_adapter("ibkr", NOW) is None
    assert m.has_feature(Feature.AI_LAYER, NOW) and m.strategy_allowed("pairs_stat_arb", NOW)
    assert m.ceilings(NOW).license_id == "acme-001" and m.seller_jurisdictions(NOW) == ("IN",)


def test_standard_tier_limits(pair: sg.KeyPair, tmp_path: Path) -> None:
    m = manager(pair, tmp_path, claims(tier=Tier.STANDARD, adapters=["zerodha"]))
    assert m.check_adapter("ibkr", NOW) == "ibkr is not included in this license"
    assert (
        m.check_broker_count({"zerodha", "ibkr"}, NOW)
        == "this license allows 1 broker(s), 2 configured"
    )
    assert m.check_broker_count({"zerodha"}, NOW) is None
    assert m.strategy_allowed("trend_following", NOW) and not m.strategy_allowed(
        "pairs_stat_arb", NOW
    )
    assert not m.has_feature(Feature.AI_LAYER, NOW)


def test_core_strategy_ids_exist_in_the_catalogue() -> None:
    from bot.strategies import registry  # noqa: PLC0415

    assert CORE_STRATEGY_IDS <= set(registry.all_ids())


def test_expiry_warning_grace_then_a_safe_freeze(pair: sg.KeyPair, tmp_path: Path) -> None:
    c = claims(days=30)
    m = manager(pair, tmp_path, c)
    assert m.evaluate(NOW).state is LicenseStateName.VALID
    soon = m.evaluate(NOW + timedelta(days=20))
    assert (
        soon.state is LicenseStateName.EXPIRING and soon.entries_allowed and "renew" in soon.message
    )
    grace = m.evaluate(NOW + timedelta(days=35))
    assert (
        grace.state is LicenseStateName.GRACE
        and grace.entries_allowed
        and "grace ends" in grace.message
    )
    gone = m.evaluate(NOW + timedelta(days=45))
    assert (
        gone.state is LicenseStateName.EXPIRED and not gone.entries_allowed and gone.exits_allowed
    )
    assert "stops and exits keep working" in gone.message
    assert m.entry_gate(Mode.LIVE, NOW + timedelta(days=45)) == gone.message
    assert (
        m.entry_gate(Mode.PAPER, NOW + timedelta(days=45)) is None
    )  # evaluation in PAPER never needs a license


def test_missing_and_invalid_licenses_freeze_entries_but_paper_runs(
    pair: sg.KeyPair, tmp_path: Path
) -> None:
    none = manager(pair, tmp_path, license_text=None)
    assert (
        none.evaluate(NOW).state is LicenseStateName.MISSING
        and none.entry_gate(Mode.LIVE, NOW) == "no license installed"
    )
    assert none.entry_gate(Mode.PAPER, NOW) is None
    with pytest.raises(Exception, match="no license"):
        none.ceilings(NOW)
    bad = manager(pair, tmp_path, license_text="BLK1.x.y.z")
    assert (
        bad.evaluate(NOW).state is LicenseStateName.INVALID
        and not bad.evaluate(NOW).entries_allowed
    )
    assert bad.check_adapter("ibkr", NOW) is not None


def test_machine_binding(pair: sg.KeyPair, tmp_path: Path) -> None:
    other = manager(pair, tmp_path, fingerprint=lambda: fingerprint_of("another"))
    s = other.evaluate(NOW)
    assert (
        s.state is LicenseStateName.WRONG_MACHINE
        and not s.entries_allowed
        and "transfer" in s.message
    )
    unknown = manager(pair, tmp_path, fingerprint=lambda: None)
    assert unknown.evaluate(NOW).state is LicenseStateName.WRONG_MACHINE
    unbound = manager(pair, tmp_path, claims(machine_ids=[]), fingerprint=lambda: None)
    assert unbound.evaluate(NOW).state is LicenseStateName.VALID


def test_clock_rollback_is_detected_and_a_small_skew_is_tolerated(
    pair: sg.KeyPair, tmp_path: Path
) -> None:
    m = manager(pair, tmp_path, claims(days=30))
    m.evaluate(NOW + timedelta(days=40))  # real time has moved past expiry
    rolled = m.evaluate(NOW)  # someone sets the clock back to "extend" the license
    assert rolled.state is LicenseStateName.CLOCK_ROLLBACK and not rolled.entries_allowed
    again = manager(
        pair, tmp_path, claims(days=30)
    )  # a restart sees the same persisted high-water mark
    assert again.evaluate(NOW).state is LicenseStateName.CLOCK_ROLLBACK
    fresh = manager(pair, tmp_path / "x", claims()) if (tmp_path / "x").mkdir() is None else None
    assert fresh is not None
    fresh.evaluate(NOW)
    assert (
        fresh.evaluate(NOW - timedelta(hours=3)).state is LicenseStateName.VALID
    )  # minor skew is fine


def test_damaged_state_file_is_not_fatal(pair: sg.KeyPair, tmp_path: Path) -> None:
    (tmp_path / "state.json").write_text("not json")
    assert manager(pair, tmp_path).evaluate(NOW).state is LicenseStateName.VALID


# ---------------------------------------------------------------------- seller operations
def test_renewal_extends_and_keeps_the_binding(pair: sg.KeyPair) -> None:
    old = claims(days=30)
    new = sg.renew_claims(old, new_license_id="acme-002", days=365, now=NOW + timedelta(days=10))
    assert new.expires_at == old.expires_at + timedelta(
        days=365
    )  # renewing early never wastes remaining days
    assert new.machine_ids == old.machine_ids and new.ceilings.license_id == "acme-002"
    late = sg.renew_claims(old, new_license_id="acme-003", days=30, now=NOW + timedelta(days=60))
    assert late.expires_at == NOW + timedelta(days=90)
    verify_license(sg.sign_license(new, pair), {pair.kid: pair.public})


def test_transfer_allowance_and_revocation(pair: sg.KeyPair, tmp_path: Path) -> None:
    old = claims(transfers_allowed=1)
    moved = sg.transfer_claims(
        old, new_license_id="acme-002", machine_id=fingerprint_of("new-box"), now=NOW
    )
    assert moved.machine_ids == (fingerprint_of("new-box"),) and moved.transfers_used == 1
    with pytest.raises(ValueError, match="allowance"):
        sg.transfer_claims(moved, new_license_id="acme-003", machine_id=fingerprint_of("third"))
    revocations = sg.revoke(None, ["acme-001"], pair, now=NOW)
    assert verify_revocations(revocations, {pair.kid: pair.public}).revoked == {"acme-001"}
    more = sg.revoke(revocations, ["acme-009"], pair, now=NOW + timedelta(days=1))
    assert verify_revocations(more, {pair.kid: pair.public}).revoked == {"acme-001", "acme-009"}
    m = manager(pair, tmp_path, old, revocations_text=more)
    assert m.evaluate(NOW).state is LicenseStateName.REVOKED and not m.evaluate(NOW).entries_allowed
    forged = (
        manager(pair, tmp_path / "f", old, revocations_text=more[:-4] + "AAAA")
        if (tmp_path / "f").mkdir() is None
        else None
    )
    assert (
        forged is not None and forged.evaluate(NOW).state is LicenseStateName.VALID
    )  # an unverifiable list is ignored


@pytest.mark.skipif(
    sys.platform == "win32", reason="the seller tool refuses its key file on Windows"
)
def test_cli_end_to_end(
    pair: sg.KeyPair, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    d = tmp_path / "keys"
    assert licensectl.main(["keygen", "--dir", str(d)]) == 0
    if sys.platform != "win32":  # Windows has no POSIX file modes
        assert (d / "seller.pem").stat().st_mode & 0o077 == 0  # owner-only
    with pytest.raises(FileExistsError):
        licensectl.main(["keygen", "--dir", str(d)])  # never overwrite a private key
    key, log = str(d / "seller.pem"), str(tmp_path / "issued.jsonl")
    out = tmp_path / "acme.license"
    assert licensectl.main(["issue", "--key", key, "--customer", "acme", "--tier", "pro", "--days", "30", "--machine", MINE,
                            "--jurisdictions", "IN,US", "--out", str(out), "--log", log]) == 0  # fmt: skip
    pub = str(d / "public_key.b64")
    assert licensectl.main(["show", str(out), "--pub", pub]) == 0
    out_text = capsys.readouterr().out
    shown = json.loads(out_text[out_text.index("{") :])
    assert shown["customer_id"] == "acme" and shown["seller_jurisdictions"] == ["IN", "US"]
    mine = tmp_path / "mine.license"
    assert licensectl.main(["issue", "--key", key, "--customer", "me", "--tier", "pro", "--days", "30", "--machine", MINE,
                            "--live-autonomy", "--out", str(mine), "--log", str(tmp_path / "mine.jsonl")]) == 0  # fmt: skip
    assert "without asking" in capsys.readouterr().err
    renewed = tmp_path / "acme2.license"
    assert (
        licensectl.main(
            [
                "renew",
                "--key",
                key,
                "--license",
                str(out),
                "--days",
                "30",
                "--out",
                str(renewed),
                "--log",
                log,
            ]
        )
        == 0
    )
    moved = tmp_path / "acme3.license"
    rev = tmp_path / "rev.txt"
    assert licensectl.main(["transfer", "--key", key, "--license", str(renewed), "--machine", fingerprint_of("b"), "--out", str(moved),
                            "--list", str(rev), "--log", log]) == 0  # fmt: skip
    assert licensectl.main(["revoke", "--key", key, "--license-id", "zzz", "--list", str(rev)]) == 0
    events = [json.loads(line)["event"] for line in Path(log).read_text().splitlines()]
    assert events == ["issue", "renew", "transfer"]
    loose = tmp_path / "loose.pem"
    loose.write_bytes((d / "seller.pem").read_bytes())
    loose.chmod(0o644)
    with pytest.raises(PermissionError):
        sg.load_private_key(loose)


# ---------------------------------------------------------------------- the private key stays out of the product
def test_the_only_private_key_code_in_the_package_is_the_dashboards_tls_key() -> None:
    holders = sorted(
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "bot").rglob("*.py")
        if "private_bytes" in path.read_text() or "Ed25519PrivateKey" in path.read_text()
    )
    assert holders == ["bot/interfaces/tls.py"]
    source = (ROOT / "bot/interfaces/tls.py").read_text()
    assert "Ed25519" not in source and "license" not in source.lower().replace("licensing", "")


def test_no_signing_code_ships_in_the_customer_package() -> None:
    offenders = []
    for path in (ROOT / "bot").rglob("*.py"):
        if path.relative_to(ROOT).as_posix() == "bot/interfaces/tls.py":
            continue  # the dashboard's own TLS key (self-signed certificate): not a licensing key; tested separately below
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Name | ast.Attribute | ast.alias):
                name = (
                    getattr(node, "id", None)
                    or getattr(node, "attr", None)
                    or getattr(node, "name", None)
                )
                if name in {"Ed25519PrivateKey", "load_pem_private_key", "private_bytes"}:
                    offenders.append(f"{path.relative_to(ROOT)}: {name}")
    assert offenders == []
    wheel = (ROOT / "pyproject.toml").read_text()
    assert 'packages = ["bot"]' in wheel  # tools/seller is not packaged for customers


# ------------------------------------------------------------------ tier enforcement in the running bot (G-20)
from bot.runtime.app import BuildError, _enforce_license_tier  # noqa: E402


def _app_config(
    *,
    brokers: list[str] | None = None,
    strategy_ids: list[str] | None = None,
    learning: bool = False,
    ai: bool = False,
) -> Any:
    from types import SimpleNamespace  # noqa: PLC0415

    return SimpleNamespace(
        brokers=[SimpleNamespace(name=b, adapter=b.split("-")[0]) for b in (brokers or [])],
        strategies=[SimpleNamespace(id=s) for s in (strategy_ids or ["trend_following"])],
        learning={"enabled": learning},
        ai={"enabled": ai},
    )


def test_a_standard_license_refuses_a_second_broker(pair: sg.KeyPair, tmp_path: Path) -> None:
    c = claims(tier=Tier.STANDARD, max_brokers=1)
    lm = manager(pair, tmp_path, c)
    with pytest.raises(BuildError, match="broker"):
        _enforce_license_tier(lm, _app_config(brokers=["alpaca", "paper"]), {"alpaca", "paper"}, {})


def test_a_standard_license_refuses_a_non_core_strategy(pair: sg.KeyPair, tmp_path: Path) -> None:
    c = claims(tier=Tier.STANDARD)
    lm = manager(pair, tmp_path, c)
    with pytest.raises(BuildError, match="ai_swing"):
        _enforce_license_tier(lm, _app_config(strategy_ids=["ai_swing"]), {"alpaca"}, {})


def test_learning_loop_requires_pro(pair: sg.KeyPair, tmp_path: Path) -> None:
    c = claims(tier=Tier.STANDARD)
    lm = manager(pair, tmp_path, c)
    with pytest.raises(BuildError, match="learning"):
        _enforce_license_tier(lm, _app_config(learning=True), {"alpaca"}, {})


def test_ai_layer_requires_pro(pair: sg.KeyPair, tmp_path: Path) -> None:
    c = claims(tier=Tier.STANDARD)
    lm = manager(pair, tmp_path, c)
    with pytest.raises(BuildError, match="AI"):
        _enforce_license_tier(lm, _app_config(ai=True), {"alpaca"}, {})


def test_a_pro_license_accepts_learning_and_all_strategies(
    pair: sg.KeyPair, tmp_path: Path
) -> None:
    lm = manager(pair, tmp_path)  # PRO by default
    _enforce_license_tier(
        lm, _app_config(strategy_ids=["ai_swing"], learning=True, ai=True), {"alpaca"}, {}
    )


def test_multiple_violations_are_reported_together(pair: sg.KeyPair, tmp_path: Path) -> None:
    c = claims(tier=Tier.STANDARD, max_brokers=1)
    lm = manager(pair, tmp_path, c)
    with pytest.raises(BuildError) as exc_info:
        _enforce_license_tier(
            lm,
            _app_config(
                strategy_ids=["ai_swing"], learning=True, ai=True, brokers=["alpaca", "paper"]
            ),
            {"alpaca", "paper"},
            {},
        )
    msg = str(exc_info.value)
    assert "broker" in msg and "ai_swing" in msg and "learning" in msg and "AI" in msg


def test_several_accounts_of_one_broker_need_the_enterprise_license(
    pair: sg.KeyPair, tmp_path: Path
) -> None:
    accounts = ["alpaca-main", "alpaca-second"]
    (tmp_path / "pro").mkdir()
    (tmp_path / "ent").mkdir()
    pro = manager(pair, tmp_path / "pro", claims(tier=Tier.PRO))
    with pytest.raises(BuildError, match="multi-account"):
        _enforce_license_tier(pro, _app_config(brokers=accounts), set(accounts), {})
    enterprise = manager(
        pair, tmp_path / "ent", claims(license_id="acme-ent", tier=Tier.ENTERPRISE)
    )
    _enforce_license_tier(enterprise, _app_config(brokers=accounts), set(accounts), {})


def test_one_account_each_of_two_brokers_is_a_pro_license_not_multi_account(
    pair: sg.KeyPair, tmp_path: Path
) -> None:
    two = ["alpaca-main", "ibkr-main"]
    _enforce_license_tier(manager(pair, tmp_path), _app_config(brokers=two), set(two), {})


def test_a_label_is_not_an_adapter_type(pair: sg.KeyPair, tmp_path: Path) -> None:
    """The license lists adapter types; an account labelled "my-alpaca" is still alpaca."""
    c = claims(tier=Tier.STANDARD, adapters=["alpaca"])
    lm = manager(pair, tmp_path, c)
    _enforce_license_tier(lm, _app_config(brokers=["alpaca-my"]), {"alpaca-my"}, {})
    with pytest.raises(BuildError, match="ibkr"):
        _enforce_license_tier(lm, _app_config(brokers=["ibkr-x"]), {"ibkr-x"}, {})


def test_an_account_cap_per_broker_is_enforced(pair: sg.KeyPair, tmp_path: Path) -> None:
    c = claims(license_id="acme-cap", tier=Tier.ENTERPRISE)
    capped = c.model_copy(update={"max_accounts": 2})
    lm = manager(pair, tmp_path, capped)
    three = ["alpaca-a", "alpaca-b", "alpaca-c"]
    with pytest.raises(BuildError, match="2 account"):
        _enforce_license_tier(lm, _app_config(brokers=three), set(three), {})
