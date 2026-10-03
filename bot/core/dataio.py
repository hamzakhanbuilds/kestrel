"""YAML/JSON loading that never produces ``float`` and never misreads times.

Stock PyYAML has two traps that matter for trading data:

* ``0.05`` is parsed as a binary float (bug class #1).  Here it becomes ``Decimal("0.05")``.
* YAML 1.1 treats ``9:15`` as a base-60 integer (555) and ``NO`` as ``False``.  Here those stay
  plain strings, so ``open: 09:15`` is read as the text "09:15", and only ``true``/``false``
  are booleans.

JSON is loaded with ``parse_float=Decimal`` and rejects ``NaN``/``Infinity``.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any

import yaml

from bot.core.decimals import DecimalInputError, to_decimal

__all__ = ["dump_json", "load_json", "load_yaml", "parse_json", "parse_yaml"]

_INT_RE = re.compile(r"^[-+]?(?:0|[1-9][0-9_]*)$")
_FLOAT_RE = re.compile(
    r"""^(?:[-+]?[0-9][0-9_]*\.[0-9_]*(?:[eE][-+]?[0-9]+)?
        |[-+]?\.[0-9][0-9_]*(?:[eE][-+]?[0-9]+)?
        |[-+]?[0-9][0-9_]*[eE][-+]?[0-9]+)$""",
    re.VERBOSE,
)
_BOOL_RE = re.compile(r"^(?:true|false|True|False|TRUE|FALSE)$")
_INT_TAG = "tag:yaml.org,2002:int"
_FLOAT_TAG = "tag:yaml.org,2002:float"
_BOOL_TAG = "tag:yaml.org,2002:bool"


class _DecimalLoader(yaml.SafeLoader):
    """SafeLoader with exact decimals and without the YAML 1.1 sexagesimal/Norway quirks."""


_DecimalLoader.yaml_implicit_resolvers = {
    first_char: [
        (tag, regexp) for tag, regexp in resolvers if tag not in (_INT_TAG, _FLOAT_TAG, _BOOL_TAG)
    ]
    for first_char, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_DecimalLoader.add_implicit_resolver(_INT_TAG, _INT_RE, list("-+0123456789"))
_DecimalLoader.add_implicit_resolver(_FLOAT_TAG, _FLOAT_RE, list("-+0123456789."))
_DecimalLoader.add_implicit_resolver(_BOOL_TAG, _BOOL_RE, list("tTfF"))


def _construct_decimal(loader: yaml.SafeLoader, node: yaml.Node) -> Any:
    assert isinstance(node, yaml.ScalarNode)
    text = str(loader.construct_scalar(node)).replace("_", "")
    try:
        return to_decimal(text)
    except DecimalInputError as exc:
        raise yaml.constructor.ConstructorError(
            None, None, f"invalid number {text!r}: {exc}", node.start_mark
        ) from exc


def _construct_bool(loader: yaml.SafeLoader, node: yaml.Node) -> bool:
    assert isinstance(node, yaml.ScalarNode)
    return str(loader.construct_scalar(node)).lower() == "true"


_DecimalLoader.add_constructor(_FLOAT_TAG, _construct_decimal)
_DecimalLoader.add_constructor(_BOOL_TAG, _construct_bool)


def parse_yaml(text: str) -> Any:
    """Parse YAML text with exact decimals."""
    return yaml.load(text, Loader=_DecimalLoader)  # noqa: S506  # nosec B506 - a SafeLoader subclass


def load_yaml(path: Path | str) -> Any:
    return parse_yaml(Path(path).read_text(encoding="utf-8"))


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not a valid number in trading data")


def parse_json(text: str) -> Any:
    """Parse JSON text with ``Decimal`` numbers; reject NaN/Infinity."""
    return json.loads(text, parse_float=to_decimal, parse_constant=_reject_constant)


def load_json(path: Path | str) -> Any:
    return parse_json(Path(path).read_text(encoding="utf-8"))


def dump_json(value: Any, *, indent: int | None = None) -> str:
    """Deterministic JSON for hashing and storage; Decimals are written as strings."""

    def default(obj: Any) -> Any:
        if isinstance(obj, Decimal):
            return format(obj, "f")
        if isinstance(obj, datetime):
            return obj.isoformat()
        if isinstance(obj, date):
            return obj.isoformat()
        if isinstance(obj, Enum):
            return obj.value
        raise TypeError(f"not JSON serialisable: {type(obj).__name__}")

    return json.dumps(value, default=default, sort_keys=True, separators=(",", ":"), indent=indent)
