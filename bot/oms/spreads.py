"""Defined-risk vertical option spreads in the order system (SPEC §6 strategy 7, gap G-03).

A credit spread is two option legs: one sold, one bought further out of the money.  Its maximum loss is the strike width minus
the credit, *as long as both legs exist*.  The order system therefore never lets a short leg exist without its long leg:

* **Opening is legged, long first.**  The Risk Engine approves both legs together (``evaluate_spread``).  The spread is recorded
  before anything is sent (write-ahead); the long leg goes first; only when it has filled completely is the short leg sent, for
  no more than the long quantity.  If the long leg does not fill in time it is cancelled and any part that filled is sold again;
  if the short leg does not fill, the unmatched long quantity is sold again.  A lone long option is itself defined risk (its
  premium), so every intermediate state is defined risk.
* **Closing is short first.**  The short leg is bought back; the long leg is sold only once the short position is gone.  If the
  buy-back fails, the long leg is kept and the close is retried on the next cycle.
* **Protection is the spread's**, not each leg's: ``check`` (every order-system cycle) closes a spread whose loss reaches
  ``stop_loss_fraction`` of its maximum loss, whose profit reaches ``take_profit_fraction`` of the credit, or that is within
  ``close_days`` of expiry.  Per-leg stops are not placed (a stop on a long option could leave the short naked), and the
  stop-order watchdog leaves spread legs to this module.
* The kill switch flattens short option legs before long ones, and never sells a spread's long leg while its short leg is open.

Records live in the journal's state (``oms.spreads``), so a restart knows which positions are spread legs and resumes an open
or close that was interrupted.
"""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from bot.core.enums import OrderStatus
from bot.core.market import Quote
from bot.risk.alerts import AlertLevel
from bot.risk.tokens import ApprovedOrder

if TYPE_CHECKING:
    from bot.oms.manager import OrderManager

__all__ = ["SpreadManager", "SpreadRecord", "SpreadSettings"]

S = OrderStatus
ZERO = Decimal(0)
_STATE = "oms.spreads"


@dataclass(frozen=True)
class SpreadSettings:
    fill_timeout: timedelta = timedelta(seconds=20)  # inside the 30 s approval lifetime
    poll: timedelta = timedelta(milliseconds=500)
    stop_loss_fraction: Decimal = Decimal("0.5")  # close at half the maximum loss
    take_profit_fraction: Decimal = Decimal("0.5")  # ... or at half the credit kept
    close_days: int = 5  # ... or this many days before expiry


@dataclass
class SpreadRecord:
    group_id: str
    adapter: str
    strategy_id: str
    long_key: str
    short_key: str
    status: str  # opening | open | closing | closed | aborted
    quantity: Decimal = ZERO  # matched spread quantity
    credit: Decimal = ZERO  # per share: short premium received minus long premium paid
    width: Decimal = ZERO
    expiry: date | None = None
    opened_at: datetime | None = None
    reason: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def max_loss(self) -> Decimal:
        """Per share."""
        return self.width - self.credit

    def to_doc(self) -> dict[str, Any]:
        doc = asdict(self)
        for k in ("quantity", "credit", "width"):
            doc[k] = format(doc[k], "f")
        doc["expiry"] = self.expiry.isoformat() if self.expiry else None
        doc["opened_at"] = self.opened_at.isoformat() if self.opened_at else None
        return doc

    @classmethod
    def from_doc(cls, d: dict[str, Any]) -> SpreadRecord:
        return cls(
            d["group_id"], d["adapter"], d["strategy_id"], d["long_key"], d["short_key"],
            d["status"], Decimal(d["quantity"]), Decimal(d["credit"]), Decimal(d["width"]),
            date.fromisoformat(d["expiry"]) if d.get("expiry") else None,
            datetime.fromisoformat(d["opened_at"]) if d.get("opened_at") else None,
            d.get("reason", ""), list(d.get("notes", [])),
        )  # fmt: skip


