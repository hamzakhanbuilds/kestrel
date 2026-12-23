"""The dashboard's own certificate is replaced before it runs out."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509

from bot.interfaces import tls


def test_a_good_certificate_is_kept_and_an_ending_or_damaged_one_is_replaced(
    tmp_path: Path,
) -> None:
    cert, key = tls.ensure_self_signed_certificate(tmp_path)
    first = cert.read_bytes()
    assert tls.ensure_self_signed_certificate(tmp_path)[0].read_bytes() == first
    cert.write_text("damaged")
    tls.ensure_self_signed_certificate(tmp_path)
    renewed = x509.load_pem_x509_certificate(cert.read_bytes())
    assert renewed.not_valid_after_utc > datetime.now(UTC) + timedelta(days=360) and key.exists()


class _Later(datetime):
    @classmethod
    def now(cls, tz=None):  # type: ignore[no-untyped-def]
        return datetime.now(tz) + timedelta(days=340)


def test_under_thirty_days_left_means_a_new_one(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    cert, _ = tls.ensure_self_signed_certificate(tmp_path)
    first = cert.read_bytes()
    monkeypatch.setattr(tls, "datetime", _Later)
    tls.ensure_self_signed_certificate(tmp_path)
    assert cert.read_bytes() != first
