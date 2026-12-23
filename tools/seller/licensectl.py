"""Seller command line: issue, renew, transfer, revoke and inspect licenses.

    python -m tools.seller.licensectl keygen --dir ./seller-keys
    python -m tools.seller.licensectl issue --key ./seller-keys/seller.pem --customer acme --tier pro \
        --days 365 --machine <fingerprint from the customer> --jurisdictions IN,US --out acme.license
    python -m tools.seller.licensectl renew --key ... --license acme.license --days 365 --out acme-2.license
    python -m tools.seller.licensectl transfer --key ... --license acme.license --machine <new fingerprint> --out acme-3.license
    python -m tools.seller.licensectl revoke --key ... --license-id <id> --list revocations.txt
    python -m tools.seller.licensectl show acme.license --pub seller-keys/public_key.b64

Every issued license is appended to ``issued.jsonl`` (an audit log kept by the seller).  Keep the private key offline.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import secrets
import sys
from datetime import UTC, datetime
from pathlib import Path

from bot.licensing.codec import b64d, b64e, verify_license
from bot.licensing.models import Branding, LicenseClaims, Tier
from tools.seller import signing as sg

LOG_NAME = "issued.jsonl"


def _log(log: Path, event: str, claims: LicenseClaims) -> None:
    entry = {
        "at": datetime.now(UTC).isoformat(),
        "event": event,
        "license_id": claims.license_id,
        "customer": claims.customer_id,
        "tier": claims.tier.value,
        "expires": claims.expires_at.isoformat(),
        "machines": list(claims.machine_ids),
    }
    with log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")


def _new_id(customer: str) -> str:
    return f"{customer[:20]}-{secrets.token_hex(4)}"


def _read_license(path: Path, pub: Path | None, pair: sg.KeyPair | None) -> LicenseClaims:
    keys = {pair.kid: pair.public} if pair else {}
    if pub is not None:
        raw = b64d(pub.read_text().strip())
        keys[hashlib.sha256(raw).hexdigest()[:8]] = raw
    return verify_license(path.read_text(), keys)


def cmd_keygen(ns: argparse.Namespace) -> int:
    out = Path(ns.dir)
    out.mkdir(parents=True, exist_ok=True)
    pair = sg.generate_keypair()
    sg.save_private_key(pair, out / "seller.pem")
    (out / "public_key.b64").write_text(b64e(pair.public) + "\n")
    print(
        f"key id {pair.kid}; public key written to {out / 'public_key.b64'}; PRIVATE key in {out / 'seller.pem'} (keep offline)"
    )
    return 0


def cmd_issue(ns: argparse.Namespace) -> int:
    pair = sg.load_private_key(Path(ns.key))
    lid = ns.license_id or _new_id(ns.customer)
    claims = sg.build_claims(
        license_id=lid,
        customer_id=ns.customer,
        tier=Tier(ns.tier),
        days=ns.days,
        adapters=ns.adapters.split(",") if ns.adapters else None,
        machine_ids=[ns.machine] if ns.machine else [],
        jurisdictions=ns.jurisdictions.split(",") if ns.jurisdictions else [],
        branding=Branding(product_name=ns.brand) if ns.brand else None,
        live_autonomy=ns.live_autonomy,
    )
    if ns.live_autonomy:
        print(
            "warning: this license lets the AI desk send real-money trades without asking about each "
            "one: give it only to yourself",
            file=sys.stderr,
        )
    if not ns.machine:
        print("warning: no --machine given: the license is NOT bound to a machine", file=sys.stderr)
    Path(ns.out).write_text(sg.sign_license(claims, pair) + "\n")
    _log(Path(ns.log), "issue", claims)
    print(f"issued {lid} ({claims.tier.value}) to {ns.out}")
    return 0


def cmd_renew(ns: argparse.Namespace) -> int:
    pair = sg.load_private_key(Path(ns.key))
    old = _read_license(Path(ns.license), None, pair)
    claims = sg.renew_claims(old, new_license_id=_new_id(old.customer_id), days=ns.days)
    Path(ns.out).write_text(sg.sign_license(claims, pair) + "\n")
    _log(Path(ns.log), "renew", claims)
    print(f"renewed as {claims.license_id}, expires {claims.expires_at.date()}")
    return 0


def cmd_transfer(ns: argparse.Namespace) -> int:
    pair = sg.load_private_key(Path(ns.key))
    old = _read_license(Path(ns.license), None, pair)
    claims = sg.transfer_claims(old, new_license_id=_new_id(old.customer_id), machine_id=ns.machine)
    Path(ns.out).write_text(sg.sign_license(claims, pair) + "\n")
    revocations = Path(ns.list)
    revocations.write_text(
        sg.revoke(revocations.read_text() if revocations.exists() else None, [old.license_id], pair)
        + "\n"
    )
    _log(Path(ns.log), "transfer", claims)
    print(
        f"transferred: {claims.license_id} issued, {old.license_id} revoked ({claims.transfers_used}/{claims.transfers_allowed} transfers used)"
    )
    return 0


def cmd_revoke(ns: argparse.Namespace) -> int:
    pair = sg.load_private_key(Path(ns.key))
    path = Path(ns.list)
    path.write_text(
        sg.revoke(path.read_text() if path.exists() else None, [ns.license_id], pair) + "\n"
    )
    print(
        f"revocation list updated: {path} (send it to customers; they import it with `bot license import-revocations`)"
    )
    return 0


def cmd_show(ns: argparse.Namespace) -> int:
    claims = _read_license(Path(ns.license), Path(ns.pub) if ns.pub else None, None)
    print(claims.model_dump_json(indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp: argparse.ArgumentParser, *, key: bool = True) -> None:
        if key:
            sp.add_argument("--key", required=True)
        sp.add_argument("--log", default=LOG_NAME)

    k = sub.add_parser("keygen")
    k.add_argument("--dir", required=True)
    k.set_defaults(fn=cmd_keygen)
    i = sub.add_parser("issue")
    common(i)
    for a in ("--customer", "--tier", "--out"):
        i.add_argument(a, required=True)
    i.add_argument("--days", type=int, required=True)
    for a in ("--machine", "--adapters", "--jurisdictions", "--brand", "--license-id"):
        i.add_argument(a)
    i.add_argument("--live-autonomy", action="store_true")
    i.set_defaults(fn=cmd_issue)
    r = sub.add_parser("renew")
    common(r)
    r.add_argument("--license", required=True)
    r.add_argument("--out", required=True)
    r.add_argument("--days", type=int, required=True)
    r.set_defaults(fn=cmd_renew)
    t = sub.add_parser("transfer")
    common(t)
    for a in ("--license", "--machine", "--out"):
        t.add_argument(a, required=True)
    t.add_argument("--list", default="revocations.txt")
    t.set_defaults(fn=cmd_transfer)
    v = sub.add_parser("revoke")
    common(v, key=True)
    v.add_argument("--license-id", required=True)
    v.add_argument("--list", default="revocations.txt")
    v.set_defaults(fn=cmd_revoke)
    s = sub.add_parser("show")
    s.add_argument("license")
    s.add_argument("--pub")
    s.set_defaults(fn=cmd_show)
    return p


def main(argv: list[str] | None = None) -> int:
    ns = build_parser().parse_args(argv)
    return int(ns.fn(ns))


if __name__ == "__main__":
    raise SystemExit(main())
