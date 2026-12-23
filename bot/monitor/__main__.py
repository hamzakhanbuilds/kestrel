"""``python -m bot.monitor``: invite testers and run the read-only monitor (macOS, Windows, Linux).

python -m bot.monitor invite NAME --url https://your-pc.your-tailnet.ts.net:10000
python -m bot.monitor run
python -m bot.monitor testers | revoke NAME | remove NAME
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

import uvicorn

from bot.monitor.ingest import create_ingest
from bot.monitor.store import MonitorStore
from bot.monitor.view import create_view
from bot.sharing.tester import ShareError, make_invite

__all__ = ["main"]

INGEST_PORT = 8790
VIEW_PORT = 8791
HOST = "127.0.0.1"  # not configurable: testers come in through the tunnel, the screen stays here


def servers(store: MonitorStore, ingest_port: int, view_port: int) -> list[uvicorn.Server]:
    return [
        uvicorn.Server(
            uvicorn.Config(app, host=HOST, port=port, log_level="warning", access_log=False)
        )
        for app, port in ((create_ingest(store), ingest_port), (create_view(store), view_port))
    ]


async def _serve(store: MonitorStore, ingest_port: int, view_port: int) -> None:
    await asyncio.gather(*(s.serve() for s in servers(store, ingest_port, view_port)))


def main(argv: Sequence[str] | None = None, *, out: TextIO | None = None) -> int:
    out = out or sys.stdout
    parser = argparse.ArgumentParser(prog="python -m bot.monitor", description=__doc__)
    parser.add_argument("--data-dir", default=str(Path.home() / ".kestrel-monitor"))
    sub = parser.add_subparsers(dest="command", required=True)
    invite = sub.add_parser("invite", help="add a tester and print their invite")
    invite.add_argument("name")
    invite.add_argument("--url", required=True, help="the public https address of your monitor")
    run = sub.add_parser("run", help="receive trades and show them")
    run.add_argument("--ingest-port", type=int, default=INGEST_PORT)
    run.add_argument("--view-port", type=int, default=VIEW_PORT)
    sub.add_parser("testers", help="who is invited and when they last sent")
    for name, text in (
        ("revoke", "stop accepting a tester"),
        ("remove", "delete a tester and their trades"),
    ):
        sub.add_parser(name, help=text).add_argument("name")
    ns = parser.parse_args(argv)
    store = MonitorStore(ns.data_dir)

    if ns.command == "invite":
        try:
            make_invite(ns.url, "x" * 43)  # check the address before changing anything
            code = make_invite(ns.url, store.invite(ns.name))
        except (ShareError, ValueError) as exc:
            out.write(f"error: {exc}\n")
            return 1
        out.write(
            f"Invite for {ns.name} (send it to them privately; it is shown only once):\n\n{code}\n\n"
            "They run:  bot share on\n"
        )
    elif ns.command == "run":
        out.write(
            f"Screen:    http://{HOST}:{ns.view_port}\n"
            f"Receiving: {HOST}:{ns.ingest_port}  (tailscale funnel --bg --https=10000 {ns.ingest_port})\n"
        )
        out.flush()
        asyncio.run(_serve(store, ns.ingest_port, ns.view_port))
    elif ns.command == "testers":
        for t in store.testers():
            state = "invited" if t["active"] else "revoked"
            out.write(f"{t['name']}: {state}, last sent {t['last_seen_at'] or 'never'}\n")
    else:
        done = (store.revoke if ns.command == "revoke" else store.remove)(ns.name)
        out.write(f"{ns.command}d {ns.name}\n" if done else f"no tester called {ns.name}\n")
        return 0 if done else 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
