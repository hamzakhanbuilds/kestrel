"""The command-line interface (TASK 4 Part D): full parity with the dashboard.

``bot <command>`` talks to the running bot through the local control socket (same operations, same audit trail, same 2FA rules as
the dashboard).  Some commands run in-process instead because there is nothing running to talk to, among them ``run`` (start the bot),
``setup`` (the first-run wizard) and ``auth`` (enrol the dashboard user).

* ``freeze`` never asks: it only makes the account safer.  ``flatten`` asks you to type FLATTEN unless ``--yes`` is given.
* Operations that loosen something (``rearm``, ``mode``, ``limits``, ``approve``, ``ramp-acknowledge``) need a current authenticator
  code: ``--code`` or a hidden prompt.
* ``--json`` prints the raw result for scripts.  Exit status: 0 done, 1 refused or failed, 2 bad usage.
"""

from __future__ import annotations

import argparse
import getpass
import importlib
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any, Protocol, TextIO

from bot.interfaces.control_socket import ControlClient, socket_path
from bot.interfaces.service import RAMP_DISABLE_TEXT, ControlError

__all__ = ["COMMANDS", "Cli", "main", "render"]


class Client(Protocol):
    def call(self, op: str, args: dict[str, Any] | None = None, *, source: str = "cli") -> Any: ...


@dataclass(frozen=True)
class Command:
    op: str
    help: str
    arguments: tuple[tuple[tuple[str, ...], dict[str, Any]], ...] = ()
    needs_code: bool = False


def _a(*names: str, **kw: Any) -> tuple[tuple[str, ...], dict[str, Any]]:
    return names, kw


