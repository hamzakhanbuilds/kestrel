"""Signed releases: only the seller's signature is trusted; a bad download, a downgrade or an open position stops an update."""

from __future__ import annotations

import base64
import hashlib
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from bot.core.clock import FixedClock
from bot.licensing import Tier
from bot.licensing.codec import RELEASE_PREFIX, b64e
from bot.updates import (
    EnvFileActivator,
    SymlinkActivator,
    UpdateError,
    UpdateManager,
    parse_release,
    version_key,
)
from tools.seller import releasectl
from tools.seller import signing as sg

NOW = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
PAYLOAD = b"wheel-bytes" * 100


@pytest.fixture(scope="module")
def pair() -> sg.KeyPair:
    return sg.generate_keypair()


def manifest(
    pair: sg.KeyPair, version: str = "1.1.0", data: bytes = PAYLOAD, **over: object
) -> str:
    body: dict[str, object] = {
        "version": version,
        "released_at": NOW.isoformat(),
        "changelog": "Fixes.",
        "artifacts": [
            {
                "name": "bot.whl",
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
                "url": "https://downloads.example.com/bot.whl",
            }
        ],
        **over,
    }
    return sg.sign_release(body, pair)


def make(
    tmp_path: Path,
    pair: sg.KeyPair,
    *,
    current: str = "1.0.0",
    served: bytes = PAYLOAD,
    positions: int | None = 0,
    activator: object = None,
) -> UpdateManager:
    return UpdateManager(
        root=tmp_path,
        trusted_keys={pair.kid: pair.public},
        current_version=current,
        fetch=lambda url: served,
        clock=FixedClock(NOW),
        activator=activator or SymlinkActivator(tmp_path),  # type: ignore[arg-type]
        live_positions=lambda: positions,
    )


def test_versions_sort_numerically_and_prereleases_come_first() -> None:
    assert version_key("1.10.0") > version_key("1.9.9")
    assert version_key("1.1.0-rc1") < version_key("1.1.0")
    assert version_key("2.0") > version_key("1.99.99")
    with pytest.raises(UpdateError):
        version_key("latest")


def test_a_release_signed_by_the_seller_parses(pair: sg.KeyPair) -> None:
    release = parse_release(manifest(pair), {pair.kid: pair.public})
    assert release.version == "1.1.0"
    assert release.artifacts[0].name == "bot.whl"


def test_a_release_signed_by_someone_else_is_refused(pair: sg.KeyPair) -> None:
    other = sg.generate_keypair()
    with pytest.raises(UpdateError, match="not trusted"):
        parse_release(manifest(other), {pair.kid: pair.public})


def test_a_tampered_manifest_is_refused(pair: sg.KeyPair) -> None:
    text = manifest(pair)
    prefix, kid, payload, sig = text.split(".")
    forged = b64e(
        base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)).replace(b"1.1.0", b"9.9.9")
    )
    with pytest.raises(UpdateError, match="not trusted"):
        parse_release(".".join([prefix, kid, forged, sig]), {pair.kid: pair.public})


def test_a_license_cannot_be_replayed_as_a_release(pair: sg.KeyPair) -> None:
    claims = sg.build_claims(
        license_id="lic-1",
        customer_id="c",
        tier=Tier.PRO,
        days=30,
    )
    license_text = sg.sign_license(claims, pair)
    assert not license_text.startswith(RELEASE_PREFIX)
    with pytest.raises(UpdateError):
        parse_release(license_text, {pair.kid: pair.public})
    # nor a release re-labelled as a license-signed text: the domain tag differs, so the signature fails
    relabelled = "BRL1." + license_text.split(".", 1)[1]
    with pytest.raises(UpdateError):
        parse_release(relabelled, {pair.kid: pair.public})


@pytest.mark.parametrize(
    "bad",
    [
        {"artifacts": [{"name": "../evil", "sha256": "0" * 64, "size": 5, "url": "https://x/y"}]},
        {"artifacts": [{"name": "a", "sha256": "xyz", "size": 5, "url": "https://x/y"}]},
        {"artifacts": [{"name": "a", "sha256": "0" * 64, "size": 5, "url": "http://x/y"}]},
        {"artifacts": [{"name": "a", "sha256": "0" * 64, "size": 0, "url": "https://x/y"}]},
        {"artifacts": []},
        {"version": "banana"},
    ],
)
def test_malformed_releases_are_refused(pair: sg.KeyPair, bad: dict[str, object]) -> None:
    with pytest.raises(UpdateError):
        parse_release(manifest(pair, **bad), {pair.kid: pair.public})


