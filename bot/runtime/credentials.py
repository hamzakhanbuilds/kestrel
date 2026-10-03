"""Turning a broker entry in ``config.yaml`` plus the secrets chain into adapter constructor arguments.

Every adapter documents what it needs in its constructor: required parameters (an API key id, an account number) and ``Secret``
parameters (the secret itself, a session token).  This module reads that signature, takes non-secret values from the broker's
``options`` in the config, and everything else from the secrets chain under the name ``<broker name>.<parameter>`` (for the
environment: ``BOT_SECRET_<BROKER>_<PARAMETER>``).  A missing credential is reported *by name*, so the customer knows exactly
what to set, and the message never contains a value.
"""

from __future__ import annotations

import inspect
from datetime import timedelta
from decimal import Decimal
from typing import Any

from bot.brokers.registry import AdapterRegistry
from bot.core.config import BrokerSettings
from bot.core.secrets import SecretsProvider

__all__ = [
    "CredentialError",
    "CredentialSpec",
    "build_adapter_kwargs",
    "credential_specs",
    "secret_name",
]


class CredentialError(RuntimeError):
    """A broker's configuration or credentials are incomplete.  The message names what is missing."""


class CredentialSpec:
    def __init__(self, parameter: str, secret: bool, required: bool, annotation: Any) -> None:
        self.parameter, self.secret, self.required, self.annotation = (
            parameter,
            secret,
            required,
            annotation,
        )

    def __repr__(self) -> str:
        return f"CredentialSpec({self.parameter!r}, secret={self.secret}, required={self.required})"


def secret_name(broker_name: str, parameter: str) -> str:
    return f"{broker_name}.{parameter}"


def credential_specs(cls: type) -> list[CredentialSpec]:
    """The constructor parameters that must come from configuration: required ones and ``Secret``-typed ones."""
    hints = inspect.signature(cls).parameters
    out: list[CredentialSpec] = []
    for name, param in hints.items():
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        annotation = param.annotation if param.annotation is not inspect.Parameter.empty else ""
        is_secret = "Secret" in str(annotation)
        required = param.default is inspect.Parameter.empty
        if is_secret or required:
            out.append(CredentialSpec(name, is_secret, required, annotation))
    return out


def _convert(value: str, annotation: Any, parameter: str) -> Any:
    text = str(annotation)
    try:
        if "bool" in text:
            return value.strip().lower() in ("1", "true", "yes", "on")
        if "int" in text and "Decimal" not in text:
            return int(value)
        if "Decimal" in text:
            return Decimal(value)
        if "timedelta" in text:
            return timedelta(seconds=float(value))
    except (ValueError, ArithmeticError):
        raise CredentialError(f"option {parameter!r} has an invalid value") from None
    return value


def build_adapter_kwargs(
    setting: BrokerSettings, registry: AdapterRegistry, secrets: SecretsProvider
) -> dict[str, Any]:
    """Constructor arguments for ``setting`` (without ``paper``: the registry derives that from the mode)."""
    cls = registry.adapter_class(setting.adapter)
    if cls is None:
        raise CredentialError(
            f"broker {setting.adapter!r} is not a built-in adapter; supply its arguments in code"
        )
    params = inspect.signature(cls).parameters
    unknown = set(setting.options) - set(params)
    if unknown:
        raise CredentialError(
            f"broker {setting.name!r}: unknown option(s) {', '.join(sorted(unknown))}"
        )
    kwargs: dict[str, Any] = {}
    for (
        name,
        value,
    ) in setting.options.items():  # any constructor parameter may be set as a (non-secret) option
        annotation = (
            params[name].annotation
            if params[name].annotation is not inspect.Parameter.empty
            else ""
        )
        if "Secret" in str(annotation):
            raise CredentialError(
                f"{name!r} is a secret: it must not be in config.yaml; set {secret_name(setting.name, name)}"
            )
        kwargs[name] = _convert(value, annotation, name)
    missing: list[str] = []
    for spec in credential_specs(cls):
        name = spec.parameter
        if name in ("paper", "name") or name in kwargs:
            continue
        found = secrets.get(secret_name(setting.name, name))
        if found is None:
            if spec.required or (spec.secret and "None" not in str(spec.annotation)):
                missing.append(secret_name(setting.name, name))
            continue
        kwargs[name] = found if spec.secret else _convert(found.reveal(), spec.annotation, name)
    if missing:
        raise CredentialError(
            f"broker {setting.name!r} needs these credentials (environment: BOT_SECRET_<NAME>, or the OS keychain): "
            + ", ".join(missing)
        )
    return kwargs
