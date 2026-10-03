"""A dated track-record statement from the seller's *own* live account (TASK 5 Part C, transparency).

Built only from closed trades in the journal: nothing is estimated, nothing is annualised, and no figure looks forward.  Every
statement carries the period it covers, when it was generated, the costs and slippage that were really paid, every trade (so a reader
can recompute the totals), the head of the journal's hash chain (so the seller can show the statement matches an untampered
journal), and the standing warning.  It deliberately has no "win rate" headline and no percentage-return headline: the account's size
over time is a fact only the seller can document, so a percentage is left to the reader to compute from the trade list and a stated
starting balance if the seller chooses to publish one.
"""

from __future__ import annotations

import csv
import hashlib
import io
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal

from bot.core.enums import Side
from bot.core.journal.records import TradeRecord

__all__ = ["TrackRecord", "build_track_record", "trades_csv"]

_ZERO = Decimal(0)
WARNING = (
    "Past performance does not predict future results. This statement describes trades made in one account over the dates shown. "
    "It is not investment advice, not an offer, and no result is promised or implied. Costs and slippage are as recorded."
)


class TrackRecord(str):
    """The markdown text; ``digest`` is the SHA-256 of the trade list it was built from."""

    digest: str


def trades_csv(trades: Sequence[TradeRecord]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(
        ["closed_at_utc", "strategy", "instrument", "side", "quantity", "expected_entry", "actual_entry", "exit",
         "costs_base", "pnl_base", "base_currency", "exit_reason"]
    )  # fmt: skip
    for t in sorted(trades, key=lambda t: (t.closed_at, t.instrument_key)):
        writer.writerow(
            [t.closed_at.astimezone(UTC).isoformat(), t.strategy_id, t.instrument_key, t.side.value, t.quantity,
             t.expected_entry_price if t.expected_entry_price is not None else "", t.actual_entry_price, t.exit_price,
             t.costs.amount, t.pnl_base.amount, t.pnl_base.currency, t.exit_reason]
        )  # fmt: skip
    return buffer.getvalue()


def _slippage_bps(t: TradeRecord) -> Decimal | None:
    """Entry slippage in basis points of the expected price; positive means a worse fill than expected."""
    if t.expected_entry_price is None or t.expected_entry_price <= 0:
        return None
    diff = t.actual_entry_price - t.expected_entry_price
    if t.side is Side.SELL:
        diff = -diff
    return diff / t.expected_entry_price * Decimal(10_000)


def build_track_record(
    trades: Sequence[TradeRecord],
    *,
    account_label: str,
    currency: str,
    generated_at: datetime,
    chain_head: str,
    period: tuple[datetime, datetime],
    environment: str = "LIVE account owned by the seller",
) -> TrackRecord:
    mine = [
        t
        for t in trades
        if t.pnl_base.currency == currency and period[0] <= t.closed_at < period[1]
    ]
    csv_text = trades_csv(mine)
    digest = hashlib.sha256(csv_text.encode()).hexdigest()
    pnl = [t.pnl_base.amount for t in mine]
    slippage = [s for s in (_slippage_bps(t) for t in mine) if s is not None]
    months: dict[str, list[Decimal]] = defaultdict(list)
    for t in mine:
        months[t.closed_at.astimezone(UTC).strftime("%Y-%m")].append(t.pnl_base.amount)

    lines = [
        f"# Track record: {account_label}",
        "",
        f"> {WARNING}",
        "",
        "## What this is",
        "",
        f"- **Account:** {environment} ({account_label}).",
        f"- **Period covered:** {period[0]:%Y-%m-%d} to {(period[1]):%Y-%m-%d} (UTC, end exclusive).",
        f"- **Generated:** {generated_at.astimezone(UTC):%Y-%m-%d %H:%M} UTC.",
        f"- **Currency:** {currency}. Results are after all recorded costs (commissions, fees, taxes on trades as booked by the broker).",
        f"- **Journal chain head:** `{chain_head}` (the append-only journal's last hash at generation time).",
        f"- **Trade list digest (SHA-256 of `trades.csv`):** `{digest}`.",
        "",
        "## Totals for the period",
        "",
        f"- Closed trades: {len(mine)}",
    ]
    if mine:
        lines += [
            f"- Net result after costs: {sum(pnl, _ZERO):,.2f} {currency}",
            f"- Costs paid: {sum((t.costs.amount for t in mine), _ZERO):,.2f} {currency}",
            f"- Best trade / worst trade: {max(pnl):,.2f} / {min(pnl):,.2f} {currency}",
        ]
        if slippage:
            avg = sum(slippage, _ZERO) / len(slippage)
            lines.append(
                f"- Entry slippage versus the price expected when the order was decided: average {avg:.2f} bps over {len(slippage)} trades "
                "(positive is worse than expected)"
            )
        else:
            lines.append("- Entry slippage: not recorded for these trades.")
        lines += [
            "",
            "## By month",
            "",
            "| Month | Trades | Net result after costs |",
            "|---|---|---|",
        ]
        lines += [
            f"| {m} | {len(v)} | {sum(v, _ZERO):,.2f} {currency} |"
            for m, v in sorted(months.items())
        ]
    else:
        lines.append("- No closed trades in this period.")
    lines += [
        "",
        "## How to check it",
        "",
        "Every trade is in `trades.csv`, so each total above can be recomputed. The statement is generated from the bot's journal by "
        "`python -m tools.seller.trackrecord`, which also runs the journal's integrity check; the chain head above identifies the "
        "journal state used. A statement that does not reproduce from its trade list should not be trusted.",
        "",
        "## What this does not show",
        "",
        "It does not show how any other account, size, period or market would have done, and it says nothing about the future.",
        "",
    ]
    record = TrackRecord("\n".join(lines))
    record.digest = digest
    return record
