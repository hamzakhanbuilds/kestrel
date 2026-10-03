"""Journal: append-only hash chain, exact decimals, write-ahead recovery, mode isolation (#28)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy.exc import DBAPIError

from bot.core.config import AppConfig, load_config
from bot.core.enums import Mode, OrderStatus, Side
from bot.core.journal import (
    EventType,
    Journal,
    JournalError,
    ModeMismatchError,
    NewEvent,
    Phase,
    TradeRecord,
    WriteAhead,
    create_journal_engine,
)
from bot.core.journal.models import Base
from bot.core.money import Money
from bot.core.orders import Fill, Order, Position
from tests import samples

T0 = datetime(2026, 10, 1, 4, 30, tzinfo=UTC)


def make_order(mode: Mode = Mode.PAPER, qty: str = "10") -> Order:
    req = samples.order(samples.nasdaq_equity(), quantity=qty, limit_price="189.35", mode=mode)
    return Order(request=req, created_at=T0, updated_at=T0)


def fill_for(order: Order, fill_id: str = "f1", qty: str = "4") -> Fill:
    return Fill(
        fill_id=fill_id, broker="alpaca", client_order_id=order.client_order_id, broker_order_id="B1",
        instrument_key=order.instrument.key, side=Side.BUY, quantity=D(qty), price=D("189.3500001"),
        fees=Money.of("0.02", "USD"), fee_breakdown={"sec": Money.of("0.01", "USD")},
        exchange_ts=T0, receive_ts=T0,
    )  # fmt: skip


class TestEventsAndChain:
    def test_append_and_verify(self, paper_journal: Journal) -> None:
        for i in range(5):
            paper_journal.append(
                NewEvent(event_type=EventType.SIGNAL, payload={"n": i, "px": D("1.10")})
            )
        events = paper_journal.events()
        assert [e.payload["n"] for e in events] == [0, 1, 2, 3, 4]
        assert events[0].payload["px"] == "1.10"  # decimals are journalled as exact strings
        assert all(e.mode is Mode.PAPER for e in events)
        assert events[1].prev_hash == events[0].hash
        result = paper_journal.verify_chain(batch_size=2)
        assert result.ok and result.checked == 5

    def test_events_are_append_only_in_the_database_itself(self, paper_journal: Journal) -> None:
        paper_journal.append(NewEvent(event_type=EventType.SYSTEM, payload={"a": 1}))
        with paper_journal.engine.begin() as conn, pytest.raises(DBAPIError, match="append-only"):
            conn.execute(sa.text("UPDATE events SET payload = '{}'"))
        with paper_journal.engine.begin() as conn, pytest.raises(DBAPIError, match="append-only"):
            conn.execute(sa.text("DELETE FROM events"))

    def test_tampering_is_detected_even_if_triggers_are_dropped(
        self, paper_journal: Journal
    ) -> None:
        for i in range(4):
            paper_journal.append(NewEvent(event_type=EventType.SYSTEM, payload={"n": i}))
        with paper_journal.engine.begin() as conn:
            conn.execute(sa.text("DROP TRIGGER events_no_update"))
            conn.execute(sa.text("UPDATE events SET payload = :p WHERE seq = 2"), {"p": '{"n":99}'})
        result = paper_journal.verify_chain()
        assert not result.ok and result.first_bad_seq == 2

    def test_deleted_event_breaks_chain(self, paper_journal: Journal) -> None:
        for i in range(4):
            paper_journal.append(NewEvent(event_type=EventType.SYSTEM, payload={"n": i}))
        with paper_journal.engine.begin() as conn:
            conn.execute(sa.text("DROP TRIGGER events_no_delete"))
            conn.execute(sa.text("DELETE FROM events WHERE seq = 2"))
        assert not paper_journal.verify_chain().ok

    def test_filters(self, paper_journal: Journal) -> None:
        paper_journal.append(NewEvent(event_type=EventType.SIGNAL, entity_id="a"))
        paper_journal.append(NewEvent(event_type=EventType.AI_VERDICT, entity_id="b"))
        assert len(paper_journal.events(event_type=EventType.AI_VERDICT)) == 1
        assert len(paper_journal.events(entity_id="a")) == 1
        assert paper_journal.count_events() == 2
        assert len(paper_journal.events(since_seq=1)) == 1

    def test_naive_event_timestamp_rejected(self, paper_journal: Journal) -> None:
        with pytest.raises(ValueError):
            NewEvent(event_type=EventType.SYSTEM, ts=datetime(2026, 1, 1))  # noqa: DTZ001

    def test_failed_transaction_rolls_back_everything(self, paper_journal: Journal) -> None:
        order = make_order()
        with pytest.raises(RuntimeError), paper_journal.transaction() as tx:
            tx.upsert_order(order)
            tx.append(NewEvent(event_type=EventType.SYSTEM))
            raise RuntimeError("boom")
        assert paper_journal.get_order(order.client_order_id) is None
        assert paper_journal.count_events() == 0

    def test_health(self, paper_journal: Journal) -> None:
        assert paper_journal.health().ok


class TestOrdersFillsTrades:
    def test_order_roundtrip_is_exact(self, paper_journal: Journal) -> None:
        order = make_order()
        paper_journal.record_order(
            order, NewEvent(event_type=EventType.ORDER_TRANSITION, entity_id=order.client_order_id)
        )
        loaded = paper_journal.get_order(order.client_order_id)
        assert loaded == order
        assert loaded is not None and loaded.request.limit_price == D("189.35")

    def test_order_update_and_open_orders(self, paper_journal: Journal) -> None:
        order = make_order()
        paper_journal.record_order(order)
        working = order.with_update(status=OrderStatus.ACKNOWLEDGED, broker_order_id="B1")
        paper_journal.record_order(working)
        assert [o.client_order_id for o in paper_journal.open_orders()] == [order.client_order_id]
        done = working.with_update(
            status=OrderStatus.FILLED, filled_quantity=D(10), avg_fill_price=D("189.35")
        )
        paper_journal.record_order(done)
        assert paper_journal.open_orders() == []

    def test_terminal_orders_cannot_be_resurrected(self, paper_journal: Journal) -> None:
        order = make_order()
        cancelled = order.with_update(status=OrderStatus.CANCELLED)
        paper_journal.record_order(cancelled)
        with pytest.raises(JournalError, match="already CANCELLED"):
            paper_journal.record_order(cancelled.with_update(status=OrderStatus.ACKNOWLEDGED))

    def test_fill_is_idempotent_and_exact(self, paper_journal: Journal) -> None:
        order = make_order()
        paper_journal.record_order(order)
        fill = fill_for(order)
        assert paper_journal.record_fill(fill) is True
        assert paper_journal.record_fill(fill) is False  # duplicate (broker, fill_id) ignored
        assert paper_journal.record_fill(fill_for(order, "f2", "6")) is True
        stored = paper_journal.fills_for_order(order.client_order_id)
        assert [f.fill_id for f in stored] == ["f1", "f2"]
        assert stored[0].price == D("189.3500001")  # no float round-off
        assert stored[0].fees == Money.of("0.02", "USD")
        assert stored[0].fee_breakdown["sec"] == Money.of("0.01", "USD")
        assert len(paper_journal.events(event_type=EventType.FILL)) == 2  # duplicate not re-logged

    def test_position_snapshot(self, paper_journal: Journal) -> None:
        spec = samples.nasdaq_equity()
        positions = [
            Position(
                instrument=spec.instrument,
                quantity=D("-5"),
                avg_price=D("190.10"),
                unrealized_pnl=Money.of("-12.5", "USD"),
                updated_at=T0,
            )
        ]
        snap = paper_journal.snapshot_positions("alpaca", "acct1", positions, T0)
        entries = paper_journal.position_snapshot(snap)
        assert entries[0].quantity == D("-5") and entries[0].unrealized_pnl == D("-12.5")

    def test_trade_record(self, paper_journal: Journal) -> None:
        trade = TradeRecord(
            strategy_id="orb", strategy_version="1.2", parameters_hash="abc", instrument_key="XNAS:AAPL",
            market="XNAS", regime_label="trend_high_vol", side=Side.BUY, quantity=D(10),
            signal_ts=T0, order_ts=T0 + timedelta(seconds=1), entry_fill_ts=T0 + timedelta(seconds=2),
            closed_at=T0 + timedelta(hours=1), actual_entry_price=D("100.05"), exit_price=D("101"),
            costs=Money.of("1.2", "USD"), holding_seconds=3600, exit_reason="target",
            pnl_instrument=Money.of("8.3", "USD"), pnl_base=Money.of("8.3", "USD"),
        )  # fmt: skip
        paper_journal.record_trade(trade)
        assert paper_journal.trade_count() == 1
        with pytest.raises(ValueError):
            TradeRecord(**{**trade.model_dump(), "closed_at": T0 - timedelta(days=1)})

    def test_trades_query_round_trips_and_filters(self, paper_journal: Journal) -> None:
        def make(strategy: str, closed_hours: int, pnl: str) -> TradeRecord:
            return TradeRecord(
                strategy_id=strategy, strategy_version="1.0", instrument_key="XNAS:AAPL", market="XNAS",
                regime_label="range_low_vol", side=Side.BUY, quantity=D(10), signal_ts=T0, order_ts=T0,
                entry_fill_ts=T0, closed_at=T0 + timedelta(hours=closed_hours), actual_entry_price=D("100"),
                exit_price=D("101"), slippage=Money.of("0.05", "USD"), costs=Money.of("1", "USD"),
                holding_seconds=0, exit_reason="target", pnl_instrument=Money.of(pnl, "USD"),
                pnl_base=Money.of(pnl, "USD"),
            )  # fmt: skip

        first, second, other = make("orb", 1, "5"), make("orb", 3, "-2"), make("trend", 2, "9")
        for t in (second, other, first):
            paper_journal.record_trade(t)
        everything = paper_journal.trades()
        assert [t.trade_id for t in everything] == [first.trade_id, other.trade_id, second.trade_id]
        assert everything[0] == first  # exact round trip, including slippage and regime
        assert [t.trade_id for t in paper_journal.trades(strategy_id="orb")] == [
            first.trade_id,
            second.trade_id,
        ]
        window = paper_journal.trades(since=T0 + timedelta(hours=2), until=T0 + timedelta(hours=3))
        assert [t.trade_id for t in window] == [other.trade_id]  # since inclusive, until exclusive
        assert len(paper_journal.trades(limit=1)) == 1


class TestModeIsolationBug28:
    def test_paper_writes_invisible_in_live(self, config: AppConfig) -> None:
        paper, live = Journal.open(config, Mode.PAPER), Journal.open(config, Mode.LIVE)
        order = make_order(Mode.PAPER)
        paper.record_order(
            order, NewEvent(event_type=EventType.SIGNAL, entity_id=order.client_order_id)
        )
        assert paper.count_events() == 1 and live.count_events() == 0
        assert live.get_order(order.client_order_id) is None and live.open_orders() == []
        assert paper.database_file() != live.database_file()
        paper.dispose()
        live.dispose()

    def test_journal_refuses_orders_of_another_mode(
        self, paper_journal: Journal, live_journal: Journal
    ) -> None:
        with pytest.raises(ModeMismatchError):
            paper_journal.record_order(make_order(Mode.LIVE))
        with pytest.raises(ModeMismatchError):
            live_journal.record_order(make_order(Mode.PAPER))

    def test_database_file_is_pinned_to_its_mode(self, config: AppConfig) -> None:
        paper = Journal.open(config, Mode.PAPER)
        paper_file = paper.database_file()
        paper.dispose()
        assert paper_file is not None
        wrong = create_journal_engine(f"sqlite:///{paper_file}")
        with pytest.raises(ModeMismatchError, match="belongs to mode 'paper'"):
            Journal(wrong, Mode.LIVE)
        wrong.dispose()

    def test_ids_carry_mode_namespace(self) -> None:
        assert make_order(Mode.LIVE).client_order_id.startswith("L-")
        assert make_order(Mode.PAPER).client_order_id.startswith("P-")


class TestWriteAhead:
    def test_success_path_records_intent_then_done(self, paper_journal: Journal) -> None:
        order = make_order()
        calls: list[int] = []

        def action() -> str:
            # the intent must already be durable when the side effect runs
            calls.append(paper_journal.count_events())
            assert paper_journal.get_order(order.client_order_id) is not None
            return "ack"

        wa = WriteAhead(paper_journal)
        result = wa.run(EventType.ORDER_SUBMIT, {"x": 1}, action, entity_type="order",
                        entity_id=order.client_order_id, order_before=order)  # fmt: skip
        assert result == "ack" and calls == [1]
        phases = [e.phase for e in paper_journal.events()]
        assert phases == [Phase.INTENT, Phase.DONE]
        assert wa.unresolved() == []

    def test_crash_between_intent_and_outcome_leaves_unresolved_intent(
        self, paper_journal: Journal
    ) -> None:
        """Simulates the process dying mid-submit: the intent survives for recovery (bug #2/#10)."""
        order = make_order()
        wa = WriteAhead(paper_journal)
        intent = wa.begin(EventType.ORDER_SUBMIT, {"cid": order.client_order_id},
                          entity_type="order", entity_id=order.client_order_id, order=order)  # fmt: skip
        # --- process "crashes" here; a fresh WriteAhead on the same journal sees the dangling intent
        pending = WriteAhead(paper_journal).unresolved(EventType.ORDER_SUBMIT)
        assert [p.intent_id for p in pending] == [intent.intent_id]
        assert pending[0].entity_id == order.client_order_id
        WriteAhead(paper_journal).complete(intent, {"resolved_by": "status query"})
        assert WriteAhead(paper_journal).unresolved() == []

    def test_definite_failure_closes_the_intent(self, paper_journal: Journal) -> None:
        wa = WriteAhead(paper_journal)

        def action() -> None:
            raise ValueError("rejected by broker")

        with pytest.raises(ValueError):
            wa.run(EventType.ORDER_SUBMIT, {}, action)
        assert [e.phase for e in paper_journal.events()] == [Phase.INTENT, Phase.FAILED]
        assert wa.unresolved() == []

    def test_ambiguous_failure_stays_unresolved(self, paper_journal: Journal) -> None:
        """A timeout after send: the order may exist at the broker, so never treat it as failed."""
        wa = WriteAhead(paper_journal)

        def action() -> None:
            raise TimeoutError("no response")

        with pytest.raises(TimeoutError):
            wa.run(EventType.ORDER_SUBMIT, {}, action, ambiguous=(TimeoutError,))
        assert [e.phase for e in paper_journal.events()] == [Phase.INTENT, Phase.UNKNOWN]
        assert len(wa.unresolved()) == 1

    async def test_async_variant(self, paper_journal: Journal) -> None:
        wa = WriteAhead(paper_journal)

        async def action() -> int:
            return 7

        assert await wa.arun(EventType.ORDER_SUBMIT, {}, action, outcome=lambda r: {"r": r}) == 7
        assert paper_journal.events()[-1].payload == {"r": 7}

    async def test_async_ambiguous(self, paper_journal: Journal) -> None:
        wa = WriteAhead(paper_journal)

        async def action() -> None:
            raise ConnectionError("dropped")

        with pytest.raises(ConnectionError):
            await wa.arun(EventType.ORDER_SUBMIT, {}, action, ambiguous=(ConnectionError,))
        assert len(wa.unresolved()) == 1

    def test_unresolved_survives_reopening_the_database(self, config: AppConfig) -> None:
        first = Journal.open(config, Mode.PAPER)
        WriteAhead(first).begin(EventType.ORDER_SUBMIT, {"k": "v"})
        first.dispose()
        second = Journal.open(config, Mode.PAPER)
        assert len(WriteAhead(second).unresolved()) == 1
        assert second.verify_chain().ok
        second.dispose()


class TestSchema:
    def test_migration_matches_models(self, tmp_path: Path) -> None:
        cfg = load_config(env={}, overrides={"data_dir": str(tmp_path)})
        journal = Journal.open(cfg, Mode.PAPER)
        with journal.engine.connect() as conn:
            diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
        journal.dispose()
        assert diff == [], f"models and migration have drifted: {diff}"

    def test_reopen_is_idempotent(self, config: AppConfig) -> None:
        Journal.open(config, Mode.LIVE).dispose()
        again = Journal.open(config, Mode.LIVE)
        assert again.health().ok
        again.dispose()

    def test_decimals_stored_as_exact_text(self, paper_journal: Journal) -> None:
        order = make_order(qty="3")
        paper_journal.record_order(order)
        with paper_journal.engine.connect() as conn:
            raw = conn.execute(sa.text("SELECT typeof(limit_price), limit_price FROM orders")).one()
        assert raw == ("text", "189.35")