class SpreadManager:
    def __init__(self, oms: OrderManager, settings: SpreadSettings | None = None) -> None:
        self.m = oms
        self.settings = settings or SpreadSettings()
        # Groups being opened or closed right now.  The OMS cycle calls ``check`` concurrently; a spread
        # in flight is not "interrupted" (BUG-046), only one whose operation died with the process is.
        self._inflight: set[str] = set()

    # ------------------------------------------------------------------ the book
    def records(self) -> list[SpreadRecord]:
        stored = self.m.journal.get_state(_STATE)
        docs = stored[0].get("spreads", {}) if stored else {}
        return [SpreadRecord.from_doc(d) for d in docs.values()]

    def active(self) -> list[SpreadRecord]:
        return [r for r in self.records() if r.status in ("opening", "open", "closing")]

    def _save(self, record: SpreadRecord) -> None:
        stored = self.m.journal.get_state(_STATE)
        docs = dict(stored[0].get("spreads", {})) if stored else {}
        docs[record.group_id] = record.to_doc()
        self.m.journal.put_state(_STATE, {"spreads": docs})

    def leg_of(self, adapter: str, key: str) -> SpreadRecord | None:
        """The active spread that ``key`` is a leg of, if any."""
        for r in self.active():
            if r.adapter == adapter and key in (r.long_key, r.short_key):
                return r
        return None

    def covers(self, adapter: str, key: str) -> bool:
        return self.leg_of(adapter, key) is not None

    # ------------------------------------------------------------------ open
    async def open(
        self,
        approved: tuple[ApprovedOrder, ...],
        adapter: str,
        *,
        width: Decimal,
        expiry: date | None,
        reason: str = "",
    ) -> SpreadRecord | None:
        """Open an approved vertical spread, long leg first.  Returns the record (``open`` or
        ``aborted``), or ``None`` if it was refused before anything was sent."""
        group = next((ap.group_id for ap in approved if ap.group_id), None) or uuid.uuid4().hex
        self._inflight.add(group)  # before the write-ahead record exists
        try:
            return await self._open(
                approved, adapter, group=group, width=width, expiry=expiry, reason=reason
            )
        finally:
            self._inflight.discard(group)

    async def _open(
        self,
        approved: tuple[ApprovedOrder, ...],
        adapter: str,
        *,
        group: str,
        width: Decimal,
        expiry: date | None,
        reason: str,
    ) -> SpreadRecord | None:
        legs = {ap.request.side.value: ap for ap in approved}
        long_ap, short_ap = legs.get("BUY"), legs.get("SELL")
        if long_ap is None or short_ap is None or len(approved) != 2:
            self._alert(
                AlertLevel.CRITICAL,
                "oms.spread_refused",
                "a spread needs one bought and one sold leg",
            )
            return None
        long_key, short_key = long_ap.request.instrument.key, short_ap.request.instrument.key
        for key in (long_key, short_key):
            pos = self.m.store.position(adapter, key)
            if self.leg_of(adapter, key) is not None or (pos is not None and pos.quantity != 0):
                self._alert(
                    AlertLevel.WARNING,
                    "oms.spread_refused",
                    f"{key} is already held: one spread per option leg",
                )
                return None
        record = SpreadRecord(
            group_id=group,
            adapter=adapter,
            strategy_id=long_ap.request.strategy_id,
            long_key=long_key,
            short_key=short_key,
            status="opening",
            width=width,
            expiry=expiry,
            reason=reason,
        )
        self._save(record)  # write-ahead: from here every fill on these keys is a spread leg
        long_order = await self.m.submit(long_ap, adapter=adapter)
        long_order = await self._settle(adapter, long_order.client_order_id)
        long_qty = long_order.filled_quantity if long_order else ZERO
        if long_order is None or long_qty < long_ap.request.quantity:
            await self._unwind_long(record, adapter, long_key, "the long leg did not fill in time")
            return self._finish(record, "aborted", "long leg not filled: nothing sold short")
        if self.m.clock.now() >= short_ap.expires_at:
            await self._unwind_long(record, adapter, long_key, "the short leg's approval expired")
            return self._finish(record, "aborted", "short leg approval expired")
        short_order = await self.m.submit(short_ap, adapter=adapter)
        short_order = await self._settle(adapter, short_order.client_order_id)
        short_qty = short_order.filled_quantity if short_order else ZERO
        if short_qty == 0:
            await self._unwind_long(record, adapter, long_key, "the short leg did not fill")
            return self._finish(record, "aborted", "short leg not filled")
        if short_qty < long_qty:
            fraction = (long_qty - short_qty) / long_qty
            await self.m.exit_position(
                adapter, long_key, reason="spread: unmatched long", fraction=fraction
            )
        assert long_order is not None and short_order is not None
        credit = (short_order.avg_fill_price or ZERO) - (long_order.avg_fill_price or ZERO)
        record = replace(
            record, status="open", quantity=short_qty, credit=credit, opened_at=self.m.clock.now()
        )
        self._save(record)
        self._alert(
            AlertLevel.INFO,
            "oms.spread_opened",
            f"spread {short_key}/{long_key} x{short_qty}: credit {credit} per share, "
            f"maximum loss {record.max_loss} per share",
        )
        return record

    async def _settle(self, adapter: str, cid: str) -> Any:
        """Wait (up to ``fill_timeout``) for an order to finish; cancel what is still working."""
        polls = max(1, int(self.settings.fill_timeout / self.settings.poll))
        for _ in range(polls):
            order = self.m.get_order(cid)
            if order is None or order.status.is_terminal:
                return order
            await self.m.catch_up_fills(
                adapter, since=order.created_at - self.m.config.fill_recovery_overlap
            )
            order = self.m.get_order(cid)
            if order is not None and order.status.is_terminal:
                return order
            await self.m._sleep(self.settings.poll.total_seconds())
        order = self.m.get_order(cid)
        if order is not None and not order.status.is_terminal:
            try:
                await self.m.cancel(cid)
            except Exception as exc:
                self._alert(AlertLevel.WARNING, "oms.spread_cancel_failed", f"{cid}: {exc}")
        return self.m.get_order(cid)

    async def _unwind_long(self, record: SpreadRecord, adapter: str, key: str, why: str) -> None:
        pos = self.m.store.position(adapter, key)
        if pos is not None and pos.quantity > 0:
            await self.m.exit_position(adapter, key, reason=f"spread: {why}")

    def _finish(self, record: SpreadRecord, status: str, note: str) -> SpreadRecord:
        record = replace(record, status=status, notes=[*record.notes, note])
        self._save(record)
        self._alert(
            AlertLevel.WARNING if status == "aborted" else AlertLevel.INFO,
            f"oms.spread_{status}",
            f"spread {record.short_key}/{record.long_key}: {note}",
        )
        return record

    # ------------------------------------------------------------------ close
    async def close(self, group_id: str, reason: str) -> bool:
        """Buy back the short leg, then sell the long leg.  True when both are flat."""
        if group_id in self._inflight:
            return False  # already being closed
        self._inflight.add(group_id)
        try:
            return await self._close(group_id, reason)
        finally:
            self._inflight.discard(group_id)

    async def _close(self, group_id: str, reason: str) -> bool:
        record = next((r for r in self.active() if r.group_id == group_id), None)
        if record is None:
            return True
        if record.status != "closing":
            record = replace(record, status="closing", notes=[*record.notes, f"closing: {reason}"])
            self._save(record)
        adapter = record.adapter
        short = self.m.store.position(adapter, record.short_key)
        if short is not None and short.quantity < 0:
            await self.m.exit_position(adapter, record.short_key, reason=f"spread close: {reason}")
            short = self.m.store.position(adapter, record.short_key)
            if short is not None and short.quantity < 0:
                self._alert(
                    AlertLevel.CRITICAL,
                    "oms.spread_close_pending",
                    f"{record.short_key}: the short leg is still open; the long leg is kept until it "
                    "is bought back (retried every cycle)",
                )
                return False
        long = self.m.store.position(adapter, record.long_key)
        if long is not None and long.quantity > 0:
            await self.m.exit_position(adapter, record.long_key, reason=f"spread close: {reason}")
            long = self.m.store.position(adapter, record.long_key)
            if long is not None and long.quantity > 0:
                return False
        self._finish(record, "closed", reason)
        return True

    # ------------------------------------------------------------------ the guard
    async def check(self, quotes: dict[str, Quote] | None = None) -> list[str]:
        """Every cycle: finish interrupted opens and closes, and close spreads that hit their
        loss stop, their profit target or the expiry window.  Returns the groups acted on."""
        acted: list[str] = []
        now = self.m.clock.now()
        for record in self.active():
            if record.group_id in self._inflight:
                continue  # an open or close is running: not interrupted, nothing to repair
            try:
                if record.status == "closing":
                    await self.close(record.group_id, "resuming an interrupted close")
                    acted.append(record.group_id)
                elif record.status == "opening":
                    await self._resolve_opening(record)
                    acted.append(record.group_id)
                else:
                    why = self._exit_reason(record, now, quotes or self.m.quotes)
                    if why is not None:
                        await self.close(record.group_id, why)
                        acted.append(record.group_id)
            except Exception as exc:  # one spread's trouble never stops the others
                self._alert(
                    AlertLevel.CRITICAL, "oms.spread_check_failed", f"{record.group_id}: {exc!r}"
                )
        return acted

    def _exit_reason(
        self, record: SpreadRecord, now: datetime, quotes: dict[str, Quote]
    ) -> str | None:
        if (
            record.expiry is not None
            and (record.expiry - now.date()).days <= self.settings.close_days
        ):
            return f"expiry {record.expiry} within {self.settings.close_days} days"
        short_q, long_q = quotes.get(record.short_key), quotes.get(record.long_key)
        short_ask = short_q.ask if short_q and short_q.ask is not None else None
        long_bid = long_q.bid if long_q and long_q.bid is not None else None
        if short_ask is None or long_bid is None:
            return None  # no price: the maximum loss still bounds it; alerts come from staleness
        debit = short_ask - long_bid  # what closing costs now, per share
        loss = debit - record.credit
        if record.max_loss > 0 and loss >= self.settings.stop_loss_fraction * record.max_loss:
            return (
                f"loss {loss} per share reached {self.settings.stop_loss_fraction} of the maximum"
            )
        if record.credit > 0 and -loss >= self.settings.take_profit_fraction * record.credit:
            return f"kept {-loss} of a {record.credit} credit"
        return None

    async def _resolve_opening(self, record: SpreadRecord) -> None:
        """A restart interrupted an open: keep a matched pair, never a short without its long."""
        adapter = record.adapter
        long = self.m.store.position(adapter, record.long_key)
        short = self.m.store.position(adapter, record.short_key)
        lq = long.quantity if long else ZERO
        sq = -short.quantity if short and short.quantity < 0 else ZERO
        if sq > lq:
            self._alert(
                AlertLevel.CRITICAL,
                "oms.spread_naked_short",
                f"{record.short_key}: short {sq} exceeds the long {lq}; buying back the short",
            )
            await self.m.exit_position(
                adapter, record.short_key, reason="spread repair: short exceeds long"
            )
            return
        if sq == 0:
            await self._unwind_long(
                record, adapter, record.long_key, "interrupted before the short leg"
            )
            self._finish(record, "aborted", "interrupted open: the long leg was sold again")
            return
        if lq > sq:
            await self.m.exit_position(
                adapter,
                record.long_key,
                reason="spread repair: unmatched long",
                fraction=(lq - sq) / lq,
            )
        credit = (short.avg_price if short else ZERO) - (long.avg_price if long else ZERO)
        self._finish(
            replace(record, quantity=sq, credit=credit, opened_at=self.m.clock.now()),
            "open",
            "interrupted open completed as a matched pair",
        )

    def _alert(self, level: AlertLevel, code: str, message: str) -> None:
        self.m.alert(level, code, message)
