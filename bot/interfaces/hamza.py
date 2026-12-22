"""The Hamza desk: the AI trades on its own while a person has it switched on.

The person holds the switch.  OFF is the starting state and works at once: no new trades, and
entry orders that have not filled are cancelled, while open positions keep their stops and
targets.  In LIVE the desk must also be armed with a 2FA code first, and nothing the AI does can
arm it or switch it on.  Arming and ON are held in memory: a restart, a mode change, any use of
the kill switch, a hit daily loss limit or too many losses in a row end both.

Every trade goes through the same preview and single-use send as the manual ticket, so the Risk
Engine sizes it and can veto it.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from bot.ai.budget import BudgetExhausted
from bot.ai.config import Role
from bot.ai.gemini import LlmQuota
from bot.ai.proposer import ProposalInput, TradeProposer
from bot.core.enums import Mode
from bot.core.money import Money
from bot.interfaces.hamza_agent import Brain, DeskChat
from bot.interfaces.service import ControlError, ControlPlane
from bot.interfaces.tickets import TicketError
from bot.risk.switch_state import KillSwitchState

__all__ = ["ENTRY_TTL", "STRATEGY_ID", "DeskRules", "HamzaDesk", "desk_rules"]

STRATEGY_ID = "ai_hamza"
ENTRY_TTL = timedelta(minutes=15)  # an entry not filled by then was priced on stale news
QUOTA_WAIT = timedelta(hours=1)  # after "quota used up", don't keep knocking
# brain -> (default model, default minutes between looks).  Gemini's free tier allows about 500
# Flash-Lite requests a day (not published by Google); every 10 minutes uses 144.
BRAINS = {"gemini": ("gemini-3.5-flash-lite", 10), "claude": ("claude-opus-5-6", 30)}
_USER = "hamza-desk"


@dataclass(frozen=True)
class DeskRules:
    """The desk's own stops, on top of the Risk Engine's limits."""

    live: bool = False  # the opt-in to real money
    daily_loss_limit_pct: Decimal = Decimal(2)
    max_risk_per_trade_pct: Decimal = Decimal(1)
    max_losses_in_a_row: int = 3
    every_minutes: int = 10
    brain: str = "gemini"
    model: str = "gemini-3.5-flash-lite"


def desk_rules(settings: Mapping[str, Any]) -> DeskRules:
    """Read ``ai.hamza``.  A value that cannot be understood stops the start: it is never guessed."""
    base = DeskRules()

    def pct(name: str, default: Decimal) -> Decimal:
        try:
            value = Decimal(str(settings.get(name, default)))
            if not Decimal(0) < value <= Decimal(100):
                raise ValueError
        except (InvalidOperation, ValueError):
            raise ValueError(f"ai.hamza.{name} must be a percentage above 0") from None
        return value

    def whole(name: str, default: int) -> int:
        value = settings.get(name, default)
        if type(value) is not int or value < 1:
            raise ValueError(f"ai.hamza.{name} must be a whole number, 1 or more")
        return value

    brain = settings.get("brain", base.brain)
    if brain not in BRAINS:
        raise ValueError("ai.hamza.brain must be gemini or claude")
    model = str(settings.get("model") or BRAINS[brain][0])
    live = settings.get("live", False)
    if type(live) is not bool:
        raise ValueError("ai.hamza.live must be true or false")
    if live and not settings.get("account"):
        raise ValueError("ai.hamza.live needs ai.hamza.account: name the account that may trade")
    return DeskRules(
        live=live,
        daily_loss_limit_pct=pct("daily_loss_limit_pct", base.daily_loss_limit_pct),
        max_risk_per_trade_pct=pct("max_risk_per_trade_pct", base.max_risk_per_trade_pct),
        max_losses_in_a_row=whole("max_losses_in_a_row", base.max_losses_in_a_row),
        every_minutes=whole("every_minutes", BRAINS[brain][1]),
        brain=brain,
        model=model,
    )


class HamzaDesk:
    def __init__(
        self,
        *,
        plane: ControlPlane,
        proposer: TradeProposer,
        market: Callable[[str, str], Awaitable[ProposalInput | None]],
        instruments: Sequence[str],
        account: str,
        rules: DeskRules = DeskRules(),  # noqa: B008 - frozen
        brains: Mapping[str, Brain] | None = None,
    ) -> None:
        """``market(instrument_key, account)`` returns the current prices and recent bars."""
        self.plane, self.proposer, self.market = plane, proposer, market
        self.instruments, self.account, self.rules = list(instruments), account, rules
        self._feed: deque[dict[str, Any]] = deque(maxlen=200)
        self._lock = asyncio.Lock()
        self._next = 0
        self._on: tuple[Any, ...] | None = None  # what was true when a person switched it on
        self._armed: tuple[Any, ...] | None = None  # the same, for arming LIVE
        self._since = plane.clock.now()  # losses in a row are counted from here
        self._next_look = self._since
        self._told: set[str] = set()  # closed trades already explained
        self._started = self._since
        self.brains = dict(brains or {})
        self.chat = DeskChat(plane.clock, self._chat_facts)

    # ------------------------------------------------------------------ helpers
    def _note(self, who: str, text: str, **extra: Any) -> None:
        self._feed.appendleft({"at": self.plane.clock.now(), "who": who, "text": text, **extra})

    # ------------------------------------------------------------------ brain and chat
    def _brain(self) -> Brain:
        found = self.brains.get(self.rules.brain)
        if found is not None:
            return found
        model = self.proposer.gateway.config.model_for(Role.PROPOSER)
        return Brain(
            self.rules.brain,
            self.rules.brain.title(),
            model,
            self.rules.every_minutes,
            self.proposer,
            self.proposer.gateway,
        )

    def set_brain(self, key: str, *, by: str, source: str) -> None:
        """A person picks which model decides.  Only while auto trading is off."""
        brain = self.brains.get(key)
        if brain is None:
            raise ControlError("there is no such model on this desk")
        if brain.proposer is None:
            raise ControlError(brain.missing)
        if self.is_on or self._lock.locked():
            raise ControlError("turn auto trading OFF before changing the model")
        self.plane.record("hamza_brain", by=by, source=source, brain=key, model=brain.model)
        self.proposer = brain.proposer
        self.rules = replace(
            self.rules, brain=key, model=brain.model, every_minutes=brain.every_minutes
        )
        self._note("You", f"Changed the model to {brain.model}.")

    async def ask(self, text: str) -> None:
        await self.chat.ask(text, self._brain())

    async def _chat_facts(self) -> str:
        """What the chat may see.  No balances: on a free tier the provider may read this."""
        on, armed, problem = self._state_now()
        lines = [
            f"mode={self.plane.current_mode().value} auto_trading={'on' if on else 'off'} "
            f"armed={armed} blocked={problem or 'no'}",
            f"instruments: {', '.join(self.instruments)}",
            f"daily loss stop {self.rules.daily_loss_limit_pct}%, stops after "
            f"{self.rules.max_losses_in_a_row} losses in a row, Risk Engine can veto",
            "open positions:",
        ]
        lines += [
            f"{p['instrument']} qty={p['quantity']} avg={p['avg_price']} stop={p['stop_price']} "
            f"open_result={p['pnl']}"
            for p in self._positions()[0]
        ] or ["none"]
        lines.append("recent feed, newest first:")
        lines += [f"{f['who']}: {f['text']}" for f in list(self._feed)[:12]] or ["nothing yet"]
        for key in self.instruments[:3]:
            try:
                data = await self.market(key, self.account)
            except Exception:  # the chat answers without prices rather than not at all
                data = None
            if data is not None:
                lines.append(f"{key} bid={data.bid} ask={data.ask} last={data.last}")
                lines.append("recent closes: " + ", ".join(str(b.close) for b in data.bars[-12:]))
        return "\n".join(lines)

    def _usage(self) -> dict[str, Any]:
        brain = self._brain()
        if brain.meter is not None:
            return brain.meter.view()
        gateway = self.proposer.gateway
        return {
            "kind": "spend",
            "used": gateway.budget.used(self.plane.clock.now().date()).cost_usd,
            "limit": gateway.config.daily_cost_cap_usd,
        }

    def _key(self) -> tuple[Any, ...]:
        """Changes whenever a switch-on or an arming must stop counting."""
        history = self.plane.system.kill_holder.history
        state = self.plane.modes.state()
        return (self.plane.current_mode(), state.changed_at, history[-1] if history else None)

    def _problem(self) -> str | None:
        """Why the desk must not trade at all right now, switched on or not."""
        mode = self.plane.current_mode()
        if mode is Mode.LIVE and not self.rules.live:
            return "the bot is in live mode, and this desk is set up for practice money only"
        if self.plane.system.kill_holder.state is not KillSwitchState.ARMED:
            return "the kill switch is on"
        account = self.plane.accounts.get(self.account) if self.plane.accounts else None
        if account is None or account.mode is not mode:
            return f"{self.account} is not a {mode.value} account"
        limits = self.plane.system.effective_limits()
        for name, engine, desk in (
            ("daily loss limit", limits.max_daily_loss_pct, self.rules.daily_loss_limit_pct),
            ("risk per trade", limits.risk_per_trade_pct, self.rules.max_risk_per_trade_pct),
        ):
            if engine > desk:
                return (
                    f"the Risk Engine's {name} is {engine}% and this desk allows {desk}% at most. "
                    "Lower it on the main dashboard first"
                )
        day = self.plane.today()
        if any(
            s.daily_halt
            for s in (
                self.plane.system.breaker_state(day),
                self.plane.system.account_breaker_state(self.account, day),
            )
        ):
            return "today's loss limit has been hit, so there are no new trades until tomorrow"
        return None

    def _losing_streak(self) -> bool:
        need = self.rules.max_losses_in_a_row
        trades = self.plane.journal.trades(strategy_id=STRATEGY_ID, since=self._since)
        return len(trades) >= need and all(t.pnl_base.amount < 0 for t in trades[-need:])

    def _state_now(self) -> tuple[bool, bool, str | None]:
        """``(on, armed, problem)``, ending ON and arming first if something has ended them."""
        live = self.plane.current_mode() is Mode.LIVE
        problem = self._problem()
        if self._on is not None or self._armed is not None:
            key = self._key()
            why = None
            if (self._on or self._armed) != key:
                why = "the mode or the kill switch changed"
            elif self._losing_streak():
                why = f"{self.rules.max_losses_in_a_row} losses in a row"
            elif problem:
                why = problem
            if why:
                self._on = self._armed = None
                self._note("Desk", f"Auto trading is OFF: {why}.")
        armed = self._armed is not None
        return self._on is not None and (armed or not live), armed, problem

    @property
    def is_on(self) -> bool:
        return self._state_now()[0]

    def _positions(self) -> tuple[list[dict[str, Any]], Decimal | None]:
        """Open positions and their open result in the base currency (``None`` if any is unpriced)."""
        base = self.plane.system.base_currency
        rows: list[dict[str, Any]] = []
        total: Decimal | None = Decimal(0)
        for p in self.plane.positions():
            pnl = p.unrealized_pnl
            spec = self.plane.oms.spec_for(p.instrument_key)
            if pnl is not None and spec is not None:
                try:
                    ccy = spec.instrument.currency
                    if ccy != base:
                        fx = self.plane.oms.fx
                        pnl = (
                            fx.convert(Money(amount=pnl, currency=ccy), base).amount if fx else None
                        )
                except Exception:  # no fresh rate: show no number rather than a wrong one
                    pnl = None
            total = None if total is None or pnl is None else total + pnl
            rows.append(
                {
                    "instrument": p.instrument_key,
                    "quantity": p.quantity,
                    "avg_price": p.avg_price,
                    "mark_price": p.mark_price,
                    "stop_price": p.stop_price,
                    "pnl": pnl,
                }
            )
        return rows, total

    def state(self) -> dict[str, Any]:
        self._explain_closed()
        on, armed, problem = self._state_now()
        mode = self.plane.current_mode()
        positions, open_pnl = self._positions()
        day = self.plane.system.breaker_state(self.plane.today())
        brains = [
            {
                "key": b.key,
                "label": b.label,
                "model": b.model,
                "available": b.proposer is not None,
                "missing": b.missing,
            }
            for b in (self.brains.values() or [self._brain()])
        ]
        return {
            "mode": mode.value,
            "brain": self.rules.brain,
            "brains": brains,
            "usage": self._usage(),
            "chat": list(self.chat.history),
            "day_start_equity": day.day_start_equity,
            "engine_daily_loss_pct": self.plane.system.effective_limits().max_daily_loss_pct,
            "kill_switch": self.plane.system.kill_holder.state.value,
            "on": on,
            "armed": armed,
            "blocked": problem,
            "needs_arming": mode is Mode.LIVE and not armed and problem is None,
            "daily_loss_limit_pct": self.rules.daily_loss_limit_pct,
            "max_losses_in_a_row": self.rules.max_losses_in_a_row,
            "every_minutes": self.rules.every_minutes,
            "model": self.proposer.gateway.config.model_for(Role.PROPOSER),
            "instruments": self.instruments,
            "feed": list(self._feed),
            "positions": positions,
            "open_pnl": open_pnl,
            "currency": self.plane.system.base_currency,
        }

    # ------------------------------------------------------------------ the person's switch
    def _switch_on(self) -> None:
        self._on = self._key()
        self._next_look = self.plane.clock.now()
        self._note("You", "Switched auto trading ON.")

    def on(self, *, by: str, source: str) -> None:
        problem = self._problem()
        if problem:
            raise ControlError(f"not switched on: {problem}")
        live = self.plane.current_mode() is Mode.LIVE
        if live and not self._state_now()[1]:
            raise ControlError("not switched on: arm live trading with your code first")
        self.plane.record("hamza_on", by=by, source=source)
        if not live:
            self._since = self.plane.clock.now()
        self._switch_on()

    def arm(self, code: str, *, by: str, source: str) -> None:
        """A person allows real money, and switches on.  Nothing the AI does reaches this."""
        if self.plane.current_mode() is not Mode.LIVE:
            raise ControlError("there is nothing to arm: the bot is in paper mode")
        problem = self._problem()
        if problem:
            raise ControlError(f"not armed: {problem}")
        self.plane.confirm_person("hamza_arm", user=by, code=code, source=source)
        self._armed, self._since = self._key(), self.plane.clock.now()
        self._note("You", "Armed live trading.")
        self._switch_on()

    async def off(self, *, by: str, source: str) -> None:
        self._on = None  # first, so nothing new starts while the rest happens
        self.plane.record("hamza_off", by=by, source=source)
        self._note("You", "Switched auto trading OFF. Open positions keep their stops and targets.")
        await self._cancel_entries()

    async def disarm(self, *, by: str, source: str) -> None:
        self._armed = None
        await self.off(by=by, source=source)

    async def _cancel_entries(self, *, older_than: timedelta = timedelta(0)) -> None:
        """Cancel the desk's entries that have not filled.  Stops and targets are never touched."""
        oms, now = self.plane.oms, self.plane.clock.now()
        for kind in ("entry", "parent"):
            for meta, order in oms.store.orders_of_kind(kind):
                if (
                    meta.strategy_id != STRATEGY_ID
                    or order.status.is_terminal
                    or now - order.created_at < older_than
                ):
                    continue
                try:
                    await oms.cancel(meta.client_order_id)
                    self._note("Desk", f"Cancelled the unfilled {meta.instrument_key} order.")
                except Exception as exc:  # the person must know it may still fill
                    self._note(
                        "Desk",
                        f"Could not cancel the {meta.instrument_key} order "
                        f"({type(exc).__name__}). Check it on the main dashboard.",
                    )

    def _working(self, key: str) -> bool:
        if any(p.instrument_key == key and p.quantity for p in self.plane.oms.positions()):
            return True
        return any(
            meta.strategy_id == STRATEGY_ID
            and meta.instrument_key == key
            and not order.status.is_terminal
            for kind in ("entry", "parent")
            for meta, order in self.plane.oms.store.orders_of_kind(kind)
        )

    # ------------------------------------------------------------------ the loop
    def _explain_closed(self) -> None:
        for t in self.plane.journal.trades(strategy_id=STRATEGY_ID, since=self._started):
            if t.trade_id in self._told:
                continue
            self._told.add(t.trade_id)
            amount = t.pnl_base.amount
            self._note(
                "Desk",
                f"Closed {t.instrument_key}: {'profit' if amount >= 0 else 'loss'} of "
                f"{abs(amount):.2f} {t.pnl_base.currency} ({t.exit_reason}).",
            )

    async def tick(self) -> None:
        """Called often: apply the stops, tidy old orders, and look for a trade when due."""
        self._explain_closed()
        on = self.is_on  # also ends ON after a loss stop
        await self._cancel_entries(older_than=ENTRY_TTL if on else timedelta(0))
        now = self.plane.clock.now()
        if on and now >= self._next_look:
            self._next_look = now + timedelta(minutes=self.rules.every_minutes)
            await self.think()

    async def think(self) -> None:
        """One look at one instrument, and the trade if the Risk Engine passes it."""
        async with self._lock:
            if not self.is_on or not self.instruments:
                return
            switched = self._on
            key = self.instruments[self._next % len(self.instruments)]
            self._next += 1
            if self._working(key):
                self._note("Desk", f"Already in {key}, so no new trade for it.")
                return
            try:
                data = await self.market(key, self.account)
                if data is None:
                    self._note("Desk", f"No fresh prices for {key}.")
                    return
                out = await self.proposer.propose(data)
            except LlmQuota:
                self._next_look = self.plane.clock.now() + max(
                    QUOTA_WAIT, timedelta(minutes=self.rules.every_minutes)
                )
                self._note("Desk", "The AI's free quota is used up, so no new trades for now.")
                return
            except BudgetExhausted:
                self._note("Desk", "Today's AI budget is used up, so no new trades are looked for.")
                return
            except Exception as exc:  # AI or data feed failed: no trade, nothing else changes
                self._note("Desk", f"No look at {key}: {type(exc).__name__}.")
                return
            if switched is None or not self.is_on or self._on is not switched:
                return  # switched off while the AI was thinking
            if out.action != "propose":
                self._note(
                    "AI",
                    f"{key}: passed. {out.reason} ({self.proposer.last_model})",
                    model=self.proposer.last_model,
                )
                return
            assert out.side and out.entry and out.stop and out.target
            form = {
                "instrument_key": key,
                "side": out.side,
                "limit_price": str(out.entry),
                "stop_price": str(out.stop),
                "target_price": str(out.target),
            }
            try:
                await self._trade(form, out.reason, switched)
            except (ControlError, TicketError) as exc:
                self._note("Desk", f"{key}: not sent. {exc}")

    async def _trade(self, form: dict[str, str], reason: str, switched: tuple[Any, ...]) -> None:
        tickets = self.plane.tickets
        if tickets is None:
            raise ControlError("the trade ticket is not set up in this installation")
        key, side = form["instrument_key"], form["side"]
        result = tickets.preview(form, [self.account], user=_USER, idea=(STRATEGY_ID, reason))
        row = result["accounts"][0]
        if not result["ticket_id"]:
            self._note(
                "Risk Engine",
                f"Vetoed the {side} {key} idea: {row['plain'] or row['reason']} "
                f"{self.proposer.last_model}'s reason was: {reason}",
                model=self.proposer.last_model,
            )
            return
        basket = await self.plane.hamza_send(result["ticket_id"], by=_USER)
        leg = basket["legs"][0]
        if leg["outcome"] in ("rejected", "failed"):
            self._note("Desk", f"{key}: not sent. {leg['reason']}")
            return
        self._note(
            "Trade",
            f"{'Bought' if side == 'buy' else 'Sold'} {row['quantity']} {key} "
            f"({leg['outcome']}). Entry {form['limit_price']}, stop {form['stop_price']}, target "
            f"{form['target_price']}, about {row['risk_at_stop']} {row['currency']} at risk. "
            f"Why, from {self.proposer.last_model}: {reason}",
            model=self.proposer.last_model,
            trade={
                "side": side,
                "instrument": key,
                "quantity": row["quantity"],
                "outcome": leg["outcome"],
                "entry": form["limit_price"],
                "stop": form["stop_price"],
                "target": form["target_price"],
                "risk": row["risk_at_stop"],
                "currency": row["currency"],
                "reason": reason,
            },
        )
        self.plane.record(
            "hamza_trade",
            by=_USER,
            source="ai",
            instrument=key,
            side=side,
            reason=reason,
            model=self.proposer.last_model,
            **{k: form[k] for k in ("limit_price", "stop_price", "target_price")},
        )
        if self._on is not switched:  # switched off while it was being sent
            await self._cancel_entries()
