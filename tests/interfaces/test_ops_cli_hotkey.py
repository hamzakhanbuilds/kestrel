"""The operation table, the local control socket, the CLI and the hotkey; plus the parity of all control surfaces."""

from __future__ import annotations

import asyncio
import io
import json
import os
import socket
import sys
import tempfile
from collections.abc import AsyncIterator
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from bot.core.enums import Mode
from bot.interfaces.auth import (
    AuthConfig,
    AuthService,
    CredentialStore,
    MemoryTotpSecrets,
    login_for,
)
from bot.interfaces.cli import COMMANDS, Cli, main, render
from bot.interfaces.control_socket import (
    ControlClient,
    ControlServer,
    _private_directory,
    peer_uid,
    socket_path,
)
from bot.interfaces.dashboard import create_dashboard
from bot.interfaces.hotkey import HotkeyKillSwitch, HotkeyUnavailableError, PynputBackend
from bot.interfaces.ops import OPS, PARITY, Caller, run_op
from bot.interfaces.service import RAMP_DISABLE_TEXT, ControlError, ControlPlane
from bot.risk.switch_state import KillSwitchState
from tests.interfaces.conftest import GOOD_CODE
from tests.oms.rig import ADAPTER, Rig

CALLER = Caller("alice", "cli")


# ------------------------------------------------------------------------- parity
def test_every_operation_exists_on_the_dashboard_the_cli_and_nowhere_else_unlisted(
    plane: ControlPlane, tmp_path: Path
) -> None:
    assert set(PARITY) == set(OPS), (
        "every operation needs a row in PARITY, and every row an operation"
    )
    auth = AuthService(CredentialStore(tmp_path), MemoryTotpSecrets(), config=AuthConfig())
    app = create_dashboard(plane, auth)
    routes = {
        (m, r.path)
        for r in app.routes
        for m in getattr(r, "methods", ()) or ()
        if r.path.startswith("/api")
    }  # type: ignore[attr-defined]
    for op, (route, cli_name) in PARITY.items():
        method, path = route.split(" ", 1)
        assert (method, path) in routes, f"{op}: dashboard route {route} is missing"
        assert cli_name in COMMANDS and COMMANDS[cli_name].op == op, (
            f"{op}: CLI command {cli_name} is missing"
        )
    assert {c.op for c in COMMANDS.values()} == set(OPS)
    writes = {n for n, o in OPS.items() if o.writes}
    assert {
        "freeze",
        "flatten",
        "rearm_kill_switch",
        "mode",
        "limits",
        "approve",
        "pause",
        "resume",
    } <= writes
    assert not ({"status", "pnl", "positions", "risk", "journal"} & writes)


def test_the_kill_switch_is_reachable_from_all_four_entry_points() -> None:
    # dashboard: /api/freeze + /api/flatten; CLI: freeze + flatten; Telegram: /freeze + /kill (tested in test_telegram_notify);
    # hotkey: HotkeyKillSwitch -> control socket "freeze".  All four end in ControlPlane.freeze / flatten.
    assert PARITY["freeze"][1] == "freeze" and PARITY["flatten"][1] == "flatten"
    assert OPS["freeze"].writes and OPS["flatten"].writes


