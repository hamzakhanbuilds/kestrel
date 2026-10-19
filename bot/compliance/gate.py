"""The compliance gate: rules that depend on *where* and *how* the customer trades.

Called by the OMS for every order, after the Risk Engine's approval and before anything is sent:

* **Entries** that break a rule are refused, with a reason that says what to do.  If the gate itself fails (an exception, a missing
  input) the entry is refused: fail closed.
* **Exits, stops and flatten orders are never blocked.**  A position must always be closable.  A rule they would break is reported
  as a WARNING alert and recorded, nothing more.

Rules (each verified against the sources in ``docs/india-compliance.md`` / ``docs/us-compliance.md`` on 2026-10-02; regulations
change, so each is configuration, not code):

* **India (SEBI retail algo framework):** every algorithmic order must carry an exchange-assigned Algo-ID (mandatory since 1 April
  2026).  The broker attaches it to orders from the registered API app; the bot checks that an Algo-ID is *recorded* for the strategy
  (else the entry is refused) and writes it into the audit trail.  Orders per second are capped below the self-registration
  threshold (10 per second per exchange; default 8).
* **US:** FINRA's intraday-margin standard replaced the pattern-day-trader rule (SEC approved April 2026, effective 4 June 2026,
  brokers must comply by 20 October 2027): margin entries need the minimum equity (default 2,000).  For a broker that still applies
  the old rule, ``legacy_pdt`` blocks a further entry once three day trades are on the books in the last week and equity is below
  the old 25,000 minimum.
* **EU/UK:** retail product eligibility: a configurable blocklist, extended automatically when a broker rejects an order with
  an eligibility reason.
* **Restricted markets:** where the rule pack says day trading is prohibited (China Stock Connect), a position cannot be sold on its
  entry day, so it cannot be protected: entries are refused unless the customer enabled that exchange explicitly.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol

from bot.core.clock import Clock
from bot.core.config import ComplianceSettings
from bot.core.journal.records import TradeRecord
from bot.core.money import Money
from bot.core.orders import OrderRequest
from bot.markets.pack import DataDrivenRulePack
from bot.markets.registry import RulePackRegistry
from bot.risk.ledger import is_leveraged

__all__ = ["ComplianceGate", "ComplianceState", "ComplianceVerdict", "StateBackend"]

INDIA_EXCHANGES = frozenset({"XNSE", "XBOM", "XMCX"})
_ZERO = Decimal(0)


@dataclass(frozen=True)
class ComplianceVerdict:
    violations: tuple[str, ...] = ()
    tags: dict[str, str] = field(
        default_factory=dict
    )  # e.g. {"algo_id": "..."}, recorded with the order in the audit trail

    @property
    def ok(self) -> bool:
        return not self.violations


class StateBackend(Protocol):
    def get_state(self, key: str) -> tuple[dict[str, Any], int] | None: ...

    def put_state(
        self, key: str, value: dict[str, Any], *, expected_version: int | None = ...
    ) -> int | None: ...


class ComplianceState:
    """What the gate learns while running (broker eligibility rejects), persisted so a restart does not forget it."""

    _KEY = "compliance.eligibility"

    def __init__(self, backend: StateBackend | None) -> None:
        self._backend = backend
        found = backend.get_state(self._KEY) if backend else None
        self._blocked: dict[str, str] = dict(found[0].get("blocked", {})) if found else {}

    def block(self, instrument_key: str, reason: str) -> None:
        self._blocked[instrument_key] = reason[:200]
        if self._backend is not None:
            self._backend.put_state(self._KEY, {"blocked": self._blocked})

    def reason(self, instrument_key: str) -> str | None:
        return self._blocked.get(instrument_key)

    def unblock(self, instrument_key: str) -> bool:
        removed = self._blocked.pop(instrument_key, None) is not None
        if removed and self._backend is not None:
            self._backend.put_state(self._KEY, {"blocked": self._blocked})
        return removed

    @property
    def blocked(self) -> dict[str, str]:
        return dict(self._blocked)


class ComplianceGate:
    def __init__(
        self,
        settings: ComplianceSettings,
        registry: RulePackRegistry,
        clock: Clock,
        *,
        equity: Callable[[str], Money | None],
        trades: Callable[[datetime], Sequence[TradeRecord]] | None = None,
        opened_at: Callable[[str, str], datetime | None] | None = None,
        state: ComplianceState | None = None,
        alert: Callable[[str, str], None] = lambda code, message: None,
    ) -> None:
        self.settings, self.registry, self.clock = settings, registry, clock
        self._equity, self._trades, self._opened_at = equity, trades, opened_at
        self.state = state or ComplianceState(None)
        self._alert = alert
        self._ops: dict[str, deque[datetime]] = {}

    # ------------------------------------------------------------------ the OMS hook
    def review(self, request: OrderRequest, adapter: str, *, entry: bool) -> ComplianceVerdict:
        """Judge one order.  ``entry`` is ``False`` for exits, stops and flatten orders: those are reported, never refused."""
        violations: list[str] = []
        tags: dict[str, str] = {}
        exchange = request.instrument.exchange
        pack = self.registry.pack_for_exchange(exchange)
        pack_id = pack.pack_id if isinstance(pack, DataDrivenRulePack) else ""
        if exchange in INDIA_EXCHANGES or pack_id == "india":
            violations += self._india(request, exchange, tags, entry, adapter)
        if pack_id == "us" and entry:
            violations += self._us(request, adapter)
        if entry:
            violations += self._eligibility(request)
            if (
                isinstance(pack, DataDrivenRulePack)
                and not pack.day_trading_allowed(exchange)
                and exchange not in self.settings.restricted.allow
            ):
                violations.append(
                    f"{exchange} prohibits day trading, so a position there cannot be protected on its entry day; "
                    "it is disabled unless you enable it in compliance.restricted.allow"
                )
        if violations and not entry:
            for v in violations:
                self._alert(
                    "compliance.exit_not_blocked",
                    f"{request.instrument.key}: {v} (exits are never blocked)",
                )
            return ComplianceVerdict((), tags)
        return ComplianceVerdict(tuple(violations), tags)

    def on_reject(self, request: OrderRequest, reason: str) -> None:
        """Learn from a broker reject: an eligibility reason blocks that instrument for retail entries from now on."""
        lowered = reason.lower()
        eligible_reject = any(p in lowered for p in self.settings.eu_uk.eligibility_reject_phrases)
        if eligible_reject and self.state.reason(request.instrument.key) is None:
            self.state.block(request.instrument.key, reason)
            self._alert(
                "compliance.product_blocked",
                f"{request.instrument.key} is not available to retail accounts at this broker "
                f"({reason[:80]}): blocked from new entries",
            )

    # ------------------------------------------------------------------ India
    def _india(
        self,
        request: OrderRequest,
        exchange: str,
        tags: dict[str, str],
        entry: bool,
        account: str,
    ) -> list[str]:
        cfg = self.settings.india
        out: list[str] = []
        own = cfg.account_algo_ids.get(account, {})  # each account carries its own registration
        algo = (
            own.get(request.strategy_id)
            or own.get("*")
            or cfg.algo_ids.get(request.strategy_id)
            or cfg.algo_ids.get("*")
        )
        if algo:
            tags["algo_id"] = algo
        elif cfg.require_algo_id:
            out.append(
                f"no Algo-ID is recorded for strategy {request.strategy_id!r}: register the strategy with your broker and add the "
                "Algo-ID under compliance.india.algo_ids (docs/india-compliance.md)"
            )
        now = self.clock.now()
        window = self._ops.setdefault(f"{account}|{exchange}", deque())  # per account: never pooled
        while window and now - window[0] >= timedelta(seconds=1):
            window.popleft()
        if entry and len(window) >= cfg.ops_per_second:
            out.append(
                f"{len(window)} orders already in the last second on {exchange} at {account}: the limit is {cfg.ops_per_second}, below the "
                "10-per-second self-registration threshold"
            )
        else:
            window.append(now)  # exits are counted but never refused
        return out

    # ------------------------------------------------------------------ US
    def _us(self, request: OrderRequest, adapter: str) -> list[str]:
        cfg = self.settings.us
        inst = request.instrument
        if not is_leveraged(request.product, inst.asset_class, short=request.side.value == "SELL"):
            return []  # a cash purchase needs no margin equity
        equity = self._equity(adapter)
        if equity is None:
            return [
                f"the account equity at {adapter} is unknown, so the margin minimum cannot be checked"
            ]
        out: list[str] = []
        if equity.amount < cfg.min_margin_equity:
            out.append(
                f"margin accounts need at least {cfg.min_margin_equity} equity; this one has {equity.amount} {equity.currency}"
            )
        if cfg.legacy_pdt and equity.amount < cfg.legacy_pdt_equity and self._trades is not None:
            count = self._day_trades(self.clock.now())
            if count >= 3:
                out.append(
                    f"{count} day trades in the last 5 sessions and equity below {cfg.legacy_pdt_equity}: another could make the "
                    "account a pattern day trader at a broker still applying the old rule"
                )
        return out

    def _day_trades(self, now: datetime) -> int:
        """Round trips opened and closed on the same local date in the last 7 calendar days.

        Seven calendar days always cover five sessions, so this can only over-count: the gate errs towards refusing."""
        assert self._trades is not None
        pack = self.registry.pack_for_exchange("XNYS")
        count = 0
        for t in self._trades(now - timedelta(days=7)):
            if isinstance(pack, DataDrivenRulePack) and t.market in pack.exchanges:
                opened, closed = (
                    pack.local_date(t.market, t.entry_fill_ts),
                    pack.local_date(t.market, t.closed_at),
                )
            else:
                opened, closed = t.entry_fill_ts.date(), t.closed_at.date()
            count += opened == closed
        return count

    # ------------------------------------------------------------------ EU / UK
    def _eligibility(self, request: OrderRequest) -> list[str]:
        key, symbol = request.instrument.key, request.instrument.symbol
        listed = set(self.settings.eu_uk.product_blocklist)
        if key in listed or symbol in listed:
            return [f"{key} is on your product blocklist (retail eligibility)"]
        learned = self.state.reason(key)
        if learned:
            return [
                f"{key} was refused by your broker as not available to retail clients: {learned}"
            ]
        return []
