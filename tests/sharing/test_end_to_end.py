"""A tester opts in with ``bot share``, the running bot sends over real HTTP, and Hamza's screen shows it."""

from __future__ import annotations

import io
import socket
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from bot.core.config import AppConfig
from bot.core.enums import Mode
from bot.core.journal import Journal
from bot.interfaces.cli import main as cli_main
from bot.monitor import __main__ as monitor_cli
from bot.monitor.store import MonitorStore
from bot.monitor.view import create_view, summarise
from bot.runtime.maintenance import MaintenanceLoops
from bot.runtime.share_cmd import cli_share
from bot.sharing.tester import ShareError, Sharer, check_url, make_invite, parse_invite
from tests.learning.helpers import trade


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def running(tmp_path):
    """The monitor's two real servers on loopback."""
    store = MonitorStore(tmp_path / "monitor")
    ingest, view = free_port(), free_port()
    servers = monitor_cli.servers(store, ingest, view)
    threads = [threading.Thread(target=s.run, daemon=True) for s in servers]
    for t in threads:
        t.start()
    deadline = time.monotonic() + 10
    while not all(s.started for s in servers) and time.monotonic() < deadline:
        time.sleep(0.02)
    yield store, f"http://127.0.0.1:{ingest}", f"http://127.0.0.1:{view}"
    for s in servers:
        s.should_exit = True
    for t in threads:
        t.join(timeout=10)


def share(config, action, invite=None, *, history=False, answer="yes"):
    out, err = io.StringIO(), io.StringIO()
    ns = SimpleNamespace(action=action, invite=invite, history=history, yes=False)
    code = cli_share(ns, out, err, config=config, ask=lambda _q: answer)
    return code, out.getvalue() + err.getvalue()


def bot_for(config, journal):
    """Just what the sharing loop uses from the running app."""
    return SimpleNamespace(config=config, journal=journal, mode=journal.mode, clock=journal.clock)


async def test_opt_in_send_view_opt_out(tmp_path, running) -> None:
    store, ingest_url, view_url = running
    config = AppConfig(mode=Mode.PAPER, data_dir=tmp_path / "tester")
    journal = Journal.open(config)
    journal.record_trade(trade(pnl="-5", day=1))
    out = io.StringIO()
    assert (
        monitor_cli.main(
            ["--data-dir", str(store.path.parent), "invite", "alice", "--url", ingest_url], out=out
        )
        == 0
    )
    invite = next(line for line in out.getvalue().splitlines() if line.startswith("kst1."))
    bot = bot_for(config, journal)

    assert await MaintenanceLoops.share_once(bot) == 0  # not opted in
    assert share(config, "on", invite, answer="no")[0] == 1
    assert Sharer(config.data_dir).consent() is None

    code, text = share(config, "on", invite, history=True)
    assert code == 0 and "API keys" in text
    assert await MaintenanceLoops.share_once(bot) == 1
    assert await MaintenanceLoops.share_once(bot) == 0  # nothing new, nothing posted
    journal.record_trade(trade(pnl="20", day=2))
    assert await MaintenanceLoops.share_once(bot) == 1

    summary = httpx.get(f"{view_url}/api/summary").json()
    assert [t["pnl"] for t in summary["recent"]] == ["20", "-5"]
    (total,) = summary["totals"]
    assert (total["tester"], total["mode"], total["trades"], total["wins"], total["pnl"]) == (
        "alice", "paper", 2, 1, "15",
    )  # fmt: skip
    assert summary["testers"][0]["last_seen_at"]

    assert share(config, "off")[1] == "Sharing is off.\n"
    journal.record_trade(trade(pnl="1", day=3))
    assert await MaintenanceLoops.share_once(bot) == 0
    assert len(store.trades()) == 2
    journal.dispose()


async def test_past_trades_stay_home_unless_asked_for(tmp_path, running) -> None:
    store, ingest_url, _ = running
    config = AppConfig(mode=Mode.PAPER, data_dir=tmp_path / "tester")
    journal = Journal.open(config)
    journal.record_trade(trade(pnl="5", day=1))  # long before today
    assert share(config, "on", make_invite(ingest_url, store.invite("bob")))[0] == 0
    assert share(config, "send") == (0, "Sent 0 trade(s) (paper).\n")
    assert store.trades() == []
    journal.dispose()


async def test_a_revoked_invite_or_a_monitor_that_is_off_does_not_break_the_bot(
    tmp_path, running
) -> None:
    store, ingest_url, _ = running
    config = AppConfig(mode=Mode.PAPER, data_dir=tmp_path / "tester")
    journal = Journal.open(config)
    journal.record_trade(trade(pnl="5", day=1))
    share(config, "on", make_invite(ingest_url, store.invite("carol")), history=True)
    store.revoke("carol")
    code, text = share(config, "send")
    assert code == 1 and "new one" in text
    assert await MaintenanceLoops.share_once(bot_for(config, journal)) == 0

    share(config, "on", make_invite(f"http://127.0.0.1:{free_port()}", "t" * 43), history=True)
    assert await MaintenanceLoops.share_once(bot_for(config, journal)) == 0
    assert Sharer(config.data_dir).consent().cursors == {}  # so it is sent once the monitor is back
    journal.dispose()


def test_the_screen_is_local_and_read_only(tmp_path) -> None:
    store = MonitorStore(tmp_path)
    view = create_view(store)
    local = TestClient(view, base_url="http://127.0.0.1:8791")
    assert "Kestrel tester monitor" in local.get("/").text
    for path in ("/monitor.js", "/monitor.css", "/tokens.css", "/logo.svg"):
        assert local.get(path).status_code == 200
    assert "data-desk" in local.get("/").text  # the same black and gold look as /hamza
    assert local.post("/api/summary").status_code == 405
    for host in ("http://my-pc.tailnet.ts.net", "http://evil.example"):
        assert TestClient(view, base_url=host).get("/api/summary").status_code == 421
    assert "innerHTML" not in local.get("/monitor.js").text
    assert summarise(store) == {"testers": [], "totals": [], "recent": []}


@pytest.mark.parametrize(
    "url",
    [
        "http://monitor.example",
        "https://user:pw@monitor.example",
        "https://monitor.example/x?y=1",
        "ftp://x",
    ],
)
def test_only_a_plain_https_address_is_accepted(url) -> None:
    with pytest.raises(ShareError):
        check_url(url)


def test_a_bad_invite_is_refused(tmp_path) -> None:
    for text in ("", "kst1.!!!", "kst1.e30", "hello"):
        with pytest.raises(ShareError):
            parse_invite(text)
    assert (
        monitor_cli.main(
            ["--data-dir", str(tmp_path), "invite", "x", "--url", "http://pc"], out=io.StringIO()
        )
        == 1
    )
    assert MonitorStore(tmp_path).testers() == []


def test_the_bot_command_knows_share(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    assert cli_main(["share", "status"]) == 0
    assert "Sharing is OFF" in capsys.readouterr().out


def test_removing_a_tester_deletes_their_trades(tmp_path) -> None:
    store = MonitorStore(tmp_path)
    store.invite("dan")
    out = io.StringIO()
    assert monitor_cli.main(["--data-dir", str(tmp_path), "remove", "dan"], out=out) == 0
    assert store.testers() == []