# ------------------------------------------------------------------------- the operation table
async def test_operations_validate_their_arguments_and_use_the_callers_identity(
    plane: ControlPlane,
) -> None:
    with pytest.raises(ControlError, match="unknown operation"):
        await run_op(plane, "format_disk", {}, CALLER)
    with pytest.raises(ControlError, match="missing argument: strategy_id"):
        await run_op(plane, "pause", {}, CALLER)
    with pytest.raises(ControlError, match="must be text"):
        await run_op(plane, "pause", {"strategy_id": 5}, CALLER)
    with pytest.raises(ControlError, match="too long"):
        await run_op(plane, "pause", {"strategy_id": "x" * 600}, CALLER)
    with pytest.raises(ControlError, match="not a number"):
        await run_op(
            plane,
            "close_position",
            {"adapter": "a", "instrument_key": "k", "fraction": "abc"},
            CALLER,
        )
    with pytest.raises(ControlError, match="finite"):
        await run_op(plane, "add_alert", {"kind": "drawdown_pct", "threshold": "NaN"}, CALLER)
    with pytest.raises(ControlError, match="live or paper"):
        await run_op(plane, "mode", {"target": "shadow", "code": GOOD_CODE}, CALLER)
    with pytest.raises(ControlError, match="fmt"):
        await run_op(plane, "export", {"kind": "audit", "fmt": "xml"}, CALLER)
    assert await run_op(
        plane, "pause", {"strategy_id": "trend_following", "reason": "test"}, Caller("alice", "cli")
    ) == {"ok": True}
    audit = [
        e["payload"]
        for e in plane.journal_events(event_type="system", limit=50)
        if e["payload"].get("control") == "pause"
    ]
    assert audit[0]["by"] == "alice" and audit[0]["source"] == "cli"


async def test_read_operations_return_plain_json(rig: Rig, plane: ControlPlane) -> None:
    await rig.start()
    for name in (
        "status",
        "pnl",
        "positions",
        "risk",
        "strategies",
        "journal",
        "reconciliation",
        "alerts",
        "alert_rules",
        "report_daily",
        "report_weekly",
    ):
        json.dumps(await run_op(plane, name, {}, CALLER))
    status = await run_op(plane, "status", {}, CALLER)
    assert status["mode"] == "paper" and status["kill_switch"] == "armed"
    assert "Daily report" in (await run_op(plane, "report_daily", {}, CALLER))["text"]


# ------------------------------------------------------------------------- the control socket
@pytest.fixture
async def served(plane: ControlPlane) -> AsyncIterator[tuple[ControlServer, ControlClient, Path]]:
    folder = Path(tempfile.mkdtemp(prefix="bot"))  # unix socket paths must be short
    path = folder / "control.sock"
    server = ControlServer(plane, path)
    await server.start()
    yield server, ControlClient(path, timeout=20), path
    await server.stop()


async def call(
    client: ControlClient, op: str, args: dict[str, Any] | None = None, *, source: str = "cli"
) -> Any:
    return await asyncio.to_thread(client.call, op, args, source=source)


async def test_the_socket_is_private_and_serves_operations(
    served: tuple[ControlServer, ControlClient, Path], plane: ControlPlane
) -> None:
    _, client, path = served
    if sys.platform != "win32":  # Windows has no POSIX file modes
        assert path.stat().st_mode & 0o777 == 0o600
    assert (await call(client, "status"))["mode"] == "paper"
    await call(client, "pause", {"strategy_id": "trend_following"})
    assert plane.switchboard.is_paused("trend_following")
    audit = [
        e["payload"]
        for e in plane.journal_events(event_type="system", limit=50)
        if e["payload"].get("control") == "pause"
    ]
    assert audit[0]["source"] == "cli" and audit[0]["by"]  # the OS user's name


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Unix socket and user ids; Windows uses the token channel (tests/desktop)",
)
async def test_refusals_travel_as_errors_and_a_client_cannot_pose_as_another_source(
    served: tuple[ControlServer, ControlClient, Path],
) -> None:
    _, client, path = served
    with pytest.raises(ControlError, match="unknown strategy"):
        await call(client, "pause", {"strategy_id": "nope"})
    with pytest.raises(ControlError, match="2FA"):
        await call(client, "mode", {"target": "live", "code": "000000"})
    with pytest.raises(ControlError, match="malformed request"):
        await call(client, "status", source="dashboard")
    with pytest.raises(ControlError, match="unknown operation"):
        await asyncio.to_thread(client.call, "rm_rf")

    def raw(payload: bytes) -> dict[str, Any]:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(10)
            sock.connect(str(path))
            sock.sendall(payload)
            data = b""
            while not data.endswith(b"\n"):
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
            return json.loads(data)

    assert (await asyncio.to_thread(raw, b"not json\n"))["error"] == "malformed request"
    assert (await asyncio.to_thread(raw, b'{"op": ["x"], "args": {}}\n'))[
        "error"
    ] == "malformed request"
    assert (await asyncio.to_thread(raw, b'{"op": "status", "args": []}\n'))[
        "error"
    ] == "malformed request"
    big = json.dumps({"op": "status", "args": {"pad": "x" * 70_000}}).encode() + b"\n"
    assert not (await asyncio.to_thread(raw, big))["ok"]
    assert (await asyncio.to_thread(raw, b"\n"))["ok"] is False


