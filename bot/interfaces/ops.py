"""The operation table: every action a person can ask of the running bot, by name, with JSON-friendly arguments.

The local control socket (used by the CLI and the hotkey) executes these; the dashboard exposes the same operations over HTTP
and Telegram the interactive subset.  ``PARITY`` records, for every operation, its dashboard route and CLI sub-command, and a test
fails if any of the three is missing, so the surfaces cannot drift apart ("the CLI has full parity with the dashboard").

An operation never trusts its arguments: names are checked against what exists, numbers are parsed as ``Decimal`` and must be
finite, and anything missing is a :class:`ControlError` that says which argument.  Operations that loosen anything take a ``code``
(single-use TOTP) which the control plane verifies; the caller identity is supplied by the transport (the OS user for the socket,
the logged-in user for the dashboard), never by the request body.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from bot.core.enums import Mode
from bot.core.money import Money
from bot.interfaces.pdf_reports import write_report_pdf
from bot.interfaces.reports import (
    PERIODS,
    build_daily_report,
    build_monthly_report,
    build_weekly_report,
)
from bot.interfaces.service import ControlError, ControlPlane, jsonable

__all__ = ["OPS", "PARITY", "Caller", "Op", "run_op"]


@dataclass(frozen=True)
class Caller:
    user: str
    source: str  # cli | hotkey | dashboard | telegram | ai


Handler = Callable[[ControlPlane, Mapping[str, Any], Caller], Awaitable[Any]]


@dataclass(frozen=True)
class Op:
    name: str
    handler: Handler
    writes: bool
    summary: str


def _text(args: Mapping[str, Any], key: str, *, required: bool = True, default: str = "") -> str:
    value = args.get(key, None)
    if value is None or value == "":
        if required:
            raise ControlError(f"missing argument: {key}")
        return default
    if not isinstance(value, str):
        raise ControlError(f"argument {key} must be text")
    if len(value) > 500:
        raise ControlError(f"argument {key} is too long")
    return value


def _decimal(args: Mapping[str, Any], key: str, *, default: str | None = None) -> Decimal:
    raw = args.get(key, default)
    if raw is None:
        raise ControlError(f"missing argument: {key}")
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        raise ControlError(f"argument {key} is not a number") from None
    if not value.is_finite():
        raise ControlError(f"argument {key} must be a finite number")
    return value


def _flag(args: Mapping[str, Any], key: str) -> bool:
    return bool(args.get(key, False))


def _op(name: str, summary: str, *, writes: bool = False) -> Callable[[Handler], Handler]:
    def register(handler: Handler) -> Handler:
        OPS[name] = Op(name, handler, writes, summary)
        return handler

    return register


OPS: dict[str, Op] = {}


# --------------------------------------------------------------------------- reads
@_op("status", "mode, kill switch, strategies, breakers")
async def _status(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return jsonable(p.status())


@_op("pnl", "equity and realized results")
async def _pnl(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return jsonable(await p.pnl())


@_op("positions", "open positions with stops")
async def _positions(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    wanted = _text(a, "account", required=False)
    return jsonable([v for v in p.positions() if not wanted or v.adapter == wanted])


@_op("risk", "limits, breakers, ramp-up and limit use")
async def _risk(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return jsonable(await p.risk())


@_op("strategies", "strategy list with pause state and size")
async def _strategies(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return jsonable(p.strategy_views())


@_op("journal", "browse the journal")
async def _journal(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    kind = _text(a, "event_type", required=False) or None
    return jsonable(
        p.journal_events(
            event_type=kind, since_seq=int(a.get("since_seq", 0)), limit=int(a.get("limit", 50))
        )
    )


@_op("allocation", "latest strategy allocation")
async def _allocation(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return jsonable(p.allocation())


@_op("reconciliation", "adapters whose book does not match the broker")
async def _reconciliation(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return jsonable(p.reconciliation())


@_op("candidates", "promotion pipeline")
async def _candidates(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return jsonable(p.candidates())


@_op("alerts", "recent alerts")
async def _alerts(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return jsonable(p.alerts(int(a.get("limit", 50))))


@_op("alert_rules", "alert rules set by a person or the assistant")
async def _alert_rules(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return jsonable(p.alert_rules())


@_op("exports", "available compliance exports")
async def _exports(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return jsonable(p.export_kinds())


@_op("report_daily", "today's report")
async def _report_daily(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return {"text": (await build_daily_report(p)).as_text()}


@_op("report_weekly", "this week's report")
async def _report_weekly(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return {"text": (await build_weekly_report(p)).as_text()}


@_op("report_monthly", "this month's performance statement")
async def _report_monthly(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return {"text": (await build_monthly_report(p)).as_text()}


@_op("report_pdf", "write a daily, weekly or monthly report as a PDF file")
async def _report_pdf(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    period = _text(a, "period") if "period" in a else "daily"
    if period not in PERIODS:
        raise ControlError(f"period must be one of: {', '.join(PERIODS)}")
    path = await write_report_pdf(p, period, by=c.user, source=c.source)
    return {"path": str(path)}


# --------------------------------------------------------------------------- the kill switch
def _scope(a: Mapping[str, Any]) -> tuple[str, str | None] | None:
    """``--account X`` or ``--broker Y`` narrows a kill-switch action; neither means everything (the old behaviour)."""
    account = _text(a, "account", required=False)
    broker = _text(a, "broker", required=False)
    if account and broker:
        raise ControlError("choose an account or a broker, not both")
    if account:
        return "account", account
    if broker:
        return "broker", broker
    return None


@_op("accounts", "your accounts: status, equity and the verified total")
async def _accounts(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return jsonable(await p.accounts_overview())


@_op(
    "freeze",
    "stop all new orders and cancel working ones (--account or --broker to narrow it)",
    writes=True,
)
async def _freeze(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    scope = _scope(a)
    if scope is not None:
        report = await p.freeze_scope(
            *scope,
            by=c.user,
            source=c.source,
            reason=_text(a, "reason", required=False, default="manual freeze"),
        )
        return jsonable(report)
    r = await p.freeze(
        by=c.user,
        source=c.source,
        reason=_text(a, "reason", required=False, default="manual freeze"),
    )
    return {
        "state": r.state.value,
        "cancelled": r.cancelled,
        "errors": r.errors,
        "elapsed_ms": r.elapsed_ms,
    }


@_op(
    "flatten",
    "close every position and stop trading (--account or --broker to narrow it)",
    writes=True,
)
async def _flatten(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    scope = _scope(a)
    if scope is not None:
        report = await p.flatten_scope(
            *scope,
            by=c.user,
            source=c.source,
            reason=_text(a, "reason", required=False, default="manual flatten"),
        )
        return jsonable(report)
    r = await p.flatten(
        by=c.user,
        source=c.source,
        reason=_text(a, "reason", required=False, default="manual flatten"),
    )
    return {
        "state": r.state.value,
        "submitted": r.submitted,
        "pending": r.pending,
        "errors": r.errors,
        "elapsed_ms": r.elapsed_ms,
    }


@_op("rearm_kill_switch", "re-arm after a freeze or flatten (2FA)", writes=True)
async def _rearm(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    scope = _scope(a)
    if scope is not None:
        return {"ok": p.rearm_scope(*scope, user=c.user, code=_text(a, "code"), source=c.source)}
    return {"ok": p.rearm_kill_switch(user=c.user, code=_text(a, "code"), source=c.source)}


@_op("rearm_drawdown", "re-arm after a drawdown halt (2FA)", writes=True)
async def _rearm_dd(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    hwm = Money(amount=_decimal(a, "equity"), currency=_text(a, "currency").upper())
    return {
        "ok": p.rearm_drawdown(
            user=c.user, code=_text(a, "code"), source=c.source, new_high_water_mark=hwm
        )
    }


# --------------------------------------------------------------------------- the Hamza desk
def _desk(p: ControlPlane) -> Any:
    if p.hamza is None:
        raise ControlError(
            "the Hamza desk is off: turn on `ai` and `ai.hamza` in the configuration"
        )
    return p.hamza


@_op("desk", "the desk's survival budget, AI costs and backtests")
async def _desk_report(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return jsonable(_desk(p).report())


@_op("desk_journal", "the desk's trades, with the AI's reason and how each ended")
async def _desk_journal(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return jsonable(_desk(p).journal_entries())


@_op("desk_reset", "start the survival budget again after a shutdown (2FA)", writes=True)
async def _desk_reset(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    _desk(p).reset(_text(a, "code"), by=c.user, source=c.source)
    return {"ok": True}


@_op("desk_backtest", "backtest the desk's chosen model (needed before live)", writes=True)
async def _desk_backtest(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    model = _desk(p).start_backtest(by=c.user, source=c.source, stand_in=bool(a.get("stand_in")))
    return {"ok": True, "started": model}


# --------------------------------------------------------------------------- strategies and positions
@_op("pause", "pause a strategy", writes=True)
async def _pause(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    p.pause(
        _text(a, "strategy_id"),
        by=c.user,
        source=c.source,
        reason=_text(a, "reason", required=False),
    )
    return {"ok": True}


@_op("resume", "resume a strategy", writes=True)
async def _resume(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    p.resume(_text(a, "strategy_id"), by=c.user, source=c.source)
    return {"ok": True}


@_op("close_position", "close part or all of a position", writes=True)
async def _close(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    ok = await p.close_position(
        _text(a, "adapter"),
        _text(a, "instrument_key"),
        by=c.user,
        source=c.source,
        fraction=_decimal(a, "fraction", default="1"),
    )
    return {"ok": ok}


@_op("start", "start trading", writes=True)
async def _start(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    await p.start_trading(by=c.user, source=c.source)
    return {"ok": True}


@_op("stop", "stop trading", writes=True)
async def _stop(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    await p.stop_trading(by=c.user, source=c.source)
    return {"ok": True}


@_op("preflight", "run the live preflight now", writes=True)
async def _preflight(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    report = await p.run_preflight(by=c.user, source=c.source)
    return {"passed": report.passed, "text": report.as_text()}


# --------------------------------------------------------------------------- modes, limits, ramp-up
@_op("mode", "switch between live and paper (2FA)", writes=True)
async def _mode(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    try:
        target = Mode(_text(a, "target"))
    except ValueError:
        raise ControlError("target must be live or paper") from None
    r = await p.switch_mode(
        target, user=c.user, code=_text(a, "code"), source=c.source,
        confirm_open_positions=_flag(a, "confirm_open_positions"), flatten=_flag(a, "flatten"),
    )  # fmt: skip
    return {"previous": r.previous.value, "current": r.current.value, "flattened": r.flattened,
            "preflight_required": r.preflight_required, "message": r.message}  # fmt: skip


@_op("limits", "save a risk profile or overrides (2FA; re-signs the file)", writes=True)
async def _limits(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    overrides = a.get("overrides") or {}
    if not isinstance(overrides, dict):
        raise ControlError("overrides must be a mapping")
    saved = p.set_limits(
        user=c.user,
        code=_text(a, "code"),
        source=c.source,
        profile=_text(a, "profile", required=False) or None,
        overrides=overrides,
    )
    return jsonable(saved.model_dump(mode="json"))


@_op("ramp_acknowledge", "acknowledge turning the live ramp-up off (2FA)", writes=True)
async def _ramp(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    p.acknowledge_ramp_disable(
        user=c.user, code=_text(a, "code"), source=c.source, text=_text(a, "text")
    )
    return {"ok": True}


# --------------------------------------------------------------------------- the promotion pipeline
@_op("approve", "approve a candidate strategy version (2FA)", writes=True)
async def _approve(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return jsonable(
        p.approve_candidate(
            _text(a, "candidate_id"), user=c.user, code=_text(a, "code"), source=c.source
        )
    )


@_op("reject", "reject a candidate strategy version", writes=True)
async def _reject(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return jsonable(
        p.reject_candidate(
            _text(a, "candidate_id"), by=c.user, source=c.source, reason=_text(a, "reason")
        )
    )


@_op("rollback", "roll a strategy back to its last good version", writes=True)
async def _rollback(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return {"version": p.rollback_strategy(_text(a, "strategy_id"), by=c.user, source=c.source)}


# --------------------------------------------------------------------------- reconciliation, backtests, exports, alerts, AI
@_op("resolve_reconciliation", "accept the broker's position for one instrument", writes=True)
async def _resolve(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return {
        "clean": await p.resolve_reconciliation(
            _text(a, "adapter"), _text(a, "instrument_key"), by=c.user, source=c.source
        )
    }


@_op("backtest", "run a backtest", writes=True)
async def _backtest(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return jsonable(await p.run_backtest(_text(a, "strategy_id"), by=c.user, source=c.source))


@_op("export", "export the audit trail, tax lots or strategy documents", writes=True)
async def _export(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    fmt = _text(a, "fmt", required=False, default="csv")
    if fmt not in ("csv", "json"):
        raise ControlError("fmt must be csv or json")
    data = p.export(_text(a, "kind"), fmt, by=c.user, source=c.source)
    return {"bytes": len(data), "text": data.decode("utf-8", errors="replace")}


@_op("add_alert", "set an alert", writes=True)
async def _add_alert(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    key = _text(a, "instrument_key", required=False) or None
    return jsonable(
        p.set_alert(_text(a, "kind"), _decimal(a, "threshold"), key, by=c.user, source=c.source)
    )


@_op("ask", "ask the assistant a question about the account")
async def _ask(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return {"answer": await p.ask(_text(a, "question"), user=f"{c.source}:{c.user}")}


@_op("command", "give the assistant a plain-language command (it asks to confirm)", writes=True)
async def _command(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    reply = await p.command(_text(a, "text"), user=f"{c.source}:{c.user}")
    return {"text": reply.text, "confirm_token": reply.pending.token if reply.pending else None}


@_op("command_confirm", "confirm a pending assistant command", writes=True)
async def _confirm(p: ControlPlane, a: Mapping[str, Any], c: Caller) -> Any:
    return {"text": await p.confirm_command(_text(a, "token"), user=f"{c.source}:{c.user}")}


async def run_op(plane: ControlPlane, name: str, args: Mapping[str, Any], caller: Caller) -> Any:
    op = OPS.get(name)
    if op is None:
        raise ControlError(f"unknown operation {name!r}")
    return await op.handler(plane, args, caller)


# operation -> (dashboard route, CLI sub-command).  Telegram covers the interactive subset (see telegram.py).
PARITY: dict[str, tuple[str, str]] = {
    "status": ("GET /api/status", "status"),
    "pnl": ("GET /api/pnl", "pnl"),
    "positions": ("GET /api/positions", "positions"),
    "accounts": ("GET /api/accounts", "accounts"),
    "risk": ("GET /api/risk", "risk"),
    "strategies": ("GET /api/strategies", "strategies"),
    "journal": ("GET /api/journal", "journal"),
    "allocation": ("GET /api/allocation", "allocation"),
    "reconciliation": ("GET /api/reconciliation", "reconciliation"),
    "candidates": ("GET /api/candidates", "candidates"),
    "alerts": ("GET /api/alerts", "alerts"),
    "alert_rules": ("GET /api/alert-rules", "alert-rules"),
    "exports": ("GET /api/exports", "exports"),
    "report_daily": ("GET /api/report/{period}", "report-daily"),
    "report_weekly": ("GET /api/report/{period}", "report-weekly"),
    "report_monthly": ("GET /api/report/{period}", "report-monthly"),
    "report_pdf": ("GET /api/report/{period}/pdf", "report-pdf"),
    "freeze": ("POST /api/freeze", "freeze"),
    "flatten": ("POST /api/flatten", "flatten"),
    "rearm_kill_switch": ("POST /api/rearm/kill-switch", "rearm"),
    "rearm_drawdown": ("POST /api/rearm/drawdown", "rearm-drawdown"),
    "desk": ("GET /api/hamza/report", "desk"),
    "desk_journal": ("GET /api/hamza/journal", "desk-journal"),
    "desk_reset": ("POST /api/hamza/reset", "desk-reset"),
    "desk_backtest": ("POST /api/hamza/backtest", "desk-backtest"),
    "pause": ("POST /api/pause", "pause"),
    "resume": ("POST /api/resume", "resume"),
    "close_position": ("POST /api/close-position", "close"),
    "start": ("POST /api/start", "start"),
    "stop": ("POST /api/stop", "stop"),
    "preflight": ("POST /api/preflight", "preflight"),
    "mode": ("POST /api/mode", "mode"),
    "limits": ("POST /api/limits", "limits"),
    "ramp_acknowledge": ("POST /api/ramp/acknowledge", "ramp-acknowledge"),
    "approve": ("POST /api/candidates/{candidate_id}/approve", "approve"),
    "reject": ("POST /api/candidates/{candidate_id}/reject", "reject"),
    "rollback": ("POST /api/strategies/{strategy_id}/rollback", "rollback"),
    "resolve_reconciliation": ("POST /api/reconciliation/resolve", "resolve"),
    "backtest": ("POST /api/backtest", "backtest"),
    "export": ("POST /api/export", "export"),
    "add_alert": ("POST /api/alert-rules", "alert"),
    "ask": ("POST /api/ask", "ask"),
    "command": ("POST /api/command", "do"),
    "command_confirm": ("POST /api/command/confirm", "confirm"),
}
