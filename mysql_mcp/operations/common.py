"""Helpers shared by all database operations."""

from __future__ import annotations

import base64
import datetime as dt
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from ..config import Settings
from ..connection import ConnectionManager
from ..errors import ErrorCategory, ToolExecutionError
from ..permissions import PermissionManager
from ..validators import validate_identifier


@dataclass
class Services:
    """Dependencies passed to every operation."""

    settings: Settings
    permissions: PermissionManager
    db: ConnectionManager

    def resolve_database(self, database: str | None) -> str:
        """Return the target database (default DB_NAME) after policy checks."""
        return self.permissions.check_database(database or self.settings.db_name)


def to_json_value(value: Any) -> Any:
    """Convert a MySQL value into a JSON-serializable value."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)  # preserve exact precision
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        total = int(value.total_seconds())
        sign = "-" if total < 0 else ""
        total = abs(total)
        return f"{sign}{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"
    if isinstance(value, (bytes, bytearray)):
        try:
            return bytes(value).decode("utf-8")
        except UnicodeDecodeError:
            return {"base64": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, set):
        return sorted(str(v) for v in value)
    if isinstance(value, uuid.UUID):
        return str(value)
    return str(value)


def serialize_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Make a list of dictionary rows JSON-safe."""
    return [{k: to_json_value(v) for k, v in row.items()} for row in rows]


def fetch_table_columns(cursor: Any, database: str, table: str) -> list[str]:
    """Return the table's column names, raising if the table does not exist."""
    validate_identifier(table, "table")
    cursor.execute(
        "SELECT COLUMN_NAME AS name FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION",
        (database, table),
    )
    columns = [row["name"] for row in cursor.fetchall()]
    if not columns:
        raise ToolExecutionError(
            ErrorCategory.INVALID_TABLE,
            "The table does not exist or is not visible to the MySQL account.",
            details={"database": database, "table": table},
        )
    return columns


def ensure_columns_exist(requested: list[str], existing: list[str]) -> None:
    """Raise INVALID_COLUMN if any requested column is not in the table."""
    existing_lower = {c.lower() for c in existing}
    unknown = sorted({c for c in requested if c.lower() not in existing_lower})
    if unknown:
        raise ToolExecutionError(
            ErrorCategory.INVALID_COLUMN,
            "Unknown column(s) for this table.",
            details={"unknown_columns": unknown, "available_columns": existing},
        )


def table_exists(cursor: Any, database: str, table: str) -> bool:
    """Return True if the table (or view) exists."""
    cursor.execute(
        "SELECT 1 AS present FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
        (database, table),
    )
    return cursor.fetchone() is not None


def database_exists(cursor: Any, database: str) -> bool:
    """Return True if the schema exists."""
    cursor.execute(
        "SELECT 1 AS present FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s",
        (database,),
    )
    return cursor.fetchone() is not None
