"""Small-size live validation: plan a minimum-size LIVE run and compare what it did with paper (TASK 5 D.3).

    python tools/live_validation.py plan   --equity 5000 --currency USD --max-loss-pct 1
    python tools/live_validation.py report --data-dir ./data --from 2026-10-05 --to 2026-10-19 \
        --assumed-slippage-bps 5 --out validation-report.md

``plan`` turns "I am willing to lose about X % of this account while validating" into the risk-limit overrides to apply (and the exact
command), so the first live days really are minimum size.

``report`` reads the bot's own journal (LIVE and PAPER journals sit side by side in one data directory), and for each strategy puts live
and paper next to each other: closed trades, entry slippage against the price expected when the order was decided, and costs.  It also
counts what must not happen: failed or unresolved order submissions, reconciliation mismatches, kill-switch events.  Any figure outside
its tolerance is marked so the seller sees it; the report never calls a result good or promises that live will keep matching paper.

The backtest side of the comparison is the slippage and cost model the backtest assumed (``--assumed-slippage-bps``): live slippage that
exceeds it by more than the tolerance means the backtest was optimistic and must be re-run with realistic costs before anything is sold.
"""

from __future__ import annotations

import argparse
import statistics
import sys
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from bot.core.enums import Side
from bot.core.journal.events import EventType, Phase
from bot.core.journal.records import TradeRecord

ZERO = Decimal(0)
BPS = Decimal(10_000)


# ----------------------------------------------------------------------------- planning
@dataclass(frozen=True)
class Plan:
    overrides: dict[str, str]
    command: str
    notes: list[str]


def plan(equity: Decimal, currency: str, max_loss_pct: Decimal) -> Plan:
    """Minimum-size overrides: the worst case if every allowed position stopped out at once stays within ``max_loss_pct``."""
    if equity <= 0 or max_loss_pct <= 0 or max_loss_pct > 10:
        raise ValueError(
            "equity must be positive and the loss you accept must be between 0 and 10 percent"
        )
    positions = 2
    risk_per_trade = min(
        Decimal("0.10"), max_loss_pct / positions / 2
    )  # half the budget, shared by the open positions
    overrides = {
        "risk_per_trade_pct": f"{risk_per_trade:.3f}".rstrip("0").rstrip("."),
        "max_open_positions": str(positions),
        "max_per_instrument_pct": "3",
        "max_per_cluster_pct": "6",
        "max_daily_loss_pct": f"{min(max_loss_pct / 2, Decimal(1)):.2f}".rstrip("0").rstrip("."),
        "max_weekly_loss_pct": f"{min(max_loss_pct, Decimal(2)):.2f}".rstrip("0").rstrip("."),
    }
    sets = " ".join(f"--set {k}={v}" for k, v in overrides.items())
    worst = equity * risk_per_trade / 100 * positions
    notes = [
        f"If both allowed positions stop out at their stops, the loss is about {worst:,.2f} {currency} "
        f"({risk_per_trade * positions:.2f}% of the account): a gap through a stop can cost more.",
        "Trade one or two liquid instruments only, in the regular session, and watch the first fills by hand.",
        "Run for at least two weeks and at least 20 closed trades before drawing any conclusion; fewer proves nothing.",
        "Keep the kill switch drill (below) for the first day: freeze, flatten, re-arm.",
    ]
    return Plan(overrides, f"bot limits --profile conservative {sets}", notes)


# ----------------------------------------------------------------------------- measurement
def slippage_bps(trade: TradeRecord) -> Decimal | None:
    """Entry slippage in bps of the expected price; positive is a worse fill than expected."""
    expected = trade.expected_entry_price
    if expected is None or expected <= 0:
        return None
    diff = trade.actual_entry_price - expected
    if trade.side is Side.SELL:
        diff = -diff
    return diff / expected * BPS


@dataclass
class StrategyStats:
    strategy: str
    trades: int = 0
    slippage: list[Decimal] = field(default_factory=list)
    costs_bps: list[Decimal] = field(default_factory=list)
    net: Decimal = ZERO

    @property
    def mean_slippage(self) -> Decimal | None:
        return sum(self.slippage, ZERO) / len(self.slippage) if self.slippage else None

    @property
    def p90_slippage(self) -> Decimal | None:
        if not self.slippage:
            return None
        ordered = sorted(self.slippage)
        return ordered[min(len(ordered) - 1, int(len(ordered) * 0.9))]

    @property
    def mean_costs_bps(self) -> Decimal | None:
        return (
            Decimal(str(statistics.fmean(float(c) for c in self.costs_bps)))
            if self.costs_bps
            else None
        )


