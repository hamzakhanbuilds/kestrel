"""The control plane's views and changes for broker accounts.

Split out of ``bot.interfaces.service``.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from bot.accounts import AccountError, AccountRegistry, AccountStatus
from bot.interfaces.tickets import basket_view
from bot.risk.switch_state import KillSwitchState

if TYPE_CHECKING:  # the desk imports this module
    pass
from bot.interfaces.service_core import PlaneCore
from bot.interfaces.service_types import _ZERO, ControlError, FeatureUnavailableError


class PlaneAccounts(PlaneCore):
    """The control plane's views and changes for broker accounts."""

    async def accounts_overview(self) -> dict[str, Any]:
        """Every account as a card, and the combined total of the verified ones (Task 9).

        An account that is not verified (reconciliation flag, connection down, equity unreadable or stale FX) is shown with the
        reason and left out of the combined figures; it is never silently dropped and never guessed.
        """
        registry = self.accounts
        if registry is None:
            raise ControlError("accounts are not set up")
        base, day = self.system.base_currency, self._day()
        states = {b.name: b for b in self.brokers()}
        several = len(registry.enabled()) > 1
        cards: list[dict[str, Any]] = []
        combined = _ZERO
        counted = 0
        for account in registry.all():
            handle = self.oms.handles.get(account.account_id)
            link = states.get(account.account_id)
            flag = self.system.reconciliation.reason(account.account_id)
            card: dict[str, Any] = {
                "account_id": account.account_id,
                "display_name": account.display_name,
                "broker": account.broker,
                "color": account.color,
                "mode": account.mode.value,
                "status": account.status.value,
                "connection": link.state if link else "unknown",
                "kill_switch": self.system.kill_holder.account_state(account.account_id).value,
                "positions": len(self.oms.positions(account.account_id)),
                "currency": None,
                "equity": None,
                "equity_base": None,
                "change_today_base": None,
                "verified": False,
                "reason": None,
            }
            try:
                if handle is None:
                    raise ControlError(
                        "this account is not connected in this run (restart the bot to bring it online)"
                    )
                summary = await handle.call(handle.adapter.account_summary, op="account_summary")
                card["currency"], card["equity"] = summary.equity.currency, summary.equity.amount
                money = summary.equity
                if money.currency != base:
                    if self.oms.fx is None:
                        raise ControlError(
                            "no exchange rate to convert this account to the base currency"
                        )
                    money = self.oms.fx.convert(money, base)
                card["equity_base"] = money.amount
                board = (
                    self.system.engine.account_breakers(account.account_id)
                    if several
                    else self.system.breakers
                )
                start = board.state(day).day_start_equity
                if start is not None:
                    card["change_today_base"] = money.amount - start
            except Exception as exc:  # unreadable: shown with the reason, kept out of the total
                card["reason"] = str(exc) or type(exc).__name__
            if card["reason"] is None and flag:
                card["reason"] = f"its positions don't match the broker's: {flag}"
            if card["reason"] is None and account.status.value != "connected":
                card["reason"] = f"status: {account.status.value.replace('_', ' ')}"
            if card["reason"] is None and link is not None and link.state != "connected":
                card["reason"] = link.detail or link.state.replace("_", " ")
            card["verified"] = card["reason"] is None and card["equity_base"] is not None
            if card["verified"]:
                combined += card["equity_base"]
                counted += 1
            cards.append(card)
        exposure = self._exposure_by_instrument(base)
        for card in cards:
            mine = [
                h
                for row in exposure
                for h in row["holders"]
                if h["account_id"] == card["account_id"]
            ]
            gross = sum(
                (abs(Decimal(h["notional_base"])) for h in mine if h["notional_base"] is not None),
                _ZERO,
            )
            card["gross_exposure_base"] = gross
            equity = card["equity_base"]
            card["gross_exposure_x"] = (gross / equity) if equity else None
            change, start = (
                card["change_today_base"],
                (equity - card["change_today_base"])
                if equity is not None and card["change_today_base"] is not None
                else None,
            )
            card["daily_loss_pct"] = (
                (-change / start * 100)
                if change is not None and start and change < 0
                else _ZERO
                if change is not None
                else None
            )
        verified = [c for c in cards if c["verified"]]
        portfolio_gross = sum((c["gross_exposure_base"] for c in verified), _ZERO)
        known_change = [
            c["change_today_base"] for c in verified if c["change_today_base"] is not None
        ]
        portfolio_change = sum(known_change, _ZERO)
        portfolio_start = combined - portfolio_change if counted else _ZERO
        return {
            "base_currency": base,
            "mode": self.modes.current.value,
            "exposure": exposure,
            "portfolio": {
                "gross_exposure_base": portfolio_gross,
                "gross_exposure_x": (portfolio_gross / combined) if counted and combined else None,
                "change_today_base": portfolio_change if known_change else None,
                "daily_loss_pct": (-portfolio_change / portfolio_start * 100)
                if counted and portfolio_start and portfolio_change < 0
                else _ZERO,
                "limits": self._portfolio_limits(),
            },
            "accounts": cards,
            "combined": {
                "equity_base": combined if counted else None,
                "accounts_counted": counted,
                "accounts_total": len(cards),
                "excluded": [c["account_id"] for c in cards if not c["verified"]],
                "note": None
                if counted == len(cards)
                else "Some accounts are left out of the total until they are verified.",
            },
            "as_of": self.clock.now(),
        }

    # ---- one account (Task 9, Phase 6.5)
    def _registry(self) -> AccountRegistry:
        if self.accounts is None:
            raise FeatureUnavailableError("accounts are not set up")
        return self.accounts

    async def account_detail(self, account_id: str) -> dict[str, Any]:
        registry = self._registry()
        try:
            account = registry.get(account_id)
        except AccountError as exc:
            raise ControlError(str(exc)) from exc
        overview = await self.accounts_overview()
        card = next(c for c in overview["accounts"] if c["account_id"] == account_id)
        handle = self.oms.handles.get(account_id)
        return {
            **card,
            "attestation": account.owner_attestation.model_dump(mode="json")
            if account.owner_attestation
            else None,
            "created_at": account.created_at,
            "strategies": [
                {"strategy_id": a.strategy_id, "weight": a.weight}
                for a in account.strategy_assignments
            ],
            "routing_tags": list(account.routing_tags),
            "reconciliation": self.system.reconciliation.reason(account_id) or "matches the broker",
            "session": (
                f"login needed: {handle.blocked_reason}"
                if handle is not None and handle.blocked_reason
                else "this broker does not report when its login expires"
                if handle is not None
                else "not connected in this run"
            ),
            "exposure": [
                r
                for r in overview["exposure"]
                if any(h["account_id"] == account_id for h in r["holders"])
            ],
            "portfolio_limits": overview["portfolio"]["limits"],
            "baskets": [
                b
                for b in self.baskets_recent()
                if any(leg["account_id"] == account_id for leg in b["legs"])
            ][:10],
            "performance": self.performance_by_account().get(account_id),
        }

    def performance_by_account(self) -> dict[str, dict[str, Any]]:
        """Closed trades per account: count, realized result, costs and slippage in the base currency, as measured, so
        brokers' costs can be compared.  Trades recorded before accounts existed are filed under ""."""
        out: dict[str, dict[str, Any]] = {}
        for t in self.journal.trades():
            row = out.setdefault(
                t.account_id or "",
                {
                    "trades": 0,
                    "realized_base": _ZERO,
                    "costs_base": _ZERO,
                    "slippage_base": _ZERO,
                    "currency": t.pnl_base.currency,
                },
            )
            row["trades"] += 1
            row["realized_base"] += t.pnl_base.amount
            row["costs_base"] += t.costs.amount
            if t.slippage is not None and t.slippage.currency == t.pnl_base.currency:
                row["slippage_base"] += t.slippage.amount
        return out

    def account_update(
        self,
        account_id: str,
        *,
        by: str,
        source: str,
        display_name: str | None = None,
        color: str | None = None,
        routing_tags: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        registry = self._registry()
        self._audit("account_update", by, source, account=account_id)
        try:
            if display_name is not None or color is not None:
                current = registry.get(account_id)
                registry.rename(account_id, display_name or current.display_name, color)  # type: ignore[arg-type]
            if routing_tags is not None:
                registry.set_routing_tags(account_id, routing_tags)
            return registry.get(account_id).model_dump(mode="json")
        except (AccountError, ValueError) as exc:
            raise ControlError(str(exc).splitlines()[0]) from exc

    def account_assign(
        self, account_id: str, strategy_id: str, weight: Decimal | None, *, by: str, source: str
    ) -> dict[str, Any]:
        registry = self._registry()
        self._audit(
            "account_assign",
            by,
            source,
            account=account_id,
            strategy=strategy_id,
            weight=str(weight),
        )
        known = {sid for sid, _ in self.strategies()}
        try:
            if weight is None or weight == 0:
                registry.unassign_strategy(account_id, strategy_id)
            elif strategy_id not in known:
                raise ControlError(f"unknown strategy {strategy_id!r}")
            else:
                registry.assign_strategy(account_id, strategy_id, weight)
            return registry.get(account_id).model_dump(mode="json")
        except (AccountError, ValueError) as exc:
            raise ControlError(str(exc).splitlines()[0]) from exc

    async def account_disable(
        self, account_id: str, *, by: str, source: str, confirm_open_positions: bool = False
    ) -> dict[str, Any]:
        """Disconnect an account: no new orders go there.  Open positions are NOT closed: their stops stay where the broker
        holds them.  With positions open this needs an explicit confirmation."""
        registry = self._registry()
        held = [p for p in self.oms.positions(account_id) if p.quantity != 0]
        if held and not confirm_open_positions:
            raise ControlError(
                f"{account_id} has {len(held)} open position(s). Disconnecting stops new orders there but does not close them; "
                "their protective stops stay at the broker. Confirm to go ahead, or flatten the account first."
            )
        self._audit("account_disable", by, source, account=account_id, open_positions=len(held))
        report = await self.kill.freeze_scope(
            "account", account_id, "account disconnected", f"{source}:{by}"
        )
        try:
            registry.set_status(account_id, AccountStatus.DISABLED)
        except AccountError as exc:
            raise ControlError(str(exc)) from exc
        return {
            "account_id": account_id,
            "status": "disabled",
            "open_positions": len(held),
            "freeze": report,
        }

    def account_enable(self, account_id: str, *, by: str, source: str) -> dict[str, Any]:
        registry = self._registry()
        self._audit("account_enable", by, source, account=account_id)
        try:
            registry.set_status(
                account_id, AccountStatus.CONNECTED
            )  # counts against the licence again
        except AccountError as exc:
            raise ControlError(str(exc)) from exc
        held = self.system.kill_holder.account_state(account_id)
        return {
            "account_id": account_id,
            "status": "connected",
            "note": None
            if held is KillSwitchState.ARMED
            else "Trading there is still stopped by the kill switch: re-arm it with your authenticator code.",
        }

    def _portfolio_limits(self) -> dict[str, Any]:
        limits = self.system.effective_limits()
        return {
            "max_daily_loss_pct": limits.max_daily_loss_pct,
            "max_gross_exposure_x": limits.max_gross_exposure,
            "max_drawdown_pct": limits.max_drawdown_pct,
        }

    def _exposure_by_instrument(self, base: str) -> list[dict[str, Any]]:
        """Where each instrument is held, account by account, in the base currency (marks from the last quote).  A row is marked
        ``opposite`` when one account is long and another short the same thing: an accidental hedge that costs fees twice."""
        rows: dict[str, dict[str, Any]] = {}
        for p in self.oms.positions():
            if p.quantity == 0:
                continue
            spec = self.oms.spec_for(p.instrument_key)
            quote = self.oms.quotes.get(p.instrument_key)
            mark = (quote.reference_price if quote is not None else None) or p.avg_price
            notional: Decimal | None = None
            if spec is not None:
                local = spec.notional(mark, p.quantity)
                try:
                    money = local if local.currency == base else self.oms.fx.convert(local, base)
                    notional = money.amount
                except Exception:
                    notional = None  # no rate: shown as unknown, never guessed
            row = rows.setdefault(
                p.instrument_key,
                {
                    "instrument": p.instrument_key,
                    "net_base": _ZERO,
                    "holders": [],
                    "opposite": False,
                    "complete": True,
                },
            )
            row["holders"].append(
                {"account_id": p.adapter, "quantity": p.quantity, "notional_base": notional}
            )
            if notional is None:
                row["complete"] = False
            else:
                row["net_base"] += notional
        for row in rows.values():
            signs = {h["quantity"] > 0 for h in row["holders"]}
            row["opposite"] = len(signs) > 1
        return sorted(rows.values(), key=lambda r: -abs(r["net_base"]))

    def baskets_recent(self) -> list[dict[str, Any]]:
        if self.baskets is None:
            return []
        return [basket_view(b) for b in self.baskets.recent()[:30]]
