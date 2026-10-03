"""Structured JSON logging with rotation, retention and secret redaction (bug class #27).

Every log line is one JSON object.  Before rendering, each event is deep-scrubbed: ``Secret``
objects, values under secret-looking keys, and any registered secret value appearing inside a
string are replaced by a mask - so a canary secret can never reach a log file (SPEC §14).
"""

from __future__ import annotations

import io
import logging
import logging.handlers
import sys
import time
from collections.abc import MutableMapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TextIO

import structlog

from bot.core.config import LoggingConfig
from bot.core.enums import Mode
from bot.core.private import ensure_private_file
from bot.core.secrets import redact_secret_patterns, redact_value

__all__ = ["cleanup_old_logs", "configure_logging", "get_logger"]

_ROOT_LOGGER_NAME = "bot"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _redact_processor(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    scrubbed: MutableMapping[str, Any] = redact_value(dict(event_dict))
    return scrubbed


class _PrivateRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """Every file this handler opens, including after a rollover, is created mode 0600."""

    def _open(self) -> io.TextIOWrapper:
        ensure_private_file(self.baseFilename)
        return super()._open()


class _RedactingFilter(logging.Filter):
    """Scrub credentials from plain ``logging`` records too (a library, or a careless ``log.info``).

    Structured events are scrubbed by :func:`_redact_processor` before they get here; this is
    the net under everything else.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # a malformed format string must not stop the record being scrubbed
            message = str(record.msg)
        record.msg, record.args = redact_secret_patterns(message), ()
        return True


# HTTP clients log full request URLs at INFO, and some brokers (Telegram) put the token in the path
_CHATTY_CLIENTS = ("httpx", "httpcore", "urllib3", "hpack")


def _json_default(value: object) -> str:
    return str(value)  # Decimal -> "1.23" (exact), datetimes -> ISO, everything else -> str


def configure_logging(
    config: LoggingConfig,
    mode: Mode,
    *,
    stream: TextIO | None = None,
    log_dir: Path | None = None,
) -> logging.Logger:
    """Configure structlog + stdlib logging; returns the ``bot`` root logger.

    Safe to call repeatedly (existing handlers are replaced).
    """
    root = logging.getLogger(_ROOT_LOGGER_NAME)
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()
    root.setLevel(config.level)
    root.propagate = False

    for name in _CHATTY_CLIENTS:
        logging.getLogger(name).setLevel(logging.WARNING)
    scrub = _RedactingFilter()
    formatter = logging.Formatter("%(message)s")
    console = logging.StreamHandler(stream or sys.stderr)
    console.setFormatter(formatter)
    console.addFilter(scrub)
    root.addHandler(console)

    directory = log_dir if log_dir is not None else config.log_dir
    if config.to_file:
        directory.mkdir(parents=True, exist_ok=True)
        file_handler = _PrivateRotatingFileHandler(
            directory / f"{mode.value}.log",
            maxBytes=config.max_file_bytes,
            backupCount=config.backup_count,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        file_handler.addFilter(scrub)
        root.addHandler(file_handler)
        cleanup_old_logs(directory, config.retention_days)

    renderer: structlog.types.Processor
    if config.json_format:
        renderer = structlog.processors.JSONRenderer(default=_json_default, sort_keys=True)
    else:
        renderer = structlog.dev.ConsoleRenderer(colors=False)

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            _redact_processor,
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            renderer,
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=False,
    )
    structlog.contextvars.bind_contextvars(mode=mode.value)
    return root


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    """A structlog logger under the ``bot`` namespace."""
    full = _ROOT_LOGGER_NAME if not name else f"{_ROOT_LOGGER_NAME}.{name}"
    logger: structlog.stdlib.BoundLogger = structlog.get_logger(full)
    return logger


def cleanup_old_logs(
    log_dir: Path, retention_days: int, *, now: datetime | None = None
) -> list[Path]:
    """Delete rotated log files older than ``retention_days``; returns the removed paths.

    Only files matching ``*.log*`` directly inside ``log_dir`` are touched.  Integer
    nanosecond arithmetic keeps floats out of the core package.
    """
    if not log_dir.is_dir():
        return []
    now_ns = (
        time.time_ns() if now is None else ((now - _EPOCH) // timedelta(microseconds=1)) * 1_000
    )
    cutoff_ns = now_ns - retention_days * 86_400 * 1_000_000_000
    removed: list[Path] = []
    for path in log_dir.glob("*.log*"):
        try:
            if path.is_file() and path.stat().st_mtime_ns < cutoff_ns:
                path.unlink()
                removed.append(path)
        except OSError:
            continue
    return removed
