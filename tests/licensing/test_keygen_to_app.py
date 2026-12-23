"""The steps in docs/beta-monitoring.md: the key ``keygen`` writes is the key the app reads."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bot.licensing.codec import b64e
from bot.licensing.errors import LicenseError
from bot.licensing.trusted_keys import load_trusted_keys
from tools.seller import licensectl


def test_the_public_key_file_keygen_writes_is_accepted(tmp_path: Path) -> None:
    assert licensectl.main(["keygen", "--dir", str(tmp_path / "keys")]) == 0
    line = (tmp_path / "keys" / "public_key.b64").read_text(encoding="utf-8")
    packaged = tmp_path / "public_keys.json"
    packaged.write_text(json.dumps({"owner": line}), encoding="utf-8")

    key = load_trusted_keys(env={}, packaged=packaged)["owner"]

    assert len(key) == 32
    assert b64e(key) == line.strip()


def test_junk_is_still_refused(tmp_path: Path) -> None:
    packaged = tmp_path / "public_keys.json"
    packaged.write_text(json.dumps({"owner": "not a key!"}), encoding="utf-8")

    with pytest.raises(LicenseError):
        load_trusted_keys(env={}, packaged=packaged)