async def test_a_code_typed_in_the_terminal_is_checked_against_the_kestrel_login(
    plane: ControlPlane, tmp_path: Path
) -> None:
    """The computer's user name and the Kestrel login differ on most machines; 2FA belongs to the login."""
    store = CredentialStore(tmp_path)
    store.save({"hamza": {"active": True}})
    folder = Path(tempfile.mkdtemp(prefix="bot"))
    server = ControlServer(plane, folder / "control.sock", login_for=partial(login_for, store))
    await server.start()
    client = ControlClient(folder / "control.sock", timeout=20)
    await call(client, "freeze", {"reason": "test"})
    await call(client, "rearm_kill_switch", {"code": GOOD_CODE})
    await server.stop()
    used = [
        e["payload"]["by"]
        for e in plane.journal_events(event_type="system", limit=50)
        if e["payload"].get("control") == "rearm_kill_switch"
    ]
    assert used == ["hamza"]


def test_only_a_single_kestrel_login_stands_in_for_the_computer_user(tmp_path: Path) -> None:
    store = CredentialStore(tmp_path)
    assert login_for(store, "mac") == "mac"  # nobody enrolled
    store.save({"hamza": {"active": True}, "half": {"active": False}})
    assert login_for(store, "mac") == "hamza"
    store.save({"hamza": {"active": True}, "sam": {"active": True}})
    assert login_for(store, "mac") == "mac" and login_for(store, "sam") == "sam"
    store.path.write_text("damaged")
    assert login_for(store, "mac") == "mac"


async def test_unavailable_features_are_flagged(
    served: tuple[ControlServer, ControlClient, Path],
) -> None:
    _, client, _ = served
    with pytest.raises(ControlError, match="not configured"):
        await call(client, "candidates")


