"""Start a built Kestrel app and check what a person would use: ``python smoke.py path/to/kestrel[.exe]``.

Uses a throwaway home folder: PAPER mode, a throwaway account, no browser.
"""

from __future__ import annotations

import base64
import hmac
import json
import os
import ssl
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

DASHBOARD = "https://127.0.0.1:8443/"
MONITOR = "http://127.0.0.1:8791/"


def get(url: str) -> int:
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE  # the app's own self-signed certificate, on loopback
    try:
        with urllib.request.urlopen(url, context=context, timeout=5) as reply:
            return reply.status
    except urllib.error.HTTPError as exc:
        return exc.code


def refused_without_signing_in() -> None:
    """Switching the desk on and arming live must be refused to anyone who is not signed in."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    for path, body in (("api/hamza/on", b"{}"), ("api/hamza/arm", b'{"code": "000000"}')):
        request = urllib.request.Request(
            DASHBOARD + path, data=body, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(request, context=context, timeout=10) as reply:
                status = reply.status
        except urllib.error.HTTPError as exc:
            status = exc.code
        if status not in (401, 403):
            raise SystemExit(f"FAILED: {path} answered {status} to a stranger")
        print(f"ok: {path} refused ({status})")


def post(path: str, body: dict[str, str]) -> dict[str, str]:
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    request = urllib.request.Request(
        DASHBOARD + path,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, context=context, timeout=60) as reply:
            return json.loads(reply.read())
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"FAILED: {path} answered {exc.code}: {exc.read()[:500]!r}") from None


def one_time_code(secret: str) -> str:
    """What the authenticator app would show now (RFC 6238)."""
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    digest = hmac.new(key, struct.pack(">Q", int(time.time()) // 30), "sha1").digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{number % 1_000_000:06d}"


def create_the_account() -> None:
    """The first run as a person does it in the window: name, password, authenticator code."""
    made = post("api/signup", {"user": "smoke", "password": "smoke-test-password-1"})
    if not made["qr"].startswith("data:image/svg+xml"):
        raise SystemExit("FAILED: no code to scan")
    post("api/signup/confirm", {"user": "smoke", "code": one_time_code(made["secret"])})
    print("ok: first-run account created")


def window_shows_the_desk(home: Path) -> None:
    """Windows: the app's Edge window accepts the bot's own certificate and shows the page."""
    from bot.desktop import _edge, window_command

    edge = _edge()
    if edge is None:
        raise SystemExit("FAILED: no Microsoft Edge")
    cert = home / "data" / "tls" / "dashboard.crt"
    command = window_command(edge, DASHBOARD + "hamza", cert, home / "window-test")
    command = [a for a in command if not a.startswith("--app=")]
    command += ["--headless=new", "--dump-dom", DASHBOARD + "hamza"]
    page = subprocess.run(command, capture_output=True, timeout=120, check=False).stdout
    if b"data-desk" not in page:
        raise SystemExit(f"FAILED: Edge did not show the desk: {page[:500]!r}")
    print("ok: the Edge window shows the desk")


def wait_for(url: str, process: subprocess.Popen[bytes], log: Path, seconds: int = 120) -> None:
    for _ in range(seconds):
        if process.poll() is not None:
            break
        try:
            if get(url) == 200:
                print(f"ok: {url}")
                return
        except OSError:
            pass
        time.sleep(1)
    raise SystemExit(f"FAILED: {url} never answered\n{log.read_text(errors='replace')[-5000:]}")


def main() -> None:
    app = str(Path(sys.argv[1]).resolve())
    home = Path(tempfile.mkdtemp(prefix="kestrel-smoke-"))
    env = {**os.environ, "KESTREL_HOME": str(home), "KESTREL_NO_BROWSER": "1"}

    def run(*args: str) -> str:
        done = subprocess.run([app, *args], env=env, capture_output=True, text=True, timeout=120)
        if done.returncode != 0:
            raise SystemExit(f"FAILED: {args}: {done.stdout}{done.stderr}")
        print(f"ok: {' '.join(args)}")
        return done.stdout

    run("version")
    log = home / "bot.log"
    with log.open("wb") as out:
        bot = subprocess.Popen([app], env=env, stdout=out, stderr=subprocess.STDOUT)
        try:
            wait_for(DASHBOARD, bot, log)
            refused_without_signing_in()
            create_the_account()
            if sys.platform == "win32":
                window_shows_the_desk(home)
            if "paper" not in run("status").lower():
                raise SystemExit("FAILED: a fresh install must be in PAPER mode")
            run("freeze")  # the kill switch, through the local control channel
            if "OFF" not in run("share", "status"):
                raise SystemExit("FAILED: sharing must be off until a tester agrees")
        finally:
            bot.kill()
            bot.wait()

    live = subprocess.run(  # a tester who switches to live without a license must not trade
        [app], env={**env, "BOT__MODE": "live"}, capture_output=True, text=True, timeout=120,
        check=False,
    )  # fmt: skip
    if live.returncode == 0 or "LIVE needs a valid license" not in live.stdout + live.stderr:
        raise SystemExit(f"FAILED: live without a license: {live.stdout}{live.stderr}")
    print("ok: live without a license is refused")

    monitor_dir = str(home / "monitor")
    invite = run(
        "monitor", "--data-dir", monitor_dir, "invite", "ci", "--url", "https://pc.example.ts.net"
    )
    if "Invite for ci" not in invite:
        raise SystemExit(f"FAILED: no invite: {invite}")
    log = home / "monitor.log"
    with log.open("wb") as out:
        monitor = subprocess.Popen(
            [app, "monitor", "--data-dir", monitor_dir, "run"],
            env=env,
            stdout=out,
            stderr=subprocess.STDOUT,
        )
        try:
            wait_for(MONITOR, monitor, log)
        finally:
            monitor.kill()
            monitor.wait()
    print("smoke test passed")


if __name__ == "__main__":
    main()
