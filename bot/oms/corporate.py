"""Corporate actions in the OMS (bug class #20): rescale positions and protective stops on splits and bonuses.

An unadjusted 2-for-1 split looks like a 50 % crash.  Left alone, a resting stop would fire and the position quantity would no
longer match the broker's.  On a split or bonus the OMS therefore, for every adapter holding the instrument:

1. records the action as applied (write-ahead) so it is never applied twice;
2. scales the position (quantity × factor, rounded **down** to the quantity step, with an alert if a fraction is paid in cash)
   and its average price (× 1/factor);
3. scales the stop and target prices, rounding the stop to a tick in the direction that makes it fire earlier, never later;
4. re-syncs protection, so a native stop at the broker is resized or replaced.

Dividends and rights change no quantity: they raise an alert, because brokers differ in whether they adjust resting stops.
If anything is inconsistent the OMS alerts.  Reconciliation then compares quantities with the broker and blocks the adapter
on any mismatch.
"""

from __future__ import annotations

from decimal import ROUND_DOWN, Decimal
from typing import TYPE_CHECKING

from bot.core.enums import Side
from bot.core.instruments import InstrumentSpec
from bot.core.journal import EventType, NewEvent
from bot.core.ticks import TickTable
from bot.data.corporate_actions import ActionType, CorporateAction
from bot.oms.store import ProtectionRow
from bot.risk.alerts import AlertLevel

if TYPE_CHECKING:
    from bot.oms.manager import OrderManager

__all__ = ["apply_corporate_action"]


def _state_key(action: CorporateAction) -> str:
    return f"oms.corporate_action.{action.instrument_key}.{action.action_type.value}.{action.ex_date.isoformat()}"


def _floor_to_step(qty: Decimal, step: Decimal) -> Decimal:
    sign = Decimal(1) if qty >= 0 else Decimal(-1)
    units = (abs(qty) / step).to_integral_value(rounding=ROUND_DOWN)
    return sign * units * step


def _tick_table(m: OrderManager, spec: InstrumentSpec | None) -> TickTable | None:
    if spec is None:
        return None
    if spec.tick_table is not None:
        return spec.tick_table
    pack = (
        m.registry.pack_for_exchange(spec.instrument.exchange) if m.registry is not None else None
    )
    return pack.tick_table(spec) if pack is not None else None


async def apply_corporate_action(m: OrderManager, action: CorporateAction) -> list[str]:
    """Apply ``action`` to every adapter's position in the instrument.  Returns the adapters adjusted (idempotent)."""
    key = action.instrument_key
    marker = _state_key(action)
    if m.journal.get_state(marker) is not None:
        return []
    if action.action_type not in (ActionType.SPLIT, ActionType.BONUS):
        m.journal.put_state(marker, {"applied": False, "type": action.action_type.value})
        level = AlertLevel.WARNING if action.action_type is ActionType.RIGHTS else AlertLevel.INFO
        m.alert(
            level,
            "oms.corporate_action",
            f"{action.action_type.value} on {key} ex {action.ex_date}: positions unchanged; check whether the broker "
            "adjusted resting stops"
            + (
                "; rights need a manual decision" if action.action_type is ActionType.RIGHTS else ""
            ),
        )
        return []
    holders = [
        a for a in m.handles if (p := m.store.position(a, key)) is not None and p.quantity != 0
    ]
    m.journal.put_state(
        marker, {"applied": True, "adapters": holders}
    )  # write-ahead: never applied twice
    factor, price_factor = action.quantity_factor, action.price_factor()
    spec = m.spec_for(key)
    step = spec.quantity_step if spec is not None else Decimal(1)
    done: list[str] = []
    for adapter in holders:
        async with m.locks.hold(adapter, key):
            pos = m.store.position(adapter, key)
            if pos is None or pos.quantity == 0:
                continue
            raw = pos.quantity * factor
            new_qty = _floor_to_step(raw, step)
            if new_qty != raw:
                m.alert(
                    AlertLevel.WARNING,
                    "oms.corporate_action_fraction",
                    f"{key}: {action.action_type.value} gives {raw}; holding {new_qty}, the fraction is usually paid in cash",
                    adapter=adapter,
                )
            now = m.clock.now()
            m.store.set_position(
                adapter,
                key,
                new_qty,
                pos.avg_price * price_factor,
                strategy_id=pos.strategy_id,
                product=pos.product,
                now=now,
            )
            prot = m.store.protection(adapter, key)
            if prot is not None:
                closing = Side.SELL if new_qty > 0 else Side.BUY
                stop = prot.stop_price * price_factor
                target = prot.target_price * price_factor if prot.target_price is not None else None
                ticks = _tick_table(m, spec)
                if ticks is not None:
                    stop = ticks.round_for_side(stop, closing)  # fires earlier, never later
                    if target is not None:
                        target = ticks.round_for_side(target, closing)
                else:
                    m.alert(
                        AlertLevel.WARNING,
                        "oms.corporate_action_ticks",
                        f"{key}: no tick table to round the rescaled stop {stop}; the broker may refuse it "
                        "(protection then falls back to a synthetic stop)",
                        adapter=adapter,
                    )
                m.store.save_protection(
                    ProtectionRow(
                        **{
                            **prot.__dict__,
                            "stop_price": stop,
                            "target_price": target,
                            "quantity": abs(new_qty),
                            "updated_at": now,
                        }
                    )
                )
            await m.protection.sync(adapter, key)
            done.append(adapter)
    m.journal.append(
        NewEvent(
            event_type=EventType.CORPORATE_ACTION,
            entity_type="instrument",
            entity_id=key,
            payload={"action": action.model_dump(mode="json"), "adapters": done},
        )
    )
    m.alert(
        AlertLevel.WARNING,
        "oms.corporate_action",
        f"{action.action_type.value} {action.ratio_new}:{action.ratio_old} on {key}: positions and stops rescaled "
        f"on {', '.join(done) or 'no adapter'}; reconciliation will confirm against the broker",
    )
    return done