async def test_a_stale_socket_file_is_replaced_and_stop_removes_it(plane: ControlPlane) -> None:
    folder = Path(tempfile.mkdtemp(prefix="bot"))
    path = folder / "control.sock"
    path.write_text("stale")
    server = ControlServer(plane, path)
    await server.start()
    assert (await call(ControlClient(path, timeout=20), "status"))["mode"] == "paper"
    await server.stop()
    assert not path.exists()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Unix socket and user ids; Windows uses the token channel (tests/desktop)",
)
def test_a_deep_data_directory_gets_a_short_private_socket_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    short = socket_path(tmp_path / "d")
    assert short == (tmp_path / "d").absolute() / "control.sock" or len(os.fsencode(short)) <= 100
    deep = tmp_path.joinpath(*["very-long-directory-name"] * 6)
    path = socket_path(deep)
    assert len(os.fsencode(path)) <= 100 and path.parent.name == f"bot-{os.getuid()}"
    assert (
        socket_path(deep) == path and socket_path(deep.parent) != path
    )  # stable per data directory, distinct between them


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Unix socket and user ids; Windows uses the token channel (tests/desktop)",
)
async def test_the_private_fallback_directory_is_created_closed_and_cannot_be_squatted(
    plane: ControlPlane, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(Path(tempfile.mkdtemp(prefix="bt"))))
    path = socket_path(tmp_path.joinpath(*["very-long-directory-name"] * 6))
    server = ControlServer(plane, path)
    await server.start()
    try:
        assert path.parent.stat().st_mode & 0o777 == 0o700
        assert (await call(ControlClient(path, timeout=20), "status"))["mode"] == "paper"
    finally:
        await server.stop()
    path.parent.chmod(0o755)  # someone loosened it: the next start closes it again
    await server.start()
    assert path.parent.stat().st_mode & 0o777 == 0o700
    await server.stop()
    monkeypatch.setattr("bot.interfaces.control_socket.os.getuid", lambda: 4242424)
    with pytest.raises(ControlError, match="not a directory owned by this user"):
        _private_directory(path.parent)


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Unix socket and user ids; Windows uses the token channel (tests/desktop)",
)
async def test_the_client_refuses_a_socket_another_user_owns(
    served: tuple[ControlServer, ControlClient, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, client, _ = served
    monkeypatch.setattr("bot.interfaces.control_socket.os.getuid", lambda: 4242424)
    with pytest.raises(ControlError, match="another user owns"):
        client.call("status")


def test_a_missing_socket_says_the_bot_is_not_running(tmp_path: Path) -> None:
    with pytest.raises(ControlError, match="not running"):
        ControlClient(tmp_path / "none.sock").call("status")


@pytest.mark.skipif(
    not (sys.platform.startswith("linux") or sys.platform == "darwin"),
    reason="peer credentials are platform specific",
)
def test_peer_uid_reports_this_process_user() -> None:
    a, b = socket.socketpair(socket.AF_UNIX)
    try:
        assert peer_uid(a) == os.getuid()
    finally:
        a.close()
        b.close()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Unix socket and user ids; Windows uses the token channel (tests/desktop)",
)
async def test_a_connection_from_another_user_is_refused(
    plane: ControlPlane, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = Path(tempfile.mkdtemp(prefix="bot"))
    monkeypatch.setattr("bot.interfaces.control_socket.peer_uid", lambda sock: os.getuid() + 1)
    server = ControlServer(plane, folder / "control.sock")
    await server.start()
    try:
        with pytest.raises(ControlError, match="not allowed"):
            await call(ControlClient(folder / "control.sock", timeout=20), "status")
    finally:
        await server.stop()


# ------------------------------------------------------------------------- the CLI over the real socket
class Terminal:
    def __init__(
        self,
        client: Any,
        *,
        answers: list[str] | None = None,
        interactive: bool = False,
        code: str = GOOD_CODE,
    ) -> None:
        self.out, self.err = io.StringIO(), io.StringIO()
        self.asked: list[str] = []
        queue = list(answers or [])

        def ask(prompt: str) -> str:
            self.asked.append(prompt)
            return queue.pop(0)

        self.cli = Cli(
            client,
            out=self.out,
            err=self.err,
            prompt_code=lambda: code,
            ask=ask,
            interactive=interactive,
        )

    async def run(self, *argv: str) -> int:
        return await asyncio.to_thread(self.cli.run, list(argv))


async def test_the_cli_drives_the_running_bot(
    rig: Rig, plane: ControlPlane, served: tuple[ControlServer, ControlClient, Path]
) -> None:
    _, client, _ = served
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    t = Terminal(client)
    assert (
        await t.run("status") == 0
        and "Mode: PAPER" in t.out.getvalue()
        and "trend_following" in t.out.getvalue()
    )
    assert await t.run("positions") == 0 and "XNAS:AAPL" in t.out.getvalue()
    assert await t.run("--json", "pnl") == 0 and '"currency": "USD"' in t.out.getvalue()
    assert await t.run("pause", "trend_following") == 0 and plane.switchboard.is_paused(
        "trend_following"
    )
    assert await t.run("pause", "nonexistent") == 1 and "unknown strategy" in t.err.getvalue()
    assert await t.run("freeze") == 0 and plane.kill.state is KillSwitchState.FROZEN
    assert (
        await t.run("flatten") == 1 and "pass --yes" in t.err.getvalue()
    )  # non-interactive: refuses to guess
    assert await t.run("flatten", "--yes") == 0 and rig.position() == 0
    audit = [
        e["payload"]
        for e in plane.journal_events(event_type="system", limit=100)
        if e["payload"].get("control") in ("freeze", "flatten")
    ]
    assert {a["source"] for a in audit} == {"cli"}


async def test_cli_needs_a_code_for_loosening_and_asks_for_it_in_a_terminal(
    plane: ControlPlane, served: tuple[ControlServer, ControlClient, Path]
) -> None:
    _, client, _ = served
    scripted = Terminal(client)
    assert await scripted.run("mode", "live") == 1 and "pass --code" in scripted.err.getvalue()
    assert (
        await scripted.run("mode", "live", "--code", "000000") == 1
        and "2FA" in scripted.err.getvalue()
    )
    assert plane.current_mode() is Mode.PAPER
    human = Terminal(client, interactive=True)
    assert await human.run("mode", "live") == 0 and plane.current_mode() is Mode.LIVE
    assert "switched from paper to live" in human.out.getvalue()
    plane.clock.advance(timedelta(seconds=31))  # type: ignore[attr-defined]
    await plane.freeze(by="alice", source="cli")
    assert await human.run("rearm") == 0 and plane.kill.state is KillSwitchState.ARMED


async def test_flatten_asks_for_the_word_in_a_terminal(
    rig: Rig, plane: ControlPlane, served: tuple[ControlServer, ControlClient, Path]
) -> None:
    _, client, _ = served
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    no = Terminal(client, answers=["nope"], interactive=True)
    assert await no.run("flatten") == 1 and rig.position() > 0 and "Cancelled" in no.err.getvalue()
    yes = Terminal(client, answers=["FLATTEN"], interactive=True)
    assert await yes.run("flatten") == 0 and rig.position() == 0


async def test_limits_ramp_and_overrides_through_the_cli(
    plane: ControlPlane, served: tuple[ControlServer, ControlClient, Path]
) -> None:
    _, client, _ = served
    t = Terminal(client, interactive=True)
    assert await t.run("limits", "--profile", "conservative", "--set", "max_open_positions=3") == 0
    assert plane.system.limits_source.current().customer.max_open_positions == 3
    assert await t.run("limits", "--set", "broken") == 1 and "NAME=VALUE" in t.err.getvalue()
    plane.clock.advance(timedelta(seconds=31))  # type: ignore[attr-defined]
    wrong = Terminal(client, answers=["ok"], interactive=True)
    assert await wrong.run("ramp-acknowledge") == 1 and not plane.system.ramp.disable_acknowledged
    right = Terminal(client, answers=[RAMP_DISABLE_TEXT], interactive=True)
    assert await right.run("ramp-acknowledge") == 0 and plane.system.ramp.disable_acknowledged
    non_tty = Terminal(client)
    assert (
        await non_tty.run("ramp-acknowledge", "--code", GOOD_CODE) == 1
        and "terminal" in non_tty.err.getvalue()
    )


async def test_export_writes_a_file_and_unconfigured_features_fail_cleanly(
    tmp_path: Path, plane: ControlPlane, served: tuple[ControlServer, ControlClient, Path]
) -> None:
    _, client, _ = served

    class Exporter:
        def kinds(self) -> list[str]:
            return ["audit"]

        def export(
            self, kind: str, fmt: str, *, since: object = None, until: object = None
        ) -> bytes:
            return b"a,b\n1,2\n"

    plane.exporter = Exporter()
    target = tmp_path / "out.csv"
    t = Terminal(client)
    assert (
        await t.run("export", "audit", "--out", str(target)) == 0
        and target.read_text() == "a,b\n1,2\n"
    )
    assert await t.run("export", "tax") == 1 and "unknown export" in t.err.getvalue()
    assert await t.run("candidates") == 1 and "not configured" in t.err.getvalue()


class FakeClient:
    def __init__(self, *replies: Any) -> None:
        self.replies, self.calls = list(replies), []

    def call(self, op: str, args: dict[str, Any] | None = None, *, source: str = "cli") -> Any:
        self.calls.append((op, args))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def test_plain_language_commands_ask_for_confirmation() -> None:
    client = FakeClient(
        {"text": "Confirm within 60 seconds: Pause trend_following", "confirm_token": "tok"},
        {"text": "Paused trend_following."},
    )
    t = Terminal(client, answers=["y"], interactive=True)
    assert t.cli.run(["do", "pause", "trend", "following"]) == 0
    assert client.calls[0] == ("command", {"text": "pause trend following"}) and client.calls[
        1
    ] == ("command_confirm", {"token": "tok"})
    assert "Paused trend_following." in t.out.getvalue()
    declined = FakeClient({"text": "Confirm", "confirm_token": "tok"})
    d = Terminal(declined, answers=["n"], interactive=True)
    assert d.cli.run(["do", "pause", "x"]) == 1 and len(declined.calls) == 1  # nothing confirmed
    ask = FakeClient({"answer": "You hold nothing."})
    assert Terminal(ask).cli.run(["ask", "what", "do", "I", "hold?"]) == 0 and ask.calls[0] == (
        "ask",
        {"question": "what do I hold?"},
    )


def test_exit_codes_and_usage_errors() -> None:
    assert Terminal(FakeClient({"ok": False})).cli.run(["rearm", "--code", "1"]) == 1
    assert Terminal(FakeClient({"passed": False, "text": "FAILED"})).cli.run(["preflight"]) == 1
    assert Terminal(FakeClient({"passed": True, "text": "PASSED"})).cli.run(["preflight"]) == 0
    assert Terminal(FakeClient(ControlError("boom"))).cli.run(["status"]) == 1
    assert Terminal(FakeClient()).cli.run(["no-such-command"]) == 2
    assert Terminal(FakeClient()).cli.run([]) == 2
    t = Terminal(FakeClient())
    assert t.cli.run(["version"]) == 0 and t.out.getvalue().strip()


def test_in_process_commands_report_a_missing_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "bot.runtime", None)  # makes the import fail
    t = Terminal(FakeClient())
    assert t.cli.run(["run"]) == 1 and "runtime is not available" in t.err.getvalue()


def test_rendering_covers_the_common_views() -> None:
    status = {
        "mode": "live", "trading_active": True, "kill_switch": "armed", "open_positions": 1, "license": "valid",
        "daily_halt": True, "weekly_halt": False, "drawdown_halt": False, "reconciliation": {"alpaca": "mismatch"},
        "strategies": [{"strategy_id": "t", "version": "1.0", "allocation_multiplier": "1", "paused": False, "paused_by": None, "breaker_paused": True}],
    }  # fmt: skip
    text = render("status", status)
    assert (
        "LIVE" in text
        and "BREAKERS TRIPPED: daily" in text
        and "RECONCILIATION" in text
        and "breaker" in text
    )
    assert render("positions", []) == "No open positions." and "NONE" in render(
        "positions",
        [
            {
                "adapter": "a",
                "instrument_key": "k",
                "quantity": "1",
                "avg_price": "2",
                "stop_price": None,
                "mark_price": None,
                "unrealized_pnl": None,
            }
        ],
    )
    assert render("candidates", []) == "No candidates." and render("alerts", []) == "No alerts."
    assert "1.0" in render(
        "strategies",
        [
            {
                "strategy_id": "t",
                "version": "1.0",
                "allocation_multiplier": None,
                "paused": False,
                "ramp": None,
            }
        ],
    )
    assert render(
        "journal", [{"seq": 1, "ts": "2026-01-01T00:00:00", "type": "system", "payload": {"a": 1}}]
    ).startswith("     1")
    assert json.loads(render("mode", {"x": 1})) == {"x": 1} and render("ask", "plain") == "plain"


def test_main_builds_a_client_from_the_data_dir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--data-dir", str(tmp_path), "status"]) == 1
    assert "not running" in capsys.readouterr().err
    assert main([f"--data-dir={tmp_path}", "status"], client=FakeClient(ControlError("x"))) == 1


# ------------------------------------------------------------------------- the hotkey
class FakeBackend:
    def __init__(self) -> None:
        self.callback: Any = None
        self.combo = ""
        self.stopped = False

    def start(self, combo: str, callback: Any) -> None:
        self.combo, self.callback = combo, callback

    def stop(self) -> None:
        self.stopped = True


def test_the_hotkey_freezes_through_the_control_socket_with_debounce() -> None:
    client = FakeClient({"state": "frozen"}, {"state": "frozen"})
    backend, now, messages = FakeBackend(), [100.0], []
    hotkey = HotkeyKillSwitch(client, backend=backend, clock=lambda: now[0], notify=messages.append)
    hotkey.start()
    assert backend.combo == "<ctrl>+<alt>+<shift>+k"
    backend.callback()  # a real key press
    backend.callback()  # key repeat inside the debounce window
    assert client.calls == [("freeze", {"reason": "local hotkey"})] and hotkey.triggered == 1
    now[0] += 5
    assert hotkey.trigger() is True and hotkey.triggered == 2 and "frozen" in messages[-1]
    hotkey.stop()
    assert backend.stopped


def test_the_hotkey_never_raises_into_the_key_hook_and_says_when_it_could_not_send() -> None:
    messages: list[str] = []
    hotkey = HotkeyKillSwitch(
        FakeClient(ControlError("the bot is not running")),
        backend=FakeBackend(),
        notify=messages.append,
    )
    assert hotkey.trigger() is False and "NOT sent" in messages[-1]
    other = HotkeyKillSwitch(
        FakeClient(RuntimeError("weird")), backend=FakeBackend(), notify=messages.append
    )
    assert other.trigger() is False and "failed" in messages[-1]


def test_flatten_by_hotkey_is_an_explicit_opt_in() -> None:
    assert HotkeyKillSwitch(FakeClient(), backend=FakeBackend()).action == "freeze"
    flatten = FakeClient({"state": "flattened"})
    assert (
        HotkeyKillSwitch(flatten, action="flatten", backend=FakeBackend()).trigger() is True
        and flatten.calls[0][0] == "flatten"
    )
    with pytest.raises(ValueError):
        HotkeyKillSwitch(FakeClient(), action="reboot", backend=FakeBackend())


def test_without_pynput_the_hotkey_says_how_to_bind_an_os_shortcut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "pynput", None)
    with pytest.raises(HotkeyUnavailableError, match="bot freeze"):
        PynputBackend().start("<ctrl>+k", lambda: None)
    PynputBackend().stop()  # stopping something never started is harmless


async def test_the_control_socket_returns_a_rate_limit_error_when_exceeded(
    plane: ControlPlane,
) -> None:
    """G-19: one connection per 60-second window with a 1-request limit."""
    import tempfile  # noqa: PLC0415

    folder = Path(tempfile.mkdtemp(prefix="bot_rl"))
    path = folder / "control.sock"
    server = ControlServer(plane, path, requests_per_minute=1)
    await server.start()
    try:
        client = ControlClient(path, timeout=20)
        assert (await call(client, "status"))["mode"] == "paper"  # first: allowed
        try:
            await call(client, "status")
            assert False, "expected a ControlError for rate limit"  # noqa: B011
        except ControlError as exc:
            assert "rate limit" in str(exc).lower()
    finally:
        await server.stop()