CODE = _a("--code", help="current authenticator code (prompted for if omitted)")
COMMANDS: dict[str, Command] = {
    "status": Command("status", "mode, kill switch, strategies, breakers"),
    "pnl": Command("pnl", "equity and realized results"),
    "positions": Command(
        "positions", "open positions with stops", (_a("--account", help="only this account"),)
    ),
    "accounts": Command("accounts", "your accounts, their status and the verified total"),
    "risk": Command("risk", "limits, breakers, ramp-up and limit use"),
    "strategies": Command("strategies", "strategies with pause state and size"),
    "journal": Command(
        "journal",
        "browse the journal",
        (
            _a("--type", dest="event_type"),
            _a("--limit", type=int, default=30),
            _a("--since", type=int, default=0, dest="since_seq"),
        ),
    ),
    "allocation": Command("allocation", "latest strategy allocation"),
    "reconciliation": Command("reconciliation", "adapters that do not match their broker"),
    "candidates": Command("candidates", "promotion pipeline"),
    "alerts": Command("alerts", "recent alerts", (_a("--limit", type=int, default=30),)),
    "alert-rules": Command("alert_rules", "alert rules"),
    "exports": Command("exports", "available compliance exports"),
    "report-daily": Command("report_daily", "today's report"),
    "report-weekly": Command("report_weekly", "this week's report"),
    "report-monthly": Command("report_monthly", "this month's performance statement"),
    "report-pdf": Command(
        "report_pdf",
        "write a report as a PDF file",
        (_a("--period", default="daily", choices=("daily", "weekly", "monthly")),),
    ),
    "freeze": Command(
        "freeze",
        "stop new orders and cancel working ones (all accounts unless --account or --broker)",
        (
            _a("--reason", default="manual freeze"),
            _a("--account", help="only this account"),
            _a("--broker", help="every account at this broker"),
        ),
    ),
    "flatten": Command(
        "flatten",
        "close every position and stop trading (all accounts unless --account or --broker)",
        (
            _a("--reason", default="manual flatten"),
            _a("--account", help="only this account"),
            _a("--broker", help="every account at this broker"),
            _a("--yes", action="store_true", help="do not ask"),
        ),
    ),
    "rearm": Command(
        "rearm_kill_switch",
        "re-arm after a freeze or flatten (--account or --broker for just those)",
        (
            CODE,
            _a("--account", help="only this account"),
            _a("--broker", help="every account at this broker"),
        ),
        True,
    ),
    "rearm-drawdown": Command(
        "rearm_drawdown",
        "re-arm after a drawdown halt",
        (_a("--equity", required=True), _a("--currency", required=True), CODE),
        True,
    ),
    "desk": Command("desk", "the desk's survival budget, AI costs and backtests"),
    "desk-journal": Command("desk_journal", "the desk's trades and why they were made"),
    "desk-reset": Command("desk_reset", "start the survival budget again", (CODE,), True),
    "desk-backtest": Command(
        "desk_backtest",
        "backtest the desk's model (needed before live)",
        (_a("--stand-in", action="store_true", help="test the OpenRouter stand-in instead"),),
    ),
    "pause": Command("pause", "pause a strategy", (_a("strategy_id"), _a("--reason", default=""))),
    "resume": Command("resume", "resume a strategy", (_a("strategy_id"),)),
    "close": Command(
        "close_position",
        "close part or all of a position",
        (_a("adapter"), _a("instrument_key"), _a("--fraction", default="1")),
    ),
    "start": Command("start", "start trading"),
    "stop": Command("stop", "stop trading"),
    "preflight": Command("preflight", "run the live preflight now"),
    "mode": Command(
        "mode",
        "switch between live and paper",
        (
            _a("target", choices=["live", "paper"]),
            _a("--flatten", action="store_true"),
            _a("--keep-open", action="store_true", dest="confirm_open_positions"),
            CODE,
        ),
        True,
    ),
    "limits": Command(
        "limits",
        "save a risk profile or overrides (re-signs the limits)",
        (
            _a("--profile", choices=["conservative", "balanced", "aggressive"]),
            _a("--set", action="append", default=[], metavar="NAME=VALUE", dest="overrides"),
            CODE,
        ),
        True,
    ),
    "ramp-acknowledge": Command(
        "ramp_acknowledge", "acknowledge turning the live ramp-up off", (CODE,), True
    ),
    "approve": Command(
        "approve", "approve a candidate strategy version", (_a("candidate_id"), CODE), True
    ),
    "reject": Command(
        "reject",
        "reject a candidate strategy version",
        (_a("candidate_id"), _a("--reason", required=True)),
    ),
    "rollback": Command(
        "rollback", "roll a strategy back to its last good version", (_a("strategy_id"),)
    ),
    "resolve": Command(
        "resolve_reconciliation",
        "accept the broker's position for an instrument",
        (_a("adapter"), _a("instrument_key")),
    ),
    "backtest": Command("backtest", "run a backtest", (_a("strategy_id"),)),
    "export": Command(
        "export",
        "export the audit trail, tax lots or strategy documents",
        (
            _a("kind"),
            _a("--fmt", choices=["csv", "json"], default="csv"),
            _a("--out", help="write to this file"),
        ),
    ),
    "alert": Command(
        "add_alert",
        "set an alert",
        (_a("kind"), _a("threshold"), _a("--instrument", dest="instrument_key")),
    ),
    "ask": Command("ask", "ask a question about the account", (_a("question", nargs="+"),)),
    "do": Command(
        "command", "give a plain-language command (asks to confirm)", (_a("text", nargs="+"),)
    ),
    "confirm": Command("command_confirm", "confirm a pending command", (_a("token"),)),
}
IN_PROCESS = (
    "run",
    "setup",
    "auth",
    "google",
    "update",
    "telemetry",
    "share",
    "fingerprint",
    "backup",
    "version",
)


