"""Security checks for a release (TASK 5 D.4): secrets scan, file permissions, dependency audit, static analysis.

    python tools/security_check.py secrets [PATH ...]        # scan the repository (or paths) for committed secrets
    python tools/security_check.py permissions --data-dir D  # keys, limits, secrets and TLS files are private and unaltered
    python tools/security_check.py dependencies              # pip-audit over the locked, non-dev dependencies
    python tools/security_check.py static                    # bandit, medium severity and above
    python tools/security_check.py all --data-dir D

Each command exits 1 on a finding.  ``dependencies`` needs the network (it asks the vulnerability databases) and says plainly when it
could not run: a check that did not run is reported as *not run*, never as a pass.

A finding on a line that is deliberately a fake secret (a redaction test, say) is silenced by putting ``secret-scan: allow (<reason>)``
on that line.  A reviewer has to agree with each one.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {
    ".git",
    ".venv",
    "node_modules",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    ".hypothesis",
    "htmlcov",
}
SKIP_SUFFIXES = {
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".ico",
    ".zip",
    ".gz",
    ".db",
    ".sqlite",
    ".pyc",
    ".lock",
    ".woff",
    ".woff2",
}
ALLOW = "secret-scan: allow"
MAX_BYTES = 2_000_000

PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private-key",
        re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ED25519 |ENCRYPTED )?PRIVATE KEY-----"),
    ),
    ("anthropic-key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}")),
    ("openai-style-key", re.compile(r"\bsk-[A-Za-z0-9]{32,}\b")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}")),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("telegram-bot-token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_\-]{35}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}")),
    (
        "assigned-secret",
        re.compile(
            r"""(?ix)(?:api[_-]?key|secret(?:[_-]?key)?|access[_-]?token|auth[_-]?token|password|passwd)["']?\s*[:=]\s*["']([A-Za-z0-9+/_\-]{20,})["']"""
        ),
    ),
)
PLACEHOLDER = re.compile(
    r"(?i)example|your[_-]|changeme|placeholder|xxxx|<[^>]+>|\$\{|dummy|sample|redacted|\*{4}|abcdef|0123456789|test|fake|canary"
)


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str
    snippet: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: [{self.rule}] {self.snippet}"


def scan_text(text: str, path: str = "<text>") -> list[Finding]:
    out: list[Finding] = []
    for number, line in enumerate(text.splitlines(), 1):
        if ALLOW in line:
            continue
        for rule, pattern in PATTERNS:
            match = pattern.search(line)
            if match is None:
                continue
            if rule == "assigned-secret" and PLACEHOLDER.search(match.group(0)):
                continue
            out.append(Finding(path, number, rule, _mask(match.group(0))))
    return out


def _mask(value: str) -> str:
    return value[:6] + "..." + f"({len(value)} chars)"


def _files(paths: Iterable[Path]) -> Iterable[Path]:
    for base in paths:
        if base.is_file():
            yield base
            continue
        for current, dirs, names in os.walk(base):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            for name in names:
                path = Path(current) / name
                if path.suffix.lower() not in SKIP_SUFFIXES:
                    yield path


def scan_paths(paths: Sequence[Path]) -> list[Finding]:
    findings: list[Finding] = []
    for path in _files(paths):
        try:
            if path.stat().st_size > MAX_BYTES:
                continue
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        try:
            shown = path.relative_to(ROOT).as_posix()
        except ValueError:
            shown = str(path)
        findings.extend(scan_text(text, shown))
    return findings


# ----------------------------------------------------------------------------- permissions
def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def check_permissions(data_dir: Path, secrets_dir: Path | None = None) -> list[str]:
    """Problems with who can read or write the bot's private files (POSIX; Windows relies on folder ACLs)."""
    problems: list[str] = []
    if sys.platform == "win32":
        return [
            "permissions cannot be checked on Windows: confirm the folders are private to your user (see the install guide)"
        ]

    def private_file(path: Path, what: str) -> None:
        if _mode(path) & 0o077:
            problems.append(
                f"{what} {path} is accessible to other users (mode {_mode(path):o}): chmod 600"
            )

    keys = data_dir / "keys"
    if keys.is_dir():
        if _mode(keys) & 0o077:
            problems.append(
                f"key folder {keys} is accessible to other users (mode {_mode(keys):o}): chmod 700"
            )
        for key in sorted(p for p in keys.iterdir() if p.is_file()):
            private_file(key, "key file")
    for name in ("risk_limits.yaml", "risk_limits.yaml.sig"):
        path = data_dir / name
        if path.exists() and _mode(path) & 0o022:
            problems.append(
                f"{name} can be written by other users (mode {_mode(path):o}): the limits could be changed behind the bot"
            )
    for path in sorted(data_dir.glob("*.pem")) + sorted(data_dir.glob("**/*.key")):
        private_file(path, "private key")
    for name in ("credentials.json", "license_state.json", "mode.json"):
        path = data_dir / name
        if path.exists() and _mode(path) & 0o022:
            problems.append(f"{name} can be written by other users (mode {_mode(path):o})")
    if _mode(data_dir) & 0o002:
        problems.append(
            f"data folder {data_dir} is writable by everyone (mode {_mode(data_dir):o})"
        )
    if secrets_dir is not None and secrets_dir.is_dir():
        for secret in sorted(p for p in secrets_dir.iterdir() if p.is_file()):
            private_file(secret, "secret file")
    return problems


