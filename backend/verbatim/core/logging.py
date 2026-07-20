"""Central structured-logging setup for all Verbatim services.

Every service obtains its logger through :func:`get_logger` with a per-service
name (e.g. ``verbatim.ingest``). Call :func:`configure_logging` once at process
startup. Logs are emitted as single-line JSON when ``settings.log_json`` is set,
which keeps them greppable and machine-parseable; otherwise a plain text format
is used for local development.

Secrets are never logged by this module. Application code is responsible for not
passing secret values into log calls.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone
from typing import Any

from verbatim.core.config import settings

_CONFIGURED = False

# Attributes present on every ``LogRecord``; anything else is treated as a
# structured "extra" field and merged into the JSON payload.
_RESERVED = set(
    logging.makeLogRecord({}).__dict__.keys()
) | {"message", "asctime", "taskName"}


class JsonFormatter(logging.Formatter):
    """Format log records as single-line JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        """Serialize ``record`` (and any structured extras) to a JSON string."""
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        for key, value in record.__dict__.items():
            if key not in _RESERVED:
                payload[key] = value
        return json.dumps(payload, default=str)


def configure_logging(level: str | None = None) -> None:
    """Configure the root logger for the whole process.

    Idempotent: repeated calls replace handlers rather than stacking them, so
    tests and re-imports do not multiply log output.

    Args:
        level: Optional override for the log level; defaults to
            ``settings.log_level``.
    """
    global _CONFIGURED
    root = logging.getLogger()
    root.handlers.clear()

    handler = logging.StreamHandler(sys.stdout)
    if settings.log_json:
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        )
    root.addHandler(handler)
    root.setLevel(level or settings.log_level)
    _CONFIGURED = True


class BoundLogger:
    """Thin wrapper adding structured-kwargs logging on top of a stdlib logger.

    Call sites use ``log.info("event_name", stream_id=7, score=91.5)``; the
    keyword fields are forwarded via the ``extra`` mechanism so the
    :class:`JsonFormatter` merges them into the JSON payload.
    """

    def __init__(self, logger: logging.Logger) -> None:
        """Wrap an existing stdlib logger."""
        self._logger = logger

    @property
    def name(self) -> str:
        """Return the underlying logger name."""
        return self._logger.name

    def _log(self, level: int, event: str, exc_info: bool, fields: dict[str, Any]) -> None:
        """Emit a record at ``level`` with ``fields`` as structured extras."""
        self._logger.log(level, event, exc_info=exc_info, extra=fields)

    def debug(self, event: str, **fields: Any) -> None:
        """Log a DEBUG event with structured fields."""
        self._log(logging.DEBUG, event, False, fields)

    def info(self, event: str, **fields: Any) -> None:
        """Log an INFO event with structured fields."""
        self._log(logging.INFO, event, False, fields)

    def warning(self, event: str, **fields: Any) -> None:
        """Log a WARNING event with structured fields."""
        self._log(logging.WARNING, event, False, fields)

    def error(self, event: str, **fields: Any) -> None:
        """Log an ERROR event with structured fields."""
        self._log(logging.ERROR, event, False, fields)

    def exception(self, event: str, **fields: Any) -> None:
        """Log an ERROR event with the current exception info attached."""
        self._log(logging.ERROR, event, True, fields)


def get_logger(name: str) -> BoundLogger:
    """Return a namespaced structured logger, configuring logging on first use.

    Args:
        name: Service-scoped logger name, e.g. ``"verbatim.matcher"``.
    """
    if not _CONFIGURED:
        configure_logging()
    return BoundLogger(logging.getLogger(name))
