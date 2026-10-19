"""The strategy runner: bars in, approved orders out - and nothing in between that can skip the Risk Engine.

On every completed bar the runner shows each bound strategy the bar's instrument (completed bars only, through the same
``StrategyContext`` the backtester uses), then:

* a **signal** is turned into a Risk Engine context and evaluated; only an *approved* decision's order goes to the OMS, whose own
  gate verifies the approval token again.  A rejection is journaled by the engine and counted here; it is never retried or
  rewritten into something that passes;
* an **exit signal** asks the OMS to close the position, and the OMS asks this runner (as its ``ExitGateway``) for the Risk
  Engine's reduce-only approval;
* a strategy's **trailing stop** may only tighten the protective stop (``ProtectionManager.tighten``);
* a **paused** strategy (a person paused it, or a breaker did) opens nothing but still manages exits and stops.

The runner is also the OMS's ``ExitGateway`` and ``Repricer``.  A bug in one strategy is contained: it is reported and the others
carry on.  Nothing here calls an adapter.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from bot.brokers.base import AdapterError
from bot.core.decimals import RoundDirection
from bot.core.enums import OrderType, Side
from bot.core.instruments import InstrumentSpec
from bot.core.market import Bar
from bot.core.options import OptionChain
from bot.core.orders import Order, OrderRequest, Signal
from bot.interfaces.service import StrategySwitchboard
from bot.learning.versions import params_hash
from bot.markets.types import CircuitLock
from bot.oms.errors import (
    AdapterBlockedError,
    ApprovalRejectedError,
    IllegalTransitionError,
    NotAcceptingError,
    PolicyViolationError,
)
from bot.oms.manager import OrderManager
from bot.risk.alerts import AlertLevel
from bot.risk.limits import ProfileName
from bot.risk.options import SpreadLeg, VerticalSpread
from bot.risk.system import RiskSystem
from bot.risk.tokens import ApprovedOrder
from bot.runtime.context import ContextBuilder, LiveStrategyContext
from bot.runtime.state import BarStore
from bot.strategies.base import ExitSignal, SpreadSignal, Strategy, StrategyAction
from bot.strategies.registry import create

__all__ = ["BarReport", "StrategyBinding", "StrategyRunner"]

CHAIN_REFRESH = timedelta(minutes=5)  # how often an option chain is re-read per underlying
_OMS_REFUSALS = (
    AdapterBlockedError,
    ApprovalRejectedError,
    IllegalTransitionError,
    NotAcceptingError,
    PolicyViolationError,
    AdapterError,
)


@dataclass
class StrategyBinding:
    strategy: Strategy
    instruments: tuple[str, ...]
    adapter: str
    version_tag: str | None = (
        None  # the immutable version tag of the parameters in use (passed as the signal's version)
    )

    def __post_init__(self) -> None:
        if self.version_tag:
            self.strategy.version = (
                self.version_tag
            )  # signals, trades and the ramp-up all key on it


@dataclass
class BarReport:
    instrument_key: str
    signals: int = 0
    approved: int = 0
    rejected: Counter[str] = field(default_factory=Counter)
    exits: int = 0
    stops_tightened: int = 0
    skipped_paused: int = 0
    skipped_circuit: int = 0  # entries into a circuit lock, not sent (SPEC §4.3)
    errors: list[str] = field(default_factory=list)


class StrategyRunner:
    def __init__(
        self,
        *,
        oms: OrderManager,
        system: RiskSystem,
        builder: ContextBuilder,
        bars: BarStore,
        specs: Mapping[str, InstrumentSpec],
        bindings: Sequence[StrategyBinding],
        switchboard: StrategySwitchboard,
        entry_blocked: Callable[[], str | None] = lambda: None,
        entry_buffer_bps: Decimal = Decimal(10),
        live_version: Callable[[str], tuple[str, Mapping[str, Decimal]] | None] | None = None,
        version_check: timedelta = timedelta(seconds=60),
    ) -> None:
        """``live_version(strategy_id)`` -> (tag, params) of the version that should be trading
        (the learning loop's registry): a changed tag rebuilds the strategy (BUG-044)."""
        self.oms, self.system, self.builder, self.bars = oms, system, builder, bars
        self.specs = dict(specs)
        self.bindings = list(bindings)
        self.switchboard = switchboard
        self._entry_blocked = (
            entry_blocked  # e.g. the license: a reason string freezes NEW entries only
        )
        self.entry_buffer = entry_buffer_bps / Decimal(
            10_000
        )  # how far past the touch an entry limit may reach
        self.ctx = LiveStrategyContext(builder, self.specs)
        self._signals: dict[
            str, tuple[Signal, str]
        ] = {}  # approved entry cid -> (signal, adapter), for chasing
        self.last_report: dict[str, BarReport] = {}
        self.shadow: Any = None  # a ShadowRunner: candidates run beside LIVE and send nothing
        self.reviewer: Any = None  # the AI trade reviewer (opt-in per strategy; SPEC §12.1)
        self._live_version = live_version
        self._version_check = version_check
        self._versions_checked_at: datetime | None = None
        # Task 9: where a signal goes.  ``route(signal, bound_adapter)`` -> [(account, weight)]; None keeps the single bound
        # account.  An empty answer means no account takes it: the signal is logged and nothing is sent, never to a default.
        self.route: Callable[[Signal, str], list[tuple[str, Decimal]]] | None = None
        self.baskets: Any = (
            None  # a BasketManager: several target accounts become one basket of independent orders
        )

    # ------------------------------------------------------------------ bars
    async def on_bar(self, bar: Bar) -> BarReport:
        """Feed one completed bar.  Never raises: a failing strategy or a refused order is reported in the result."""
        report = BarReport(bar.instrument_key)
        if not self.bars.add(bar):
            return report  # a replayed or out-of-order bar: nothing new to decide on
        self.follow_live_versions()
        spec = self.specs.get(bar.instrument_key)
        if spec is None:
            report.errors.append(f"no instrument spec for {bar.instrument_key}")
            return report
        for binding in self.bindings:
            if bar.instrument_key not in binding.instruments:
                continue
            await self._run_binding(binding, spec, report)
        if self.shadow is not None:
            try:
                self.shadow.on_bar(bar, self.ctx)
            except Exception as exc:  # never in the way of the live strategies
                report.errors.append(f"shadow: {type(exc).__name__}: {exc}")
        self.last_report[bar.instrument_key] = report
        return report

    def follow_live_versions(self, *, force: bool = False) -> list[str]:
        """Rebuild any strategy whose live version changed (approval, rollback, auto-demotion), so
        the change takes effect without a restart and its ramp-up starts.  Returns those rebuilt."""
        if self._live_version is None:
            return []
        now = self.builder.clock.now()
        if (
            not force
            and self._versions_checked_at is not None
            and now - self._versions_checked_at < self._version_check
        ):
            return []
        self._versions_checked_at = now
        changed: list[str] = []
        for i, binding in enumerate(self.bindings):
            sid = binding.strategy.id
            try:
                live = self._live_version(sid)
            except Exception as exc:  # unreadable: keep trading what is running, say so
                self.oms.alert(AlertLevel.WARNING, "runtime.version_unreadable", f"{sid}: {exc}")
                continue
            if live is None or live[0] == binding.version_tag:
                continue
            tag, params = live
            try:
                strategy = create(sid, params)
            except (KeyError, ValueError) as exc:
                self.oms.alert(
                    AlertLevel.CRITICAL,
                    "runtime.version_unusable",
                    f"{sid} version {tag} cannot be built ({exc}); pausing it",
                )
                self.switchboard.pause(sid, "runtime", now, f"version {tag} unusable")
                continue
            self.bindings[i] = replace(binding, strategy=strategy, version_tag=tag)
            self.oms.alert(
                AlertLevel.INFO,
                "runtime.strategy_version_changed",
                f"{sid} now trades version {tag} (was {binding.version_tag})",
            )
            changed.append(sid)
        return changed

    async def _run_binding(
        self, binding: StrategyBinding, spec: InstrumentSpec, report: BarReport
    ) -> None:
        strategy = binding.strategy
        if getattr(strategy, "uses_option_chain", False) and strategy.pi("enabled"):
            await self._refresh_chain(binding, spec)
        try:
            actions: Sequence[StrategyAction] = list(strategy.on_bar(self.ctx, spec.key))
        except Exception as exc:  # a broken strategy must not stop the others
            report.errors.append(f"{strategy.id}: {type(exc).__name__}: {exc}")
            self.oms.alert(
                AlertLevel.WARNING,
                "runtime.strategy_error",
                f"{strategy.id} raised {type(exc).__name__}: {exc}",
            )
            return
        for action in actions:
            if isinstance(action, ExitSignal):
                await self._handle_exit(binding, action, report)
            elif isinstance(action, SpreadSignal):
                await self._handle_spread(binding, action, report)
            else:
                await self._handle_signal(binding, spec, action, report)
        await self._trail(binding, spec, report)

    # ------------------------------------------------------------------ entries
    def _paused(self, strategy_id: str) -> bool:
        if self.switchboard.is_paused(strategy_id):
            return True
        try:
            return (
                strategy_id
                in self.system.breaker_state(self.builder.clock.now().date()).paused_strategies
            )
        except Exception:
            return True  # breaker state unreadable: do not open anything

    async def _handle_signal(
        self, binding: StrategyBinding, spec: InstrumentSpec, signal: Signal, report: BarReport
    ) -> None:
        report.signals += 1
        if self._paused(signal.strategy_id):
            report.skipped_paused += 1
            return
        blocked = self._entry_blocked()
        if blocked:
            report.rejected[f"entries frozen: {blocked[:80]}"] += 1
            return
        lock = self.builder.market_state(spec, binding.adapter).circuit_lock
        if (lock is CircuitLock.UPPER and signal.side is Side.BUY) or (
            lock is CircuitLock.LOWER and signal.side is Side.SELL
        ):  # SPEC §4.3: never chase a stock locked at its circuit
            report.skipped_circuit += 1
            return
        try:
            signal = self._priced(signal, spec, binding.adapter)
        except ValueError as exc:
            report.rejected[f"entry price: {exc}"] += 1
            return
        review = await self._review(binding, spec, signal)
        if review is not None and not review.trade:
            report.rejected[f"ai review: {review.reason[:80]}"] += 1
            return
        weight = review.size_multiplier if review is not None else Decimal(1)
        targets = (
            self.route(signal, binding.adapter)
            if self.route is not None
            else [(binding.adapter, Decimal(1))]
        )
        if not targets:
            report.rejected["no account takes this signal"] += 1
            self.oms.alert(
                AlertLevel.INFO,
                "runtime.signal_unrouted",
                f"{spec.key}: {signal.strategy_id} has no account assigned (or no routing rule matches); nothing was sent",
            )
            return
        if len(targets) > 1 and self.baskets is not None:
            await self._send_basket(spec, signal, targets, weight, report)
            return
        account, share = targets[0]
        weight = weight * share
        try:
            ctx = self.builder.risk_context(
                spec, account, strategy_id=signal.strategy_id, size_weight=weight
            )
            decision = self.system.engine.evaluate(signal, ctx)
        except Exception as exc:  # building a context failed: reject, never guess
            report.rejected[f"context: {type(exc).__name__}"] += 1
            self.oms.alert(
                AlertLevel.WARNING,
                "runtime.context_error",
                f"{spec.key}: {type(exc).__name__}: {exc}",
            )
            return
        if not decision.approved or decision.approved_order is None:
            report.rejected[f"{decision.rejected_by}: {decision.reason[:80]}"] += 1
            return
        attribution = self._attribution(binding, signal)
        if review is not None and review.verdict is not None:
            attribution["ai_verdict"] = review.verdict.decision.value
            attribution["ai_thesis"] = review.verdict.thesis
        await self._submit(
            decision.approved_order, account, signal, report, attribution=attribution
        )

    async def _send_basket(
        self,
        spec: InstrumentSpec,
        signal: Signal,
        targets: list[tuple[str, Decimal]],
        weight: Decimal,
        report: BarReport,
    ) -> None:
        """One signal, several accounts: a basket of independent orders, each sized from its own account and its own weight."""
        try:
            basket = await self.baskets.submit(
                signal, [a for a, _ in targets], weights={a: w * weight for a, w in targets}
            )
        except Exception as exc:  # the basket as a whole was refused: nothing was sent
            report.rejected[f"basket: {str(exc)[:80]}"] += 1
            return
        for leg in basket.legs:
            if leg.state.value == "sent":
                report.approved += 1
            else:
                report.rejected[f"{leg.account_id}: {(leg.reason or leg.state.value)[:70]}"] += 1

    # ------------------------------------------------------------------ option spreads (G-03)
    async def _refresh_chain(self, binding: StrategyBinding, spec: InstrumentSpec) -> None:
        """Load the option chain for this underlying when the cached one is old.  A broker that cannot list
        contracts, or a failed fetch, leaves no chain, and the strategy then does nothing."""
        chains, now = self.builder.chains, self.builder.clock.now()
        symbol = spec.instrument.symbol
        fetched = chains.fetched_at(symbol)
        if fetched is not None and now - fetched < CHAIN_REFRESH:
            return
        adapter = self.oms.handles[binding.adapter].adapter
        lister = getattr(adapter, "option_chain", None)
        if lister is None:
            self.oms.alert(
                AlertLevel.WARNING,
                "runtime.no_option_chain",
                f"{binding.adapter} cannot list option contracts: options_spreads has nothing to trade",
            )
            chains.put(
                OptionChain(symbol, now, ()), now
            )  # asked once per refresh interval, not every bar
            return
        days = binding.strategy.pi("days_to_expiry")
        try:
            chain = await lister(
                symbol,
                expiry_from=now.date() + timedelta(days=max(1, days - 14)),
                expiry_to=now.date() + timedelta(days=days + 14),
            )
        except Exception as exc:  # no chain -> no trade; never a guess
            self.oms.alert(AlertLevel.WARNING, "runtime.option_chain_failed", f"{symbol}: {exc!r}")
            return
        chains.put(chain, now)

    async def _handle_spread(
        self, binding: StrategyBinding, sig: SpreadSignal, report: BarReport
    ) -> None:
        """Both legs go to the Risk Engine as one decision; the order system opens an approved pair long
        leg first.  Nothing here ever sends a single option."""
        report.signals += 1
        if self._paused(sig.strategy_id):
            report.skipped_paused += 1
            return
        blocked = self._entry_blocked()
        if blocked:
            report.rejected[f"entries frozen: {blocked[:80]}"] += 1
            return
        try:  # SPEC 6.7 requires the Aggressive profile (8.2 alone would let Balanced run spreads): the stricter wins
            profile = self.system.effective_limits().profile
        except Exception:  # unreadable limits: fail closed
            report.rejected["spread: risk limits unreadable"] += 1
            return
        if profile is not ProfileName.AGGRESSIVE:
            report.rejected[
                "spread: option spreads need the Aggressive risk profile (SPEC 6.7)"
            ] += 1
            return
        long_q, short_q = sig.long_leg, sig.short_leg
        if long_q.ask is None or short_q.bid is None:
            report.rejected["spread: a leg has no two-sided market"] += 1
            return
        now = self.builder.clock.now()
        for leg in (
            long_q,
            short_q,
        ):  # the order system and the Risk Engine must know both contracts
            self.oms.specs[leg.spec.key] = leg.spec
            quote = leg.to_quote(now)
            self.builder.quotes.update(quote)
            self.oms.quotes[leg.spec.key] = quote
        try:
            # Limits sit on each contract's tick grid, the safe way: the buy rounds up and the sell
            # down, so both stay marketable; a spread with no credit left after rounding is not taken.
            long_px = self._on_grid(long_q.spec, long_q.ask, RoundDirection.UP)
            short_px = self._on_grid(short_q.spec, short_q.bid, RoundDirection.DOWN)
            if short_px <= long_px:
                report.rejected["spread: no credit after rounding to the tick grid"] += 1
                return
            spread = VerticalSpread(
                SpreadLeg(long_q.spec, Side.BUY, long_px),
                SpreadLeg(short_q.spec, Side.SELL, short_px),
                sig.strategy_id,
                sig.strategy_version,
                sig.reason,
            )
            opt_in = bool(binding.strategy.pi("enabled"))  # the customer's explicit opt-in
            contexts = [
                self.builder.risk_context(
                    leg.spec, binding.adapter, strategy_id=sig.strategy_id, options_opt_in=opt_in
                )
                for leg in (long_q, short_q)
            ]
            decision = self.system.engine.evaluate_spread(spread, contexts[0], contexts[1])
        except Exception as exc:  # building a context failed: reject, never guess
            report.rejected[f"context: {type(exc).__name__}"] += 1
            self.oms.alert(
                AlertLevel.WARNING, "runtime.context_error", f"{sig.underlying_key}: {exc!r}"
            )
            return
        if not decision.approved:
            report.rejected[f"{decision.rejected_by}: {decision.reason[:80]}"] += 1
            return
        record = await self.oms.spreads.open(
            decision.approved_orders,
            binding.adapter,
            width=sig.width,
            expiry=long_q.spec.instrument.expiry,
            reason=sig.reason,
        )
        if record is not None and record.status == "open":
            report.approved += 1
        else:
            report.rejected["spread: not opened"] += 1

    def _on_grid(self, spec: InstrumentSpec, price: Decimal, direction: RoundDirection) -> Decimal:
        table = self.builder.pack(spec).tick_table(spec)
        return table.round(price, direction) if table is not None else price

    async def _review(self, binding: StrategyBinding, spec: InstrumentSpec, signal: Signal) -> Any:
        """The AI review of a rule-approved candidate (SPEC §12.1): ``None`` when there is no
        reviewer.  The reviewer itself decides "not opted in", "AI off" or "budget spent" (all
        PROCEED) and SKIPs on timeout, malformed output twice, or a provider failure."""
        if self.reviewer is None:
            return None
        try:
            return await self.reviewer.review(review_input(self, binding, spec, signal))
        except Exception as exc:  # a broken reviewer skips the trade, never the Risk Engine
            from bot.ai.reviewer import ReviewAction, ReviewOutcome  # noqa: PLC0415

            self.oms.alert(AlertLevel.WARNING, "runtime.review_failed", f"{spec.key}: {exc!r}")
            return ReviewOutcome(ReviewAction.SKIP, Decimal(0), f"review failed: {exc!r}")

    @staticmethod
    def _attribution(binding: StrategyBinding, signal: Signal) -> dict[str, str]:
        """What the trade journal records about this decision (SPEC §7.1)."""
        out = {
            "signal_ts": signal.created_at.isoformat(),
            "parameters_hash": params_hash(binding.strategy.params),
        }
        if signal.signal_id:
            out["signal_id"] = signal.signal_id
        return out

    def _priced(self, signal: Signal, spec: InstrumentSpec, adapter: str) -> Signal:
        """Entries are always limit orders (the OMS refuses market entries).

        A market signal becomes a *marketable* limit: the touch moved ``entry_buffer`` through the market and
        rounded onto the tick grid in the aggressive direction, then pulled inside the exchange's price band when the market sits at
        a circuit limit (only ever to a *less* aggressive price: the Risk Engine still decides on what is sent).  No quote means no
        price, and no entry.
        """
        if signal.entry_type is not OrderType.MARKET:
            return signal
        quote = self.builder.quotes.get(spec.key)
        touch = None
        if quote is not None:
            touch = quote.ask if signal.side is Side.BUY else quote.bid
            touch = touch if touch is not None else quote.reference_price
        if touch is None or touch <= 0:
            raise ValueError("no quote to price the entry from")
        table = self.builder.pack(spec).tick_table(spec)
        if signal.side is Side.BUY:
            price = touch * (1 + self.entry_buffer)
            price = table.round(price, RoundDirection.UP) if table is not None else price
        else:
            price = touch * (1 - self.entry_buffer)
            price = table.round(price, RoundDirection.DOWN) if table is not None else price
        price = self.builder.pack(spec).clamp_price(
            price, signal.side, spec, self.builder.market_state(spec, adapter)
        )
        return Signal(
            **{**signal.model_dump(), "entry_type": OrderType.LIMIT, "entry_price": price}
        )

    async def _submit(
        self,
        approved: ApprovedOrder,
        adapter: str,
        signal: Signal | None,
        report: BarReport,
        *,
        attribution: dict[str, str] | None = None,
    ) -> None:
        try:
            await self.oms.submit(approved, adapter=adapter, attribution=attribution)
        except _OMS_REFUSALS as exc:
            report.rejected[f"oms: {type(exc).__name__}"] += 1
            self.oms.alert(
                AlertLevel.WARNING,
                "runtime.order_refused",
                f"{approved.request.instrument.key}: {exc}",
            )
            return
        report.approved += 1
        if signal is not None:
            self._signals[approved.request.client_order_id] = (signal, adapter)
            while len(self._signals) > 500:
                self._signals.pop(next(iter(self._signals)))

    # ------------------------------------------------------------------ exits and trailing stops
    async def _handle_exit(
        self, binding: StrategyBinding, action: ExitSignal, report: BarReport
    ) -> None:
        held = [
            p
            for p in self.oms.positions()
            if p.instrument_key == action.instrument_key and p.quantity != 0
        ]
        for position in held:
            fraction = Decimal(1)
            if action.quantity is not None and abs(position.quantity) > 0:
                fraction = min(Decimal(1), action.quantity / abs(position.quantity))
            try:
                order = await self.oms.exit_position(
                    position.adapter,
                    position.instrument_key,
                    reason=action.reason,
                    fraction=fraction,
                )
            except _OMS_REFUSALS as exc:
                report.errors.append(f"exit {action.instrument_key}: {type(exc).__name__}")
                continue
            if order is not None:
                report.exits += 1

    async def _trail(
        self, binding: StrategyBinding, spec: InstrumentSpec, report: BarReport
    ) -> None:
        for position in self.oms.positions(binding.adapter):
            if position.instrument_key != spec.key or position.quantity == 0:
                continue
            if position.strategy_id and position.strategy_id != binding.strategy.id:
                continue
            try:
                new_stop = binding.strategy.update_stop(self.ctx, spec.key)
            except Exception as exc:
                report.errors.append(f"{binding.strategy.id}.update_stop: {type(exc).__name__}")
                continue
            if new_stop is not None and await self.oms.protection.tighten(
                binding.adapter, spec.key, new_stop
            ):
                report.stops_tightened += 1

    # ------------------------------------------------------------------ the OMS's gateways
    async def approve_exit(self, request: OrderRequest, adapter: str) -> ApprovedOrder | None:
        """``ExitGateway``: the Risk Engine's approval of a reduce-only order, or ``None``."""
        spec = self.specs.get(request.instrument.key) or self.oms.spec_for(request.instrument.key)
        if spec is None:
            return None
        try:
            ctx = self.builder.risk_context(
                spec, adapter, product=request.product, strategy_id=request.strategy_id
            )
            decision = self.system.engine.evaluate_exit(request, ctx)
        except Exception as exc:
            self.oms.alert(
                AlertLevel.CRITICAL,
                "runtime.exit_context_error",
                f"{spec.key}: {type(exc).__name__}: {exc}",
            )
            return None
        return decision.approved_order if decision.approved else None

    async def reprice(self, order: Order, adapter: str) -> ApprovedOrder | None:
        """``Repricer``: a freshly approved replacement for a stale working entry (a new decision, a new order id)."""
        remembered = self._signals.get(order.client_order_id)
        if remembered is None:
            return None
        signal, entry_adapter = remembered
        spec = self.specs.get(signal.instrument.key)
        if spec is None or entry_adapter != adapter:
            return None
        try:
            decision = self.system.engine.evaluate(
                signal.model_copy(update={"signal_id": f"{signal.signal_id}-r"}),
                self.builder.risk_context(
                    spec,
                    adapter,
                    strategy_id=signal.strategy_id,
                    replacing=frozenset({order.client_order_id}),
                ),
            )
        except Exception:
            return None
        if not decision.approved or decision.approved_order is None:
            return None
        self._signals[decision.approved_order.request.client_order_id] = (signal, adapter)
        return decision.approved_order


def review_input(
    runner: StrategyRunner, binding: StrategyBinding, spec: InstrumentSpec, signal: Signal
) -> Any:
    """What the reviewer may see: summarised features of the completed bars and the book, never
    raw bars, quantities it could act on, or anything it could name an order with."""
    from bot.ai.reviewer import ReviewInput  # noqa: PLC0415

    bars = list(runner.bars.get(spec.key, 60))
    closes = [b.close for b in bars]
    entry = signal.entry_price or (closes[-1] if closes else None)
    stop_pct = abs(entry - signal.stop_price) / entry * 100 if entry else Decimal(0)
    reward_risk = (
        abs(signal.target_price - entry) / abs(entry - signal.stop_price)
        if signal.target_price is not None and entry and entry != signal.stop_price
        else None
    )
    features: dict[str, str] = {}
    for n in (5, 20, 60):
        if len(closes) > n and closes[-n - 1] > 0:
            features[f"return_{n}_bars_pct"] = f"{(closes[-1] / closes[-n - 1] - 1) * 100:.2f}"
    if len(bars) >= 15 and closes[-1] > 0:
        ranges = [b.high - b.low for b in bars[-14:]]
        avg = sum(ranges, Decimal(0)) / len(ranges)
        features["avg_range_14_pct"] = f"{avg / closes[-1] * 100:.2f}"
    positions = runner.oms.positions()
    regime = None
    if runner.oms.regime is not None:
        try:
            regime = runner.oms.regime(spec.instrument.exchange, runner.builder.clock.now())
        except Exception:
            regime = None
    return ReviewInput(
        strategy_id=binding.strategy.id,
        strategy_version=binding.version_tag or binding.strategy.version,
        instrument_key=spec.key,
        market=spec.instrument.exchange,
        regime=regime or "unknown",
        side=signal.side.value,
        entry_type=signal.entry_type.value,
        stop_distance_pct=stop_pct.quantize(Decimal("0.01")),
        reward_risk=reward_risk.quantize(Decimal("0.01")) if reward_risk is not None else None,
        features=features,
        exposure={"open_positions": str(len(positions))},
    )
