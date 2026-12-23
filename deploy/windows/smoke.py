"""Start a built Kestrel app and check what a person would use: ``python smoke.py path/to/kestrel[.exe]``.

Uses a throwaway home folder: PAPER mode, a placeholder sign-in so nothing is asked, no browser.
"""

from __future__ import annotations

import json
import os
import ssl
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
    (home / "data").mkdir()
    (home / "data" / "auth.json").write_text(json.dumps({"users": {"smoke": {}}}), encoding="utf-8")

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
            if "paper" not in run("status").lower():
                raise SystemExit("FAILED: a fresh install must be in PAPER mode")
            run("freeze")  # the kill switch, through the local control channel
            if "OFF" not in run("share", "status"):
                raise SystemExit("FAILED: sharing must be off until a tester agrees")
        finally:
            bot.kill()
            bot.wait()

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