# ---------------------------------------------------------------------------------- rendering
def _table(rows: Sequence[Sequence[Any]], headers: Sequence[str]) -> str:
    cells = [[str(c) if c is not None else "-" for c in r] for r in rows]
    widths = [
        max(len(h), *(len(r[i]) for r in cells)) if cells else len(h) for i, h in enumerate(headers)
    ]
    lines = ["  ".join(h.ljust(w) for h, w in zip(headers, widths, strict=True))]
    lines += ["  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)) for r in cells]
    return "\n".join(lines)


def render(op: str, result: Any) -> str:
    """Human-readable text for a result (``--json`` bypasses this)."""
    if (
        op in ("report_daily", "report_weekly", "report_monthly", "preflight")
        and isinstance(result, dict)
        and "text" in result
    ):
        return str(result["text"])
    if op == "status" and isinstance(result, dict):
        lines = [
            f"Mode: {str(result['mode']).upper()}   Trading: {'running' if result['trading_active'] else 'stopped'}   Kill switch: {result['kill_switch']}",
            f"Open positions: {result['open_positions']}"
            + (f"   License: {result['license']}" if result.get("license") else ""),
        ]
        flags = [
            n
            for n, k in (
                ("daily", "daily_halt"),
                ("weekly", "weekly_halt"),
                ("drawdown", "drawdown_halt"),
            )
            if result.get(k)
        ]
        if flags:
            lines.append("BREAKERS TRIPPED: " + ", ".join(flags))
        if result.get("reconciliation"):
            lines.append(
                "RECONCILIATION: "
                + "; ".join(f"{a}: {r}" for a, r in result["reconciliation"].items())
            )
        rows = [
            [
                s["strategy_id"],
                s["version"],
                s["allocation_multiplier"],
                "paused by " + s["paused_by"]
                if s["paused"]
                else "breaker"
                if s["breaker_paused"]
                else "running",
            ]
            for s in result["strategies"]
        ]
        return "\n".join([*lines, "", _table(rows, ["strategy", "version", "size", "state"])])
    if op == "positions" and isinstance(result, list):
        if not result:
            return "No open positions."
        rows = [
            [
                p["adapter"],
                p["instrument_key"],
                p["quantity"],
                p["avg_price"],
                p["stop_price"] or "NONE",
                p["mark_price"],
                p["unrealized_pnl"],
            ]
            for p in result
        ]
        return _table(rows, ["broker", "instrument", "qty", "avg", "stop", "mark", "p&l"])
    if op == "pnl" and isinstance(result, dict):
        return "\n".join(f"{k.replace('_', ' ')}: {v}" for k, v in result.items() if k != "as_of")
    if op == "strategies" and isinstance(result, list):
        return _table(
            [
                [s["strategy_id"], s["version"], s["allocation_multiplier"], s["paused"], s["ramp"]]
                for s in result
            ],
            ["strategy", "version", "size", "paused", "ramp-up"],
        )
    if op == "candidates" and isinstance(result, list):
        return (
            _table(
                [
                    [
                        c["candidate_id"],
                        c["strategy_id"],
                        c["version_tag"],
                        c["stage"],
                        c["summary"][:60],
                    ]
                    for c in result
                ],
                ["id", "strategy", "version", "stage", "summary"],
            )
            if result
            else "No candidates."
        )
    if op == "journal" and isinstance(result, list):
        return "\n".join(
            f"{e['seq']:>6}  {e['ts'][:19]}  {e['type']:<18} {json.dumps(e['payload'])[:100]}"
            for e in result
        )
    if op == "alerts" and isinstance(result, list):
        return (
            "\n".join(f"{a['at'][:19]}  {a['level']:<8} {a['message']}" for a in result)
            or "No alerts."
        )
    if isinstance(result, str):
        return result
    return json.dumps(result, indent=2, sort_keys=True)


# ---------------------------------------------------------------------------------- the CLI
class Cli:
    def __init__(
        self,
        client: Client,
        *,
        out: TextIO | None = None,
        err: TextIO | None = None,
        prompt_code: Callable[[], str] | None = None,
        ask: Callable[[str], str] = input,
        interactive: bool | None = None,
    ) -> None:
        self.client = client
        self.out, self.err = out or sys.stdout, err or sys.stderr
        self._prompt_code = prompt_code or (lambda: getpass.getpass("Authenticator code: "))
        self._ask = ask
        self.interactive = sys.stdin.isatty() if interactive is None else interactive

    def parser(self) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(
            prog="bot", description="Control the trading bot. `bot run` starts it."
        )
        parser.add_argument("--json", action="store_true", help="print raw JSON")
        parser.add_argument(
            "--data-dir",
            default="data",
            help="the bot's data directory (where its control socket is)",
        )
        sub = parser.add_subparsers(dest="command", required=True, metavar="command")
        for name, command in COMMANDS.items():
            p = sub.add_parser(name, help=command.help, description=command.help)
            for names, kwargs in command.arguments:
                p.add_argument(*names, **kwargs)
        sub.add_parser("run", help="start the bot (in-process)")
        sub.add_parser("setup", help="first-run wizard (in-process)")
        auth = sub.add_parser("auth", help="enrol the dashboard user (in-process)")
        auth.add_argument("user")
        google = sub.add_parser("google", help="sign in with Google: set up or remove (in-process)")
        google.add_argument("action", choices=["secret", "link", "unlink"])
        google.add_argument("user", nargs="?", help="the dashboard user (for link)")
        update = sub.add_parser(
            "update", help="signed releases: check, stage, apply, roll back (in-process)"
        )
        update.add_argument("action", choices=["check", "stage", "apply", "rollback", "history"])
        update.add_argument(
            "--manifest", help="the release manifest: a file or an https:// address"
        )
        update.add_argument("--reason", default="rolled back by the owner")
        update.add_argument(
            "--env-file", default=".env", help="the Docker install's .env (for container releases)"
        )
        update.add_argument("--current-version", default=None, help=argparse.SUPPRESS)
        update.add_argument(
            "--yes-open-positions",
            action="store_true",
            help="a person confirms the update although positions are open",
        )
        telemetry = sub.add_parser(
            "telemetry", help="show what opt-in telemetry would send (in-process)"
        )
        telemetry.add_argument("action", choices=["preview", "status"])
        share = sub.add_parser(
            "share", help="beta testers: share closed trades and P&L with a monitor (in-process)"
        )
        share.add_argument("action", choices=["preview", "on", "off", "status", "send"])
        share.add_argument("invite", nargs="?", help="the invite (asked for, hidden, if omitted)")
        share.add_argument("--history", action="store_true", help="also send trades closed earlier")
        share.add_argument("--yes", action="store_true", help="agree without being asked")
        backup = sub.add_parser(
            "backup", help="encrypted database backups: create, list, verify, restore (in-process)"
        )
        backup.add_argument("action", choices=["create", "list", "verify", "restore"])
        backup.add_argument("file", nargs="?", help="the backup file (verify, restore)")
        backup.add_argument(
            "--into", default=None, help="restore into this folder (default: the data dir)"
        )
        backup.add_argument(
            "--replace",
            action="store_true",
            help="restore over existing databases (old ones are kept)",
        )
        sub.add_parser(
            "fingerprint", help="the machine fingerprint to send the seller for your license"
        )
        sub.add_parser("version", help="print the version")
        return parser

    def run(self, argv: Sequence[str]) -> int:
        try:
            ns = self.parser().parse_args(list(argv))
        except SystemExit as exc:
            return int(exc.code) if isinstance(exc.code, int) else 2
        if ns.command in IN_PROCESS:
            return self._in_process(ns)
        command = COMMANDS[ns.command]
        try:
            args = self._arguments(ns, command)
            if ns.command == "flatten" and not ns.yes and not self._confirm_flatten():
                self.err.write("Cancelled: nothing was closed.\n")
                return 1
            result = self.client.call(command.op, args)
        except ControlError as exc:
            self.err.write(f"error: {exc}\n")
            return 1
        self.out.write(
            (
                json.dumps(result, indent=2, sort_keys=True)
                if ns.json
                else render(command.op, result)
            )
            + "\n"
        )
        if ns.command == "export" and ns.out and isinstance(result, dict):
            Path(ns.out).write_text(result["text"], encoding="utf-8")
            self.out.write(f"Written to {ns.out}\n")
        if (
            ns.command == "do"
            and isinstance(result, dict)
            and result.get("confirm_token")
            and self.interactive
        ):
            return self._offer_confirmation(str(result["confirm_token"]), bool(ns.json))
        return 0 if self._succeeded(ns.command, result) else 1

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _succeeded(name: str, result: Any) -> bool:
        if (
            isinstance(result, dict)
            and name in ("rearm", "rearm-drawdown")
            and result.get("ok") is False
        ):
            return False
        return not (
            isinstance(result, dict) and name == "preflight" and result.get("passed") is False
        )

    def _arguments(self, ns: argparse.Namespace, command: Command) -> dict[str, Any]:
        args = {
            k: v
            for k, v in vars(ns).items()
            if k not in ("json", "data_dir", "command", "yes", "out") and v not in (None, [])
        }
        if command.needs_code and not args.get("code"):
            if not self.interactive:
                raise ControlError("this needs an authenticator code: pass --code")
            args["code"] = self._prompt_code()
        if "overrides" in args:
            parsed: dict[str, str] = {}
            for item in args["overrides"]:
                name, sep, value = str(item).partition("=")
                if not sep or not name:
                    raise ControlError(f"--set expects NAME=VALUE, got {item!r}")
                parsed[name] = value
            args["overrides"] = parsed
        for joined in ("question", "text"):
            if joined in args and isinstance(args[joined], list):
                args[joined] = " ".join(args[joined])
        if command.op == "ramp_acknowledge":
            args["text"] = self._ramp_text()
        if command.op == "mode" and "target" in args:
            args["target"] = str(args["target"])
        return args

    def _ramp_text(self) -> str:
        if not self.interactive:
            raise ControlError(
                "turning the ramp-up off needs you to read and confirm the warning: run this in a terminal"
            )
        self.out.write(
            "To turn the live ramp-up off you must confirm:\n  "
            + RAMP_DISABLE_TEXT
            + "\nType the sentence above exactly to confirm.\n"
        )
        return self._ask("> ").strip()

    def _confirm_flatten(self) -> bool:
        if not self.interactive:
            raise ControlError("flatten closes every position: pass --yes to confirm")
        self.out.write("This closes EVERY position at market and stops trading.\n")
        return self._ask("Type FLATTEN to continue: ").strip() == "FLATTEN"

    def _offer_confirmation(self, token: str, as_json: bool) -> int:
        if self._ask("Confirm this command? [y/N] ").strip().lower() != "y":
            self.out.write("Not confirmed.\n")
            return 1
        try:
            result = self.client.call("command_confirm", {"token": token})
        except ControlError as exc:
            self.err.write(f"error: {exc}\n")
            return 1
        self.out.write((json.dumps(result) if as_json else str(result["text"])) + "\n")
        return 0

    def _in_process(self, ns: argparse.Namespace) -> int:
        if ns.command == "version":
            try:
                self.out.write(metadata.version("trading-bot") + "\n")
            except metadata.PackageNotFoundError:
                self.out.write("unknown (not installed as a package)\n")
            return 0
        try:
            runtime = importlib.import_module("bot.runtime")
        except ImportError:
            self.err.write("error: the runtime is not available in this installation\n")
            return 1
        handler = getattr(
            runtime,
            {
                "run": "cli_run",
                "setup": "cli_setup",
                "auth": "cli_auth",
                "google": "cli_google",
                "update": "cli_update",
                "telemetry": "cli_telemetry",
                "share": "cli_share",
                "fingerprint": "cli_fingerprint",
                "backup": "cli_backup",
            }[ns.command],
        )
        return int(handler(ns, self.out, self.err))


def main(argv: Sequence[str] | None = None, *, client: Client | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    data_dir = "data"
    for i, item in enumerate(args):
        if item == "--data-dir" and i + 1 < len(args):
            data_dir = args[i + 1]
        elif item.startswith("--data-dir="):
            data_dir = item.split("=", 1)[1]
    cli = Cli(client or ControlClient(socket_path(data_dir)))
    return cli.run(args)
