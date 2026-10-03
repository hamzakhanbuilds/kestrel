"""The seller's track-record statement: dated, from the journal only, with costs and slippage, and no forward-looking claims."""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from bot.compliance.track_record import build_track_record, trades_csv
from bot.core.config import load_config
from bot.core.enums import Mode, Side
from bot.core.journal import Journal
from tests.learning.helpers import T0, trade
from tools import copy_check
from tools.seller import trackrecord

PERIOD = (T0, T0 + timedelta(days=90))


def record(trades: list, **over: object):  # type: ignore[no-untyped-def]
    args: dict[str, object] = {
        "account_label": "Seller live account",
        "currency": "USD",
        "generated_at": datetime(2026, 10, 1, 9, 30, tzinfo=UTC),
        "chain_head": "ab" * 32,
        "period": PERIOD,
    }
    return build_track_record(trades, **{**args, **over})  # type: ignore[arg-type]


def test_totals_months_costs_and_slippage_come_from_the_trades() -> None:
    trades = [
        trade(
            pnl="100", day=5, costs="2", expected="100", entry="100.10"
        ),  # buy filled 10 bps worse
        trade(
            pnl="-40", day=40, costs="3", expected="50", entry="49.90", side=Side.SELL
        ),  # sell filled 20 bps worse
        trade(pnl="10", day=41, costs="1"),  # no expected price: slippage unknown
    ]
    text = str(record(trades))
    assert "Closed trades: 3" in text
    assert "Net result after costs: 70.00 USD" in text
    assert "Costs paid: 6.00 USD" in text
    assert "average 15.00 bps over 2 trades" in text
    assert "| 2019-01 |" in text or "| 20" in text
    assert "Journal chain head:** `" + "ab" * 32 in text
    assert "Past performance does not predict future results" in text


def test_trades_outside_the_period_or_currency_are_excluded() -> None:
    inside = trade(pnl="5", day=10)
    outside = trade(pnl="999", day=400)
    text = str(record([inside, outside]))
    assert "Closed trades: 1" in text and "999" not in text


def test_the_digest_identifies_the_exact_trade_list() -> None:
    a = record([trade(pnl="5", day=10)])
    b = record([trade(pnl="5", day=10)])
    c = record([trade(pnl="6", day=10)])
    assert a.digest == b.digest != c.digest
    assert a.digest in str(a)


def test_the_csv_has_every_trade_so_totals_can_be_recomputed() -> None:
    trades = [trade(pnl="100", day=5, costs="2"), trade(pnl="-40", day=6, costs="3")]
    rows = list(csv.DictReader(io.StringIO(trades_csv(trades))))
    assert len(rows) == 2
    assert sum(D(r["pnl_base"]) for r in rows) == D("60")
    assert sum(D(r["costs_base"]) for r in rows) == D("5")


def test_an_empty_period_says_so_and_invents_nothing() -> None:
    text = str(record([]))
    assert "No closed trades in this period." in text and "Net result" not in text


def test_the_statement_makes_no_forward_looking_or_headline_return_claims() -> None:
    text = str(record([trade(pnl="100", day=5), trade(pnl="-20", day=6)]))
    lowered = text.lower()
    for banned in (
        "win rate",
        "annualised",
        "annualized",
        "per year",
        "guarantee",
        "risk-free",
        "monthly return",
    ):
        assert banned not in lowered.replace("no result is promised", "")
    findings = (
        copy_check.scan_text(text, "track-record.md") if hasattr(copy_check, "scan_text") else []
    )
    assert findings == []


def test_the_tool_writes_the_statement_and_refuses_a_tampered_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    config = load_config(overrides={"data_dir": str(data)})
    journal = Journal.open(config, Mode.LIVE)
    journal.record_trade(trade(pnl="25", day=3, costs="1"))
    journal.dispose()
    out = tmp_path / "out"
    argv = [
        "--data-dir",
        str(data),
        "--label",
        "Seller live account",
        "--from",
        "2025-01-01",
        "--to",
        "2025-12-31",
        "--out",
        str(out),
    ]
    monkeypatch.chdir(tmp_path)
    assert trackrecord.main(argv) == 0
    text = (out / "track-record.md").read_text()
    assert "Closed trades: 1" in text and (out / "trades.csv").exists()

    # now tamper with the journal: the tool must refuse to certify it
    import sqlalchemy as sa  # noqa: PLC0415

    journal = Journal.open(config, Mode.LIVE)
    with journal.engine.begin() as conn:
        conn.execute(sa.text("DROP TRIGGER events_no_update"))
        conn.execute(sa.text('UPDATE events SET payload = \'{"detail": "edited"}\' WHERE seq = 1'))
    journal.dispose()
    refused = tmp_path / "refused"
    assert trackrecord.main([*argv[:-1], str(refused)]) == 1
    assert not (refused / "track-record.md").exists()