def test_stage_downloads_and_verifies_then_apply_switches_atomically(
    tmp_path: Path, pair: sg.KeyPair
) -> None:
    mgr = make(tmp_path, pair)
    text = manifest(pair)
    staged = mgr.stage(text)
    assert (staged / "bot.whl").read_bytes() == PAYLOAD
    assert "Fixes." in (staged / "CHANGELOG.md").read_text()
    assert not (tmp_path / "current").exists()  # staging never activates
    assert mgr.apply(text) == "1.0.0"
    assert (tmp_path / "current").is_symlink()
    assert (tmp_path / "current" / "bot.whl").read_bytes() == PAYLOAD
    assert mgr.current_version == "1.1.0"
    assert [e["action"] for e in mgr.history()] == ["staged", "applied"]


def test_a_corrupted_download_is_never_staged(tmp_path: Path, pair: sg.KeyPair) -> None:
    mgr = make(tmp_path, pair, served=PAYLOAD[:-1] + b"X")
    with pytest.raises(UpdateError, match="does not match"):
        mgr.stage(manifest(pair))
    assert list((tmp_path / "staged" / "1.1.0").iterdir()) == []
    with pytest.raises(UpdateError, match="stage it again"):
        mgr.apply(manifest(pair))


def test_a_truncated_download_is_never_staged(tmp_path: Path, pair: sg.KeyPair) -> None:
    mgr = make(tmp_path, pair, served=PAYLOAD[:10])
    with pytest.raises(UpdateError):
        mgr.stage(manifest(pair))


def test_a_file_changed_after_staging_is_refused_at_apply(tmp_path: Path, pair: sg.KeyPair) -> None:
    mgr = make(tmp_path, pair)
    text = manifest(pair)
    staged = mgr.stage(text)
    (staged / "bot.whl").write_bytes(b"swapped")
    with pytest.raises(UpdateError, match="changed since"):
        mgr.apply(text)
    assert not (tmp_path / "current").exists()


def test_an_update_never_goes_backwards_or_sideways(tmp_path: Path, pair: sg.KeyPair) -> None:
    mgr = make(tmp_path, pair, current="1.1.0")
    with pytest.raises(UpdateError, match="not newer"):
        mgr.stage(manifest(pair, "1.1.0"))
    with pytest.raises(UpdateError, match="not newer"):
        mgr.stage(manifest(pair, "1.0.5"))


def test_min_from_forces_the_intermediate_step(tmp_path: Path, pair: sg.KeyPair) -> None:
    mgr = make(tmp_path, pair, current="1.0.0")
    with pytest.raises(UpdateError, match=r"update to 1\.5\.0 first"):
        mgr.stage(manifest(pair, "2.0.0", min_from="1.5.0"))


def test_automatic_updates_wait_for_flat_books(tmp_path: Path, pair: sg.KeyPair) -> None:
    mgr = make(tmp_path, pair, positions=2)
    text = manifest(pair)
    mgr.stage(text)
    with pytest.raises(UpdateError, match="open"):
        mgr.apply(text, automatic=True)
    with pytest.raises(UpdateError, match="open"):
        mgr.apply(text)  # a person must confirm it explicitly
    assert not (tmp_path / "current").exists()
    mgr.apply(text, confirm_open_positions=True)
    assert mgr.history()[-1]["confirmed_open_positions"] is True


def test_automatic_updates_fail_closed_when_positions_are_unknown(
    tmp_path: Path, pair: sg.KeyPair
) -> None:
    mgr = make(tmp_path, pair, positions=None)
    text = manifest(pair)
    mgr.stage(text)
    with pytest.raises(UpdateError, match="cannot tell"):
        mgr.apply(text, automatic=True)


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="release folders are swapped by symlink; the Windows app does not self-update",
)
def test_rollback_restores_the_previous_release(tmp_path: Path, pair: sg.KeyPair) -> None:
    old = tmp_path / "releases" / "1.0.0"
    old.mkdir(parents=True)
    (old / "bot.whl").write_bytes(b"old")
    activator = SymlinkActivator(tmp_path)
    activator._point(old)  # the installed 1.0.0
    mgr = make(tmp_path, pair, activator=activator)
    text = manifest(pair)
    mgr.stage(text)
    mgr.apply(text)
    assert (tmp_path / "current" / "bot.whl").read_bytes() == PAYLOAD
    assert mgr.rollback(reason="crashes at start") == "1.0.0"
    assert (tmp_path / "current" / "bot.whl").read_bytes() == b"old"
    assert mgr.bad_versions() == {"1.1.0"}
    assert mgr.history()[-1]["reason"] == "crashes at start"
    with pytest.raises(UpdateError, match="no applied update"):
        mgr.rollback(reason="again")  # a rollback is consumed: it cannot be repeated onto nothing
    with pytest.raises(UpdateError, match="rolled back as bad"):
        mgr.apply(text)  # and the version that was rolled back is not quietly reinstalled


