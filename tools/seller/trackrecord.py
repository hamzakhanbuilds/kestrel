"""Seller command line: write a dated track-record statement from the seller's own journal.

    python -m tools.seller.trackrecord --data-dir ./data --label "Seller live account, Kite" --from 2026-06-01 --to 2026-10-01 --out ./track-record

Writes ``track-record.md`` and ``trades.csv`` into the output folder.  It refuses to run if the journal's hash chain does not verify.
Publish only statements from your own account, with their dates and the warning they carry (see ``docs/transparency/``).
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

from bot.compliance.track_record import build_track_record, trades_csv
from bot.core.config import load_config
from bot.core.enums import Mode
from bot.core.journal import Journal


def _day(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=UTC)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="trackrecord", description=__doc__.splitlines()[0])
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--label", required=True, help="e.g. 'Seller live account, Kite'")
    parser.add_argument("--from", dest="start", required=True, help="first day (UTC, YYYY-MM-DD)")
    parser.add_argument(
        "--to", dest="end", required=True, help="end day, exclusive (UTC, YYYY-MM-DD)"
    )
    parser.add_argument("--currency", default=None, help="defaults to the configured base currency")
    parser.add_argument("--out", required=True)
    ns = parser.parse_args(argv)

    config = load_config(overrides={"data_dir": ns.data_dir})
    journal = Journal.open(config, Mode.LIVE)
    try:
        check = journal.verify_chain()
        if not check.ok:
            print(
                f"refusing: the journal's hash chain does not verify (first bad sequence {check.first_bad_seq})",
                file=sys.stderr,
            )
            return 1
        period = (_day(ns.start), _day(ns.end))
        trades = journal.trades(since=period[0], until=period[1])
        record = build_track_record(
            trades,
            account_label=ns.label,
            currency=ns.currency or config.base_currency,
            generated_at=datetime.now(UTC),
            chain_head=check.head or "empty journal",
            period=period,
        )
    finally:
        journal.dispose()
    out = Path(ns.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "track-record.md").write_text(str(record), encoding="utf-8")
    (out / "trades.csv").write_text(trades_csv(trades), encoding="utf-8")
    print(f"wrote {out / 'track-record.md'} ({len(trades)} trades, digest {record.digest[:12]}...)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