def execution_stats(trades: Sequence[TradeRecord]) -> dict[str, StrategyStats]:
    out: dict[str, StrategyStats] = defaultdict(lambda: StrategyStats(""))
    for t in trades:
        s = out[t.strategy_id]
        s.strategy = t.strategy_id
        s.trades += 1
        s.net += t.pnl_base.amount
        slip = slippage_bps(t)
        if slip is not None:
            s.slippage.append(slip)
        notional = t.actual_entry_price * t.quantity
        if notional > 0:  # approximate: contract multipliers are not applied
            s.costs_bps.append(t.costs.amount / notional * BPS)
    return dict(out)


@dataclass
class SafetyStats:
    submit_intents: int = 0
    submit_done: int = 0
    submit_failed: int = 0
    submit_unknown: int = 0
    reconciliation_unclean: int = 0
    kill_switch_events: int = 0
    notes: list[str] = field(default_factory=list)


def safety_stats(events: Sequence[object]) -> SafetyStats:
    s = SafetyStats()
    for e in events:
        etype, phase = e.event_type, e.phase  # type: ignore[attr-defined]
        if etype is EventType.ORDER_SUBMIT:
            if phase is Phase.INTENT:
                s.submit_intents += 1
            elif phase is Phase.DONE:
                s.submit_done += 1
            elif phase is Phase.FAILED:
                s.submit_failed += 1
            elif phase is Phase.UNKNOWN:
                s.submit_unknown += 1
        elif etype is EventType.RECONCILIATION and e.payload.get("clean") is False:  # type: ignore[attr-defined]
            s.reconciliation_unclean += 1
        elif etype is EventType.KILL_SWITCH:
            s.kill_switch_events += 1
    return s


def _fmt(value: Decimal | None, unit: str = "") -> str:
    return "n/a" if value is None else f"{value:.2f}{unit}"