def test_rollback_also_waits_for_flat_books(tmp_path: Path, pair: sg.KeyPair) -> None:
    mgr = make(tmp_path, pair, positions=0)
    text = manifest(pair)
    mgr.stage(text)
    mgr.apply(text)
    busy = UpdateManager(
        root=tmp_path, trusted_keys={pair.kid: pair.public}, current_version="1.1.0", fetch=lambda u: b"",
        clock=FixedClock(NOW), activator=SymlinkActivator(tmp_path), live_positions=lambda: 1,
    )  # fmt: skip
    with pytest.raises(UpdateError, match="open"):
        busy.rollback(reason="x")


def test_env_file_activator_pins_the_image_and_rolls_back(tmp_path: Path, pair: sg.KeyPair) -> None:
    env = tmp_path / ".env"
    env.write_text("BOT_IMAGE=trading-bot:1.0.0\nBOT_UID=501\n")
    mgr = make(tmp_path, pair, activator=EnvFileActivator(env))
    text = manifest(pair, image="registry.example.com/trading-bot@sha256:" + "a" * 64)
    mgr.stage(text)
    mgr.apply(text)
    assert "BOT_IMAGE=registry.example.com/trading-bot@sha256:" in env.read_text()
    assert "BOT_UID=501" in env.read_text()
    if sys.platform != "win32":  # Windows has no POSIX file modes
        assert oct(env.stat().st_mode & 0o777) == "0o600"
    mgr.rollback(reason="bad")
    assert "BOT_IMAGE=trading-bot:1.0.0" in env.read_text()


def test_env_activator_needs_an_image(tmp_path: Path, pair: sg.KeyPair) -> None:
    mgr = make(tmp_path, pair, activator=EnvFileActivator(tmp_path / ".env"))
    text = manifest(pair)
    mgr.stage(text)
    with pytest.raises(UpdateError, match="no container image"):
        mgr.apply(text)


def test_a_corrupt_history_file_stops_updates(tmp_path: Path, pair: sg.KeyPair) -> None:
    (tmp_path / "updates.json").write_text("{not json")
    with pytest.raises(UpdateError, match="unreadable"):
        make(tmp_path, pair).history()


@pytest.mark.skipif(
    sys.platform == "win32", reason="the seller tool refuses its key file on Windows"
)
def test_releasectl_signs_what_the_bot_accepts(tmp_path: Path, pair: sg.KeyPair) -> None:
    key = tmp_path / "seller.pem"
    sg.save_private_key(pair, key)
    pub = tmp_path / "pub.b64"
    pub.write_text(b64e(pair.public))
    wheel = tmp_path / "bot-1.2.0.whl"
    wheel.write_bytes(PAYLOAD)
    notes = tmp_path / "notes.md"
    notes.write_text("What changed.")
    out = tmp_path / "release.manifest"
    code = releasectl.main(
        ["sign", "--key", str(key), "--version", "1.2.0", "--base-url", "https://d.example.com/1.2.0/",
         "--artifact", str(wheel), "--changelog", str(notes), "--out", str(out)]
    )  # fmt: skip
    assert code == 0
    release = parse_release(out.read_text().strip(), {pair.kid: pair.public})
    assert release.artifacts[0].url == "https://d.example.com/1.2.0/bot-1.2.0.whl"
    assert release.artifacts[0].sha256 == hashlib.sha256(PAYLOAD).hexdigest()
    assert releasectl.main(["show", str(out), "--pub", str(pub)]) == 0


@pytest.mark.skipif(
    sys.platform == "win32", reason="the seller tool refuses its key file on Windows"
)
def test_releasectl_refuses_to_write_an_http_manifest(tmp_path: Path, pair: sg.KeyPair) -> None:
    key = tmp_path / "seller.pem"
    sg.save_private_key(pair, key)
    wheel = tmp_path / "w.whl"
    wheel.write_bytes(PAYLOAD)
    out = tmp_path / "m"
    code = releasectl.main(
        ["sign", "--key", str(key), "--version", "1.2.0", "--base-url", "http://insecure.example.com",
         "--artifact", str(wheel), "--out", str(out)]
    )  # fmt: skip
    assert code == 1
    assert not out.exists()


def test_a_manual_update_when_positions_cannot_be_checked_needs_an_explicit_yes(
    tmp_path: Path, pair: sg.KeyPair
) -> None:
    mgr = make(tmp_path, pair, positions=None)
    text = manifest(pair)
    mgr.stage(text)
    with pytest.raises(UpdateError, match="cannot tell whether positions are open"):
        mgr.apply(text)
    assert not (tmp_path / "current").exists()
    mgr.apply(text, confirm_open_positions=True)
    assert (tmp_path / "current").is_symlink()