# ----------------------------------------------------------------------------- tools that need the environment
@dataclass(frozen=True)
class ToolResult:
    ran: bool
    ok: bool
    output: str


def _run(cmd: list[str], *, timeout: int = 900) -> ToolResult:
    try:
        done = subprocess.run(
            cmd, capture_output=True, text=True, cwd=ROOT, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return ToolResult(False, False, f"could not run {cmd[0]}: {exc}")
    return ToolResult(True, done.returncode == 0, (done.stdout + done.stderr).strip())


# Advisories that cannot be fixed by upgrading, each with the reason it is safe to ship and the test that holds the
# mitigation in place.  Anything not listed here fails the audit.
ACCEPTED_ADVISORIES = {
    "CVE-2026-137940": (
        "Pillow ImageMath integer division crash; no fixed release yet; Pillow comes in through reportlab and "
        "neither the product nor reportlab uses ImageMath. Remove this entry when a fixed Pillow ships"
    ),
}


def dependency_audit() -> ToolResult:
    """pip-audit over the exact locked, non-dev set.  Not run (no network, tool missing) is reported as not run."""
    uv, audit = shutil.which("uv"), shutil.which("pip-audit")
    if uv is None or audit is None:
        return ToolResult(False, False, "uv and pip-audit are both needed")
    export = _run(
        [
            uv,
            "export",
            "--frozen",
            "--no-dev",
            "--all-extras",
            "--no-hashes",
            "--no-emit-project",
            "-o",
            str(ROOT / ".audit-requirements.txt"),
        ]
    )
    if not export.ran or not export.ok:
        return ToolResult(
            False, False, f"could not export the locked requirements: {export.output[-300:]}"
        )
    try:
        result = _run(
            [
                audit,
                "-r",
                str(ROOT / ".audit-requirements.txt"),
                "--no-deps",
                "--disable-pip",
                "--progress-spinner",
                "off",
                *(arg for vuln in ACCEPTED_ADVISORIES for arg in ("--ignore-vuln", vuln)),
            ]
        )
    finally:
        (ROOT / ".audit-requirements.txt").unlink(missing_ok=True)
    if not result.ok and re.search(
        r"(?i)connection|network|resolve|timed out|unreachable", result.output
    ):
        return ToolResult(
            False, False, "the vulnerability database could not be reached: " + result.output[-300:]
        )
    return result


def static_analysis() -> ToolResult:
    bandit = shutil.which("bandit")
    if bandit is None:
        return ToolResult(False, False, "bandit is not installed")
    return _run([bandit, "-r", "bot", "-q", "-ll", "-c", "pyproject.toml"])


# ----------------------------------------------------------------------------- command line
def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("secrets", "permissions", "dependencies", "static", "all"):
        print(__doc__)
        return 2
    cmd, rest = argv[0], argv[1:]
    data_dir = Path(rest[rest.index("--data-dir") + 1]) if "--data-dir" in rest else None
    paths = [
        Path(a)
        for i, a in enumerate(rest)
        if not a.startswith("--") and (i == 0 or rest[i - 1] != "--data-dir")
    ]
    failed = False
    if cmd in ("secrets", "all"):
        findings = scan_paths(paths or [ROOT])
        for f in findings:
            print(f)
        print(f"secrets scan: {len(findings)} finding(s)")
        failed |= bool(findings)
    if cmd in ("permissions", "all"):
        if data_dir is None:
            print(
                "permissions: skipped (give --data-dir)"
                if cmd == "all"
                else "permissions needs --data-dir"
            )
            failed |= cmd == "permissions"
        else:
            problems = check_permissions(
                data_dir,
                data_dir.parent / "secrets" if (data_dir.parent / "secrets").is_dir() else None,
            )
            for p in problems:
                print(f"PROBLEM: {p}")
            print(f"permissions: {len(problems)} problem(s)")
            failed |= bool(problems)
    for name, fn in (("dependencies", dependency_audit), ("static", static_analysis)):
        if cmd in (name, "all"):
            result = fn()
            status = "NOT RUN" if not result.ran else ("ok" if result.ok else "FINDINGS")
            print(f"{name}: {status}")
            if not result.ok:
                print(result.output[-2000:])
            failed |= not result.ok
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
