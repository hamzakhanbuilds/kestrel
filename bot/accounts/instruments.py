"""One instrument, several accounts (Task 9, Phase 1.5).

The canonical id of an instrument is its ``Instrument.key`` (the same everywhere in the system).  Each account's broker lists it with
its own symbol token, lot size, multiplier, tick table and contract type.  ``AccountInstrumentMap`` answers, per account: can I
trade this here, under what symbol and lot, and what differs from the other accounts?  Anything an account's broker does not list is
*unavailable*, with a reason; it is never guessed from another broker's listing.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal

from bot.core.instruments import InstrumentSpec

__all__ = ["AccountInstrumentMap", "Availability"]


@dataclass(frozen=True)
class Availability:
    account_id: str
    key: str
    available: bool
    reason: str | None = None
    symbol: str | None = None
    token: str | None = None
    lot_size: Decimal | None = None
    multiplier: Decimal | None = None
    contract_type: str | None = (
        None  # the asset class: a CFD and a future for the same index are shown as different
    )


class AccountInstrumentMap:
    def __init__(
        self,
        listings: Mapping[str, Iterable[InstrumentSpec]],
        broker_of: Mapping[str, str] | None = None,
    ) -> None:
        """``listings``: account id -> the specs its broker lists (its instrument master)."""
        self._specs: dict[str, dict[str, InstrumentSpec]] = {
            account: {s.instrument.key: s for s in specs} for account, specs in listings.items()
        }
        self._broker_of = dict(broker_of or {})

    def accounts(self) -> list[str]:
        return sorted(self._specs)

    def spec(self, key: str, account_id: str) -> InstrumentSpec | None:
        return self._specs.get(account_id, {}).get(key)

    def resolve(self, key: str, account_id: str) -> Availability:
        if account_id not in self._specs:
            return Availability(
                account_id, key, False, "this account's instrument list has not loaded"
            )
        spec = self._specs[account_id].get(key)
        if spec is None:
            return Availability(account_id, key, False, "this broker doesn't list this instrument")
        if not spec.is_tradable:
            return Availability(
                account_id, key, False, "this broker lists it but it is not tradable now"
            )
        token = spec.tokens.get(self._broker_of.get(account_id, ""), None)
        return Availability(
            account_id,
            key,
            True,
            symbol=spec.instrument.symbol,
            token=token,
            lot_size=spec.lot_size,
            multiplier=spec.multiplier,
            contract_type=spec.instrument.asset_class.value,
        )

    def availability(self, key: str) -> list[Availability]:
        return [self.resolve(key, account) for account in self.accounts()]

    def differences(self, key: str) -> list[str]:
        """Plain sentences about how the accounts differ for this instrument (lot size, multiplier, contract type)."""
        listed = [a for a in self.availability(key) if a.available]
        notes: list[str] = []
        for label, values in (
            ("lot size", {a.account_id: a.lot_size for a in listed}),
            ("contract multiplier", {a.account_id: a.multiplier for a in listed}),
            ("contract type", {a.account_id: a.contract_type for a in listed}),
        ):
            distinct = {v for v in values.values() if v is not None}
            if len(distinct) > 1:
                detail = ", ".join(f"{acct}: {value}" for acct, value in sorted(values.items()))
                notes.append(f"The {label} differs between accounts ({detail}).")
        return notes
