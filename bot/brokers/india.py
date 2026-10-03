"""Helpers shared by the Indian broker adapters (SEBI retail-algo era).

* India has no daylight saving: a fixed +05:30 offset is exact (zone data stays in ``bot.markets``).
* Sessions/tokens expire at a fixed IST time every day; the customer logs in (we never store or
  automate a broker password).
* Instrument masters differ per broker; each adapter parses its own file into the neutral arguments
  of :func:`make_spec`.

Compliance note common to all of them (SEBI retail algo framework): orders must come from a
whitelisted static IP where the broker requires it, the exchange algo/strategy id is attached by the
broker or via a documented field (see each adapter's doc), and the platform must stay below the
exchange order-per-second threshold; the OMS slices and rate-limits accordingly.
"""

from __future__ import annotations

import base64
import json
import re
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation

from bot.core.decimals import to_decimal
from bot.core.enums import AssetClass, OptionType
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.ticks import TickTable

__all__ = ["IST", "jwt_expiry", "make_spec", "next_daily_expiry", "parse_broker_time", "parse_ist"]

IST = timezone(timedelta(hours=5, minutes=30))
_MIC = {
    "NSE": "XNSE",
    "BSE": "XBOM",
    "MCX": "XMCX",
    "NFO": "XNSE",
    "BFO": "XBOM",
    "CDS": "XNSE",
    "BCD": "XBOM",
}


def jwt_expiry(jwt: str) -> datetime | None:
    """The ``exp`` claim of a JWT (UTC), or ``None`` if it cannot be read (the token is not verified here)."""
    try:
        payload = jwt.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return datetime.fromtimestamp(int(claims["exp"]), UTC)
    except (IndexError, ValueError, KeyError, TypeError):
        return None


def next_daily_expiry(issued_at: datetime, at: time) -> datetime:
    """The next ``at`` (IST wall clock) strictly after ``issued_at``, as UTC."""
    local = issued_at.astimezone(IST)
    expiry = datetime.combine(local.date(), at, tzinfo=IST)
    if expiry <= local:
        expiry += timedelta(days=1)
    return expiry.astimezone(UTC)


def parse_ist(value: str | int | float | Decimal) -> datetime:
    """IST wall-clock text (``YYYY-MM-DD HH:MM:SS`` / ISO), ISO with an offset, or epoch seconds/ms."""
    if isinstance(value, int | float | Decimal) or str(value).replace(".", "", 1).isdigit():
        n = Decimal(str(value))
        seconds = n / 1000 if n > Decimal("1e11") else n
        return datetime.fromtimestamp(float(seconds), UTC)
    text = str(value).strip().replace(" ", "T", 1).replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=IST)).astimezone(UTC)


def parse_broker_time(value: str, now: datetime) -> datetime:
    """SmartAPI times: ``01-Oct-2026 20:30:00`` (IST), ``HH:MM:SS`` (today, IST) or ISO."""
    text = value.strip()
    for fmt in ("%d-%b-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=IST).astimezone(UTC)
        except ValueError:
            continue
    if re.fullmatch(r"\d{2}:\d{2}:\d{2}", text):
        return datetime.combine(
            now.astimezone(IST).date(), time.fromisoformat(text), tzinfo=IST
        ).astimezone(UTC)
    return parse_ist(text)


def make_spec(
    *,
    broker: str,
    exchange: str,
    itype: str,
    symbol: str,
    as_of: date,
    native_key: str,
    native_id: str,
    name: str | None = None,
    underlying: str | None = None,
    lot: str | Decimal | int = 1,
    tick: str | Decimal | None = None,
    expiry: date | None = None,
    strike: str | Decimal | None = None,
    freeze: str | Decimal | None = None,
) -> InstrumentSpec | None:
    """An :class:`InstrumentSpec` from broker-neutral fields; ``None`` for anything we cannot describe.

    ``exchange`` is the broker's venue name (NSE/BSE/NFO/BFO/MCX...); ``itype`` is ``EQ``, ``FUT``,
    ``CE`` or ``PE``.  Prices are in rupees; lot, tick and freeze quantity come from the broker's own file.
    """
    mic = _MIC.get(exchange.upper())
    if mic is None or not symbol:
        return None
    try:
        lot_size = to_decimal(lot)
        tick_table = (
            TickTable.flat(str(tick)) if tick not in (None, "") and Decimal(str(tick)) > 0 else None
        )
        freeze_qty = to_decimal(freeze) if freeze not in (None, "", 0, "0") else None
        strike_d = to_decimal(strike) if strike not in (None, "") else None
    except (ValueError, InvalidOperation):
        return None
    if lot_size <= 0:
        return None
    if freeze_qty is not None and freeze_qty < lot_size:
        freeze_qty = None
    if itype == "EQ":
        inst = Instrument(
            symbol=symbol, exchange=mic, asset_class=AssetClass.EQUITY, currency="INR"
        )
    elif itype == "FUT" and expiry is not None:
        inst = Instrument(
            symbol=symbol,
            exchange=mic,
            asset_class=AssetClass.FUTURE,
            currency="INR",
            underlying=underlying,
            expiry=expiry,
        )
    elif itype in ("CE", "PE") and expiry is not None and strike_d is not None and strike_d > 0:
        inst = Instrument(
            symbol=symbol,
            exchange=mic,
            asset_class=AssetClass.OPTION,
            currency="INR",
            underlying=underlying,
            expiry=expiry,
            strike=strike_d,
            option_type=OptionType.CALL if itype == "CE" else OptionType.PUT,
        )
    else:
        return None
    return InstrumentSpec(
        instrument=inst,
        name=name,
        lot_size=lot_size,
        tick_table=tick_table,
        freeze_quantity=freeze_qty,
        tokens={native_key: native_id},
        allows_short=True,
        as_of=as_of,
        source=broker,
    )
