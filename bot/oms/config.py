"""OMS configuration (all times/limits are config, not code)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["OmsConfig"]


class OmsConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # retries (bug class #2): only for sends that definitely did not reach the broker
    max_send_attempts: int = Field(default=3, ge=1, le=6)
    backoff_base: timedelta = timedelta(milliseconds=200)
    backoff_cap: timedelta = timedelta(seconds=10)
    status_query_attempts: int = Field(default=4, ge=1, le=10)
    absent_confirmations: int = Field(default=2, ge=1, le=5)  # "not found" answers before a resend

    # per-adapter circuit breaker
    circuit_failures: int = Field(default=5, ge=1)
    circuit_window: timedelta = timedelta(seconds=60)
    circuit_cooldown: timedelta = timedelta(seconds=30)

    # smart handling
    market_entries: Literal["reject", "allow"] = (
        "reject"  # market orders only for exits/kill switch
    )
    max_adv_fraction: Decimal | None = Decimal(
        "0.05"
    )  # entry slices never exceed this share of ADV
    max_slices: int = Field(default=200, ge=1)  # more child orders than this: refuse the order
    slice_delay: timedelta = timedelta(0)
    chase_after: timedelta = timedelta(seconds=20)
    chase_max_attempts: int = Field(default=2, ge=0, le=10)

    # protective stops
    prefer_native_stops: bool = True
    stop_heartbeat_max_silence: timedelta = timedelta(seconds=10)
    cancel_protective_on_freeze: bool = False  # Freeze keeps stops alive; Flatten removes them

    # reconciliation / recovery
    reconcile_interval: timedelta = timedelta(seconds=45)
    orphan_policy: Literal["adopt", "cancel"] = "cancel"
    flatten_unprotected_on_start: bool = True
    fill_recovery_overlap: timedelta = timedelta(minutes=5)

    # session behaviour
    mis_exit_buffer: timedelta = timedelta(minutes=10)
    expiry_close_days: int = Field(default=1, ge=0, le=30)
    physical_settlement_close_days: int = Field(default=2, ge=0, le=30)  # India stock F&O
    token_alert_before: tuple[timedelta, ...] = (timedelta(hours=1), timedelta(minutes=15))
    token_block_before: timedelta = timedelta(minutes=5)
