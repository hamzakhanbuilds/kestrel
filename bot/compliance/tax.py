"""Tax-lot export (TASK 5 Part A): every closed round trip as a lot, with holding period and wash-sale tagging for the US.

Lots come from the journal's closed trades (net P&L after costs, in the instrument's currency and in the base currency).  This is
a *record* for the customer's tax adviser, not tax advice: tax treatment differs by country and by instrument, holding periods use
the 365-day convention, and contract multipliers are not applied to the price columns (the realized-P&L columns are exact).

**Wash sales (US):** a loss is tagged ``wash_sale_candidate`` when the same instrument was bought within 30 days before or after the
loss was realised (a substantially identical security is the adviser's call, so only the same instrument is considered here).
Indian customers get the same holding-period columns (short/long term at 12 months); the wash-sale tag is US-only.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal

from bot.core.dataio import dump_json
from bot.core.journal import Journal
from bot.core.journal.records import TradeRecord

__all__ = ["COLUMNS", "TaxLotExporter", "tax_lots"]

US_MARKETS = frozenset({"XNYS", "XNAS", "ARCX", "XASE", "BATS", "XCME", "XCBO"})
WASH_WINDOW = timedelta(days=30)
LONG_TERM_DAYS = 365
COLUMNS = (
    "lot_id", "account_id", "strategy_id", "instrument", "market", "side", "quantity", "date_acquired", "date_sold", "holding_days", "term",
    "entry_price", "exit_price", "realized_pnl_instrument", "instrument_currency", "realized_pnl_base", "costs_base",
    "base_currency", "wash_sale", "note",
)  # fmt: skip
NOTE = "prices are per unit; contract multipliers are not applied; not tax advice"


def tax_lots(trades: Sequence[TradeRecord]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    by_instrument: dict[str, list[TradeRecord]] = {}
    for t in trades:
        by_instrument.setdefault(t.instrument_key, []).append(t)
    # one account after another (a per-account tax report); wash sales are looked for across all of them, as US rules do
    for t in sorted(trades, key=lambda x: (x.account_id or "", x.closed_at, x.trade_id)):
        days = max(0, (t.closed_at.date() - t.entry_fill_ts.date()).days)
        wash = ""
        if t.market in US_MARKETS and t.pnl_instrument.amount < 0:
            others = [o for o in by_instrument[t.instrument_key] if o.trade_id != t.trade_id]
            near = any(
                abs(o.entry_fill_ts - t.closed_at) <= WASH_WINDOW and o.side == t.side
                for o in others
            )
            wash = "wash_sale_candidate" if near else "no"
        rows.append(
            {
                "lot_id": t.trade_id,
                "account_id": t.account_id or "",
                "strategy_id": t.strategy_id,
                "instrument": t.instrument_key,
                "market": t.market,
                "side": "long" if t.side.value == "BUY" else "short",
                "quantity": format(t.quantity, "f"),
                "date_acquired": t.entry_fill_ts.date().isoformat(),
                "date_sold": t.closed_at.date().isoformat(),
                "holding_days": str(days),
                "term": "long" if days > LONG_TERM_DAYS else "short",
                "entry_price": format(t.actual_entry_price, "f"),
                "exit_price": format(t.exit_price, "f"),
                "realized_pnl_instrument": format(t.pnl_instrument.amount, "f"),
                "instrument_currency": t.pnl_instrument.currency,
                "realized_pnl_base": format(t.pnl_base.amount, "f"),
                "costs_base": format(t.costs.amount, "f"),
                "base_currency": t.pnl_base.currency,
                "wash_sale": wash,
                "note": NOTE,
            }
        )
    return rows


class TaxLotExporter:
    def __init__(self, journal: Journal) -> None:
        self.journal = journal

    def _rows(self, since: datetime | None, until: datetime | None) -> list[dict[str, str]]:
        return tax_lots(self.journal.trades(since=since, until=until))

    def csv(self, since: datetime | None = None, until: datetime | None = None) -> bytes:
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(self._rows(since, until))
        return out.getvalue().encode("utf-8")

    def json(self, since: datetime | None = None, until: datetime | None = None) -> bytes:
        return dump_json({"lots": self._rows(since, until), "note": NOTE}).encode("utf-8")


_ = Decimal
