"""Application logging.

STDIO transport uses stdout for the MCP protocol, so this module never writes
to stdout: records go to stderr and, optionally, to a rotating JSON-lines file.

Only operational metadata is logged (tool, operation type, database, table,
status, duration, error category, client id). SQL parameters, row values and
credentials are never passed to the logger.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

LOGGER_NAME = "mysql_mcp"
AUDIT_FIELDS = (
    "tool",
    "operation",
    "status",
    "database",
    "table",
    "duration_ms",
    "error_category",
    "client",
    "request_id",
)


class JsonFormatter(logging.Formatter):
    """Render log records as single-line JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for field in AUDIT_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value
        return json.dumps(payload, default=str)


_configured = False


def configure_logging(level: str = "INFO", log_file: str | None = None) -> logging.Logger:
    """Configure the package logger (idempotent). Never attaches a stdout handler."""
    global _configured
    logger = logging.getLogger(LOGGER_NAME)
    if _configured:
        return logger

    logger.setLevel(level)
    logger.propagate = False
    formatter = JsonFormatter()

    stderr_handler = logging.StreamHandler(stream=sys.stderr)
    stderr_handler.setFormatter(formatter)
    logger.addHandler(stderr_handler)

    if log_file:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            path, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

    # Keep third-party libraries quiet and off stdout.
    logging.getLogger("mysql.connector").setLevel(logging.WARNING)
    _configured = True
    return logger


def get_logger() -> logging.Logger:
    """Return the package logger."""
    return logging.getLogger(LOGGER_NAME)
