"""Currency codes and minor-unit exponents.

ISO 4217 codes are built in.  Crypto assets that are used as quote currencies are registered
explicitly; further codes can be added with :func:`register_currency` (for example by a rule
pack or broker adapter) but unknown codes are otherwise rejected, so a typo cannot silently
create a new "currency" (bug class #19).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated

from pydantic import BeforeValidator

__all__ = [
    "CurrencyCode",
    "is_known_currency",
    "minor_unit_step",
    "normalize_currency",
    "register_currency",
]

_ISO_4217 = [
    "AED",
    "AFN",
    "ALL",
    "AMD",
    "ANG",
    "AOA",
    "ARS",
    "AUD",
    "AWG",
    "AZN",
    "BAM",
    "BBD",
    "BDT",
    "BGN",
    "BHD",
    "BIF",
    "BMD",
    "BND",
    "BOB",
    "BRL",
    "BSD",
    "BTN",
    "BWP",
    "BYN",
    "BZD",
    "CAD",
    "CDF",
    "CHF",
    "CLP",
    "CNY",
    "COP",
    "CRC",
    "CUP",
    "CVE",
    "CZK",
    "DJF",
    "DKK",
    "DOP",
    "DZD",
    "EGP",
    "ERN",
    "ETB",
    "EUR",
    "FJD",
    "FKP",
    "GBP",
    "GEL",
    "GHS",
    "GIP",
    "GMD",
    "GNF",
    "GTQ",
    "GYD",
    "HKD",
    "HNL",
    "HTG",
    "HUF",
    "IDR",
    "ILS",
    "INR",
    "IQD",
    "IRR",
    "ISK",
    "JMD",
    "JOD",
    "JPY",
    "KES",
    "KGS",
    "KHR",
    "KMF",
    "KPW",
    "KRW",
    "KWD",
    "KYD",
    "KZT",
    "LAK",
    "LBP",
    "LKR",
    "LRD",
    "LSL",
    "LYD",
    "MAD",
    "MDL",
    "MGA",
    "MKD",
    "MMK",
    "MNT",
    "MOP",
    "MRU",
    "MUR",
    "MVR",
    "MWK",
    "MXN",
    "MYR",
    "MZN",
    "NAD",
    "NGN",
    "NIO",
    "NOK",
    "NPR",
    "NZD",
    "OMR",
    "PAB",
    "PEN",
    "PGK",
    "PHP",
    "PKR",
    "PLN",
    "PYG",
    "QAR",
    "RON",
    "RSD",
    "RUB",
    "RWF",
    "SAR",
    "SBD",
    "SCR",
    "SDG",
    "SEK",
    "SGD",
    "SHP",
    "SLE",
    "SOS",
    "SRD",
    "SSP",
    "STN",
    "SVC",
    "SYP",
    "SZL",
    "THB",
    "TJS",
    "TMT",
    "TND",
    "TOP",
    "TRY",
    "TTD",
    "TWD",
    "TZS",
    "UAH",
    "UGX",
    "USD",
    "UYU",
    "UZS",
    "VES",
    "VND",
    "VUV",
    "WST",
    "XAF",
    "XCD",
    "XOF",
    "XPF",
    "YER",
    "ZAR",
    "ZMW",
    "ZWG",
]

# ISO minor-unit exponents that differ from the default of 2.
_EXPONENT_OVERRIDES: dict[str, int] = {
    **dict.fromkeys(
        [
            "BIF",
            "CLP",
            "DJF",
            "GNF",
            "ISK",
            "JPY",
            "KMF",
            "KRW",
            "PYG",
            "RWF",
            "UGX",
            "VND",
            "VUV",
            "XAF",
            "XOF",
            "XPF",
        ],
        0,
    ),
    **dict.fromkeys(["BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"], 3),
}

# Crypto assets commonly used as quote/settlement currencies.  8 places covers BTC-style units.
_CRYPTO = ["BTC", "ETH", "USDT", "USDC", "BNB", "SOL", "XRP", "DAI", "BUSD", "EURT"]

_EXPONENTS: dict[str, int] = {code: _EXPONENT_OVERRIDES.get(code, 2) for code in _ISO_4217}
_EXPONENTS.update(dict.fromkeys(_CRYPTO, 8))


def register_currency(code: str, exponent: int) -> None:
    """Register a non-ISO currency/asset code (``exponent`` = number of minor-unit decimals)."""
    code = code.strip().upper()
    if not (2 <= len(code) <= 10) or not code.isalnum():
        raise ValueError(f"invalid currency code: {code!r}")
    if not 0 <= exponent <= 18:
        raise ValueError("exponent must be between 0 and 18")
    _EXPONENTS[code] = exponent


def is_known_currency(code: str) -> bool:
    return code in _EXPONENTS


def normalize_currency(value: object) -> str:
    """Upper-case and validate a currency code; raise for unknown codes."""
    if not isinstance(value, str):
        raise ValueError(f"currency must be a string, got {type(value).__name__}")
    code = value.strip().upper()
    if code not in _EXPONENTS:
        raise ValueError(f"unknown currency code: {value!r}")
    return code


def minor_unit_step(code: str) -> Decimal:
    """The smallest unit of ``code`` as a Decimal, e.g. ``Decimal("0.01")`` for USD."""
    return Decimal(1).scaleb(-_EXPONENTS[normalize_currency(code)])


CurrencyCode = Annotated[str, BeforeValidator(normalize_currency)]
