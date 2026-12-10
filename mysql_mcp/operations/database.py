"""Database management operations: list, create, drop."""

from __future__ import annotations

from typing import Any

from ..errors import ErrorCategory, ToolExecutionError
from ..validators import (
    SYSTEM_DATABASES,
    quote_identifier,
    require_confirmation,
    validate_identifier,
)
from .common import Services, database_exists

_ALLOWED_CHARSETS = {"utf8mb4", "utf8mb3", "utf8", "latin1", "ascii", "binary"}


def list_databases(svc: Services) -> dict[str, Any]:
    """List databases visible to the MySQL account and allowed by policy."""
    with svc.db.read_only() as cur:
        cur.execute("SHOW DATABASES")
        names = [next(iter(row.values())) for row in cur.fetchall()]
    visible = sorted(n for n in names if svc.permissions.database_visible(n))
    return {"databases": visible, "count": len(visible), "default_database": svc.settings.db_name}


def create_database(
    svc: Services,
    name: str,
    confirm: str | None,
    charset: str = "utf8mb4",
    collation: str | None = None,
) -> dict[str, Any]:
    """Create a new database (requires the admin permission and confirmation)."""
    validate_identifier(name, "database")
    if name.lower() in SYSTEM_DATABASES:
        raise ToolExecutionError(ErrorCategory.PERMISSION_DENIED, "Reserved database name.")
    if svc.permissions.require_confirmation:
        require_confirmation(confirm, name, "Creating a database")
    if charset.lower() not in _ALLOWED_CHARSETS:
        raise ToolExecutionError(
            ErrorCategory.VALIDATION, f"charset must be one of {sorted(_ALLOWED_CHARSETS)}."
        )
    sql = f"CREATE DATABASE {quote_identifier(name, 'database')} CHARACTER SET {charset.lower()}"
    if collation:
        validate_identifier(collation, "collation")
        sql += f" COLLATE {collation}"
    with svc.db.autocommit() as cur:
        if database_exists(cur, name):
            raise ToolExecutionError(ErrorCategory.ALREADY_EXISTS, "The database already exists.")
        cur.execute(sql)
    note = None
    if not svc.permissions.database_visible(name):
        note = "Database created, but it is not in MCP_ALLOWED_DATABASES, so other tools cannot use it yet."
    return {"database": name, "created": True, "note": note}


def drop_database(svc: Services, name: str, confirm: str | None) -> dict[str, Any]:
    """Drop a database (destructive: requires permission and confirm=<name>)."""
    svc.permissions.check_database(name)
    if name.lower() == svc.settings.db_name.lower():
        raise ToolExecutionError(
            ErrorCategory.PERMISSION_DENIED,
            "The server's configured default database (DB_NAME) cannot be dropped.",
        )
    if svc.permissions.require_confirmation:
        require_confirmation(confirm, name, f"Dropping database '{name}'")
    with svc.db.autocommit() as cur:
        if not database_exists(cur, name):
            raise ToolExecutionError(ErrorCategory.INVALID_DATABASE, "The database does not exist.")
        cur.execute("SELECT COUNT(*) AS n FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s", (name,))
        table_count = cur.fetchone()["n"]
        cur.execute(f"DROP DATABASE {quote_identifier(name, 'database')}")
    return {"database": name, "dropped": True, "tables_removed": table_count}
