"""Execution (SPEC §9): the only code that talks to broker adapters.

* ``OrderManager.submit`` is the single entry point and verifies the Risk Engine's approval token.
* Every state transition is persisted before its side effect (write-ahead); an ambiguous send is
  resolved by asking the broker, never by resending blindly.
* Protective stops always track the filled quantity; positions are reconciled with the broker and
  rebuilt after a crash before any new signal is accepted.
"""

from bot.oms.config import OmsConfig
from bot.oms.killswitch import OmsKillSwitch
from bot.oms.manager import OrderManager
from bot.oms.recovery import accept_broker_position, reconcile_adapter, run_cycle, startup_recovery
from bot.oms.sessions import SessionWatcher

__all__ = [
    "OmsConfig",
    "OmsKillSwitch",
    "OrderManager",
    "SessionWatcher",
    "accept_broker_position",
    "reconcile_adapter",
    "run_cycle",
    "startup_recovery",
]