def build_report(
    live: Sequence[TradeRecord],
    paper: Sequence[TradeRecord],
    safety: SafetyStats,
    *,
    period: tuple[datetime, datetime],
    assumed_slippage_bps: Decimal,
    slippage_tolerance_bps: Decimal = Decimal(10),
    min_trades: int = 20,
    generated_at: datetime | None = None,
) -> tuple[str, list[str]]:
    """The Markdown report and the list of findings that need the seller's attention."""
    findings: list[str] = []
    lstats, pstats = execution_stats(live), execution_stats(paper)
    lines = [
        "# Live validation report",
        "",
        "> Past performance does not predict future results. This compares what one live account did at minimum size with what the "
        "paper simulator did over the same dates. It does not say live will keep matching paper, and it is not advice.",
        "",
        f"- Period: {period[0]:%Y-%m-%d} to {period[1]:%Y-%m-%d} (UTC, end exclusive)",
        f"- Generated: {(generated_at or datetime.now(UTC)):%Y-%m-%d %H:%M} UTC",
        f"- Assumed slippage in the backtest: {assumed_slippage_bps} bps; tolerance {slippage_tolerance_bps} bps",
        "",
        "## Execution: live and paper side by side",
        "",
        "| Strategy | Live trades | Live avg slippage | Live p90 slippage | Paper trades | Paper avg slippage | Live avg costs (bps of notional) | Paper avg costs |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for sid in sorted(set(lstats) | set(pstats)):
        lv, pp = lstats.get(sid, StrategyStats(sid)), pstats.get(sid, StrategyStats(sid))
        lines.append(
            f"| {sid} | {lv.trades} | {_fmt(lv.mean_slippage, ' bps')} | {_fmt(lv.p90_slippage, ' bps')} | {pp.trades} | "
            f"{_fmt(pp.mean_slippage, ' bps')} | {_fmt(lv.mean_costs_bps)} | {_fmt(pp.mean_costs_bps)} |"
        )
        if lv.trades < min_trades:
            findings.append(
                f"{sid}: only {lv.trades} live trades (need at least {min_trades} before any comparison means anything)"
            )
        slip = lv.mean_slippage
        if slip is not None and slip > assumed_slippage_bps + slippage_tolerance_bps:
            findings.append(
                f"{sid}: live slippage {slip:.2f} bps exceeds the backtest assumption ({assumed_slippage_bps} bps) by more than "
                f"{slippage_tolerance_bps} bps: re-run the backtest with realistic costs"
            )
        pslip = pp.mean_slippage
        if slip is not None and pslip is not None and slip - pslip > slippage_tolerance_bps:
            findings.append(
                f"{sid}: live slippage is {slip - pslip:.2f} bps worse than paper: paper results flatter the strategy"
            )
        if slip is None and lv.trades:
            findings.append(
                f"{sid}: no expected entry price was recorded for live trades, so slippage cannot be judged"
            )
    if not lstats:
        findings.append("no closed live trades in the period")
    lines += ["", "## What must not happen", "", "| Check | Count |", "|---|---|"]
    lines += [
        f"| Order submissions started | {safety.submit_intents} |",
        f"| Submissions that failed (definitely not sent) | {safety.submit_failed} |",
        f"| Submissions left with an unknown outcome | {safety.submit_unknown} |",
        f"| Reconciliation mismatches found | {safety.reconciliation_unclean} |",
        f"| Kill-switch events (a drill should show at least one) | {safety.kill_switch_events} |",
    ]
    if safety.submit_unknown:
        findings.append(
            f"{safety.submit_unknown} order submission(s) ended with an unknown outcome: read each in the journal before going on"
        )
    if safety.reconciliation_unclean:
        findings.append(
            f"{safety.reconciliation_unclean} reconciliation mismatch(es): find out why each happened"
        )
    if safety.kill_switch_events == 0:
        findings.append("no kill-switch drill is recorded: do the drill in docs/live-validation.md")
    lines += ["", "## Needs your attention", ""]
    lines += [f"- {f}" for f in findings] or [
        "- Nothing outside the tolerances above. That is a statement about this period only."
    ]
    lines += [
        "",
        "## What this report does not show",
        "",
        "It does not show how a larger size, a different period or a different market would behave: slippage grows with size and with "
        "thin markets. Repeat the validation whenever you change size, broker or instruments.",
        "",
    ]
    return "\n".join(lines), findings


# ----------------------------------------------------------------------------- command line
def _day(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=UTC)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="live_validation", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan", help="minimum-size risk overrides for the validation run")
    p.add_argument("--equity", type=Decimal, required=True)
    p.add_argument("--currency", default="USD")
    p.add_argument(
        "--max-loss-pct",
        type=Decimal,
        default=Decimal(1),
        help="the share of the account you accept losing while validating",
    )
    r = sub.add_parser("report", help="compare live with paper from the journal")
    r.add_argument("--data-dir", required=True)
    r.add_argument("--from", dest="start", required=True)
    r.add_argument("--to", dest="end", required=True)
    r.add_argument(
        "--paper-data-dir",
        help="another installation's data folder holding the PAPER run (default: the same folder)",
    )
    r.add_argument("--paper-from", help="first day of the paper run (default: same as --from)")
    r.add_argument("--paper-to", help="end day of the paper run, exclusive (default: same as --to)")
    r.add_argument("--assumed-slippage-bps", type=Decimal, required=True)
    r.add_argument("--slippage-tolerance-bps", type=Decimal, default=Decimal(10))
    r.add_argument("--min-trades", type=int, default=20)
    r.add_argument("--out", type=Path, required=True)
    ns = parser.parse_args(argv)

    if ns.cmd == "plan":
        try:
            result = plan(ns.equity, ns.currency, ns.max_loss_pct)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print("Apply these limits before the first live order:\n")
        print(f"  {result.command}\n")
        for note in result.notes:
            print(f"- {note}")
        return 0

    from bot.core.config import load_config  # noqa: PLC0415
    from bot.core.enums import Mode  # noqa: PLC0415
    from bot.core.journal import Journal  # noqa: PLC0415

    period = (_day(ns.start), _day(ns.end))
    paper_period = (_day(ns.paper_from or ns.start), _day(ns.paper_to or ns.end))
    paper_dir = ns.paper_data_dir or ns.data_dir
    trades: dict[Mode, list[TradeRecord]] = {}
    safety = SafetyStats()
    for mode, data_dir, window in (
        (Mode.LIVE, ns.data_dir, period),
        (Mode.PAPER, paper_dir, paper_period),
    ):
        journal = Journal.open(load_config(overrides={"data_dir": data_dir}), mode)
        try:
            check = journal.verify_chain()
            if not check.ok:
                print(
                    f"refusing: the {mode.value} journal's hash chain does not verify ({check.detail})",
                    file=sys.stderr,
                )
                return 1
            trades[mode] = journal.trades(since=window[0], until=window[1])
            if mode is Mode.LIVE:
                events = [e for e in journal.events(limit=None) if window[0] <= e.ts < window[1]]
                safety = safety_stats(events)
        finally:
            journal.dispose()
    text, findings = build_report(
        trades[Mode.LIVE], trades[Mode.PAPER], safety, period=period, assumed_slippage_bps=ns.assumed_slippage_bps,
        slippage_tolerance_bps=ns.slippage_tolerance_bps, min_trades=ns.min_trades,
    )  # fmt: skip
    ns.out.write_text(text, encoding="utf-8")
    print(
        f"wrote {ns.out}: {len(trades[Mode.LIVE])} live trades, {len(trades[Mode.PAPER])} paper trades, {len(findings)} item(s) need attention"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
