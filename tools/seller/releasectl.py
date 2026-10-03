"""Seller command line: sign a release manifest that customers' bots verify before they stage an update.

    python -m tools.seller.releasectl sign --key ./seller-keys/seller.pem --version 1.1.0 \
        --base-url https://downloads.example.com/1.1.0 --changelog CHANGELOG-1.1.0.md \
        --artifact dist/trading_bot-1.1.0-py3-none-any.whl --image registry.example.com/trading-bot@sha256:<digest> \
        --out release-1.1.0.manifest
    python -m tools.seller.releasectl show release-1.1.0.manifest --pub seller-keys/public_key.b64

The manifest lists each artifact with its SHA-256 and size, so a tampered or truncated download is refused at staging.  Sign with the
same key as licenses (the bot trusts one set of seller keys); the release signature uses its own domain tag, so a release can never be
replayed as a license.  Keep the private key offline.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from datetime import UTC, datetime
from pathlib import Path

from bot.licensing.codec import RELEASE_PREFIX, b64d, verify_signed_payload
from bot.updates import UpdateError, parse_release
from tools.seller import signing as sg


def build_manifest(
    *,
    version: str,
    base_url: str,
    artifacts: list[Path],
    changelog: str,
    image: str | None,
    min_from: str | None,
    released_at: datetime | None = None,
) -> dict[str, object]:
    manifest: dict[str, object] = {
        "version": version,
        "released_at": (released_at or datetime.now(UTC)).isoformat(),
        "changelog": changelog,
        "artifacts": [
            {
                "name": path.name,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "size": path.stat().st_size,
                "url": f"{base_url.rstrip('/')}/{path.name}",
            }
            for path in artifacts
        ],
    }
    if image:
        manifest["image"] = image
    if min_from:
        manifest["min_from"] = min_from
    return manifest


def cmd_sign(ns: argparse.Namespace) -> int:
    pair = sg.load_private_key(Path(ns.key))
    changelog = Path(ns.changelog).read_text(encoding="utf-8") if ns.changelog else ""
    manifest = build_manifest(
        version=ns.version,
        base_url=ns.base_url,
        artifacts=[Path(a) for a in ns.artifact],
        changelog=changelog,
        image=ns.image,
        min_from=ns.min_from,
    )
    text = sg.sign_release(manifest, pair)
    try:  # never hand out a manifest the bot would refuse
        release = parse_release(text, {pair.kid: pair.public})
    except UpdateError as exc:
        print(f"refusing to write a manifest the bot would reject: {exc}", file=sys.stderr)
        return 1
    Path(ns.out).write_text(text + "\n", encoding="utf-8")
    print(
        f"signed {release.version} with key {pair.kid}: {len(release.artifacts)} artifact(s) -> {ns.out}"
    )
    return 0


def cmd_show(ns: argparse.Namespace) -> int:
    raw = b64d(Path(ns.pub).read_text().strip())
    kid = hashlib.sha256(raw).hexdigest()[:8]
    text = Path(ns.manifest).read_text(encoding="utf-8").strip()
    try:
        verify_signed_payload(text, RELEASE_PREFIX, {kid: raw})
        release = parse_release(text, {kid: raw})
    except Exception as exc:
        print(f"NOT VALID: {exc}", file=sys.stderr)
        return 1
    print(f"valid: version {release.version}, released {release.released_at}")
    for a in release.artifacts:
        print(f"  {a.name}  {a.size} bytes  sha256 {a.sha256}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="releasectl", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sign = sub.add_parser("sign", help="build and sign a release manifest")
    sign.add_argument("--key", required=True)
    sign.add_argument("--version", required=True)
    sign.add_argument(
        "--base-url", required=True, help="https:// folder the artifacts are served from"
    )
    sign.add_argument(
        "--artifact", action="append", default=[], help="file to include (repeatable)"
    )
    sign.add_argument("--image", help="container image pinned by digest")
    sign.add_argument("--changelog", help="markdown file shown to the customer before they update")
    sign.add_argument("--min-from", help="oldest version this release may be installed over")
    sign.add_argument("--out", required=True)
    sign.set_defaults(fn=cmd_sign)
    show = sub.add_parser("show", help="verify and print a manifest")
    show.add_argument("manifest")
    show.add_argument("--pub", required=True)
    show.set_defaults(fn=cmd_show)
    return parser


def main(argv: list[str] | None = None) -> int:
    ns = build_parser().parse_args(argv)
    return int(ns.fn(ns))


if __name__ == "__main__":
    raise SystemExit(main())
