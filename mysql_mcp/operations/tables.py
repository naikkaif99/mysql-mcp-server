"""Table management operations."""

from __future__ import annotations

from typing import Any, Literal

from ..errors import ErrorCategory, ToolExecutionError
from ..validators import (
    DESTRUCTIVE_ALTER_ACTIONS,
    AlterOperation,
    ColumnDefinition,
    ForeignKeyDefinition,
    IndexDefinition,
    qualified_table,
    quote_identifier,
    render_comment,
    require_confirmation,
    validate_identifier,
)
from .common import Services, fetch_table_columns, serialize_rows, table_exists

_ENGINES = {"InnoDB", "MyISAM", "MEMORY", "ARCHIVE", "Aria"}
_CHARSETS = {"utf8mb4", "utf8mb3", "utf8", "latin1", "ascii", "binary"}


def list_tables(svc: Services, database: str | None = None, include_views: bool = True) -> dict[str, Any]:
    """List tables (and optionally views) with engine and size estimates."""
    db = svc.resolve_database(database)
    sql = (
        "SELECT TABLE_NAME AS name, TABLE_TYPE AS type, ENGINE AS engine, "
        "TABLE_ROWS AS estimated_rows, DATA_LENGTH + INDEX_LENGTH AS size_bytes, "
        "TABLE_COMMENT AS comment FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s"
    )
    if not include_views:
        sql += " AND TABLE_TYPE = 'BASE TABLE'"
    sql += " ORDER BY TABLE_NAME"
    with svc.db.read_only() as cur:
        cur.execute(sql, (db,))
        rows = serialize_rows(cur.fetchall())
    return {"database": db, "tables": rows, "count": len(rows)}


def describe_table(svc: Services, table: str, database: str | None = None) -> dict[str, Any]:
    """Return column metadata for a table."""
    db = svc.resolve_database(database)
    validate_identifier(table, "table")
    with svc.db.read_only() as cur:
        cur.execute(
            "SELECT COLUMN_NAME AS name, COLUMN_TYPE AS type, IS_NULLABLE = 'YES' AS nullable, "
            "COLUMN_DEFAULT AS `default`, COLUMN_KEY AS `key`, EXTRA AS extra, "
            "COLUMN_COMMENT AS comment FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION",
            (db, table),
        )
        rows = serialize_rows(cur.fetchall())
    if not rows:
        raise ToolExecutionError(
            ErrorCategory.INVALID_TABLE,
            "The table does not exist or is not visible to the MySQL account.",
            details={"database": db, "table": table},
        )
    for row in rows:
        row["nullable"] = bool(row["nullable"])
    return {"database": db, "table": table, "columns": rows, "column_count": len(rows)}


def create_table(
    svc: Services,
    table: str,
    columns: list[ColumnDefinition],
    database: str | None = None,
    primary_key: list[str] | None = None,
    indexes: list[IndexDefinition] | None = None,
    foreign_keys: list[ForeignKeyDefinition] | None = None,
    engine: str = "InnoDB",
    charset: str = "utf8mb4",
    comment: str | None = None,
    if_not_exists: bool = False,
) -> dict[str, Any]:
    """Create a new table from structured column/index/foreign key definitions."""
    db = svc.resolve_database(database)
    validate_identifier(table, "table")
    if not columns:
        raise ToolExecutionError(ErrorCategory.MISSING_PARAMETER, "At least one column is required.")
    if engine not in _ENGINES:
        raise ToolExecutionError(ErrorCategory.VALIDATION, f"engine must be one of {sorted(_ENGINES)}.")
    if charset.lower() not in _CHARSETS:
        raise ToolExecutionError(ErrorCategory.VALIDATION, f"charset must be one of {sorted(_CHARSETS)}.")

    names = [c.name.lower() for c in columns]
    if len(set(names)) != len(names):
        raise ToolExecutionError(ErrorCategory.VALIDATION, "Duplicate column names in definition.")

    inline_pk = [c.name for c in columns if c.primary_key]
    pk = primary_key or inline_pk
    if primary_key and inline_pk and [p.lower() for p in primary_key] != [p.lower() for p in inline_pk]:
        raise ToolExecutionError(
            ErrorCategory.VALIDATION, "Use either primary_key or column.primary_key, not conflicting both."
        )
    for col in pk:
        if col.lower() not in names:
            raise ToolExecutionError(
                ErrorCategory.INVALID_COLUMN, "Primary key references an undefined column.", details={"column": col}
            )
    for idx in indexes or []:
        for col in idx.columns:
            if col.lower() not in names:
                raise ToolExecutionError(
                    ErrorCategory.INVALID_COLUMN, "Index references an undefined column.", details={"column": col}
                )
    for fk in foreign_keys or []:
        if fk.ref_database:
            svc.permissions.check_database(fk.ref_database)
        for col in fk.columns:
            if col.lower() not in names:
                raise ToolExecutionError(
                    ErrorCategory.INVALID_COLUMN, "Foreign key references an undefined column.", details={"column": col}
                )

    parts = [c.render() for c in columns]
    if pk:
        parts.append("PRIMARY KEY (" + ", ".join(quote_identifier(c, "column") for c in pk) + ")")
    parts.extend(idx.render() for idx in indexes or [])
    parts.extend(fk.render(db) for fk in foreign_keys or [])

    sql = (
        f"CREATE TABLE {'IF NOT EXISTS ' if if_not_exists else ''}{qualified_table(db, table)} (\n  "
        + ",\n  ".join(parts)
        + f"\n) ENGINE={engine} DEFAULT CHARSET={charset.lower()}"
    )
    if comment:
        sql += " COMMENT=" + render_comment(comment)

    with svc.db.autocommit() as cur:
        existed = table_exists(cur, db, table)
        if existed and not if_not_exists:
            raise ToolExecutionError(ErrorCategory.ALREADY_EXISTS, "The table already exists.")
        cur.execute(sql)
    return {"database": db, "table": table, "created": not existed, "sql": sql}


def alter_table(
    svc: Services,
    table: str,
    operations: list[AlterOperation],
    database: str | None = None,
    confirm: str | None = None,
) -> dict[str, Any]:
    """Apply structured ALTER TABLE operations to an existing table."""
    db = svc.resolve_database(database)
    validate_identifier(table, "table")
    if not operations:
        raise ToolExecutionError(ErrorCategory.MISSING_PARAMETER, "At least one operation is required.")
    destructive = sorted({op.action for op in operations if op.action in DESTRUCTIVE_ALTER_ACTIONS})
    if destructive and svc.permissions.require_confirmation:
        require_confirmation(confirm, table, f"Altering table '{table}' with {', '.join(destructive)}")
    for op in operations:
        if op.foreign_key and op.foreign_key.ref_database:
            svc.permissions.check_database(op.foreign_key.ref_database)

    clauses = [op.render(db) for op in operations]
    sql = f"ALTER TABLE {qualified_table(db, table)}\n  " + ",\n  ".join(clauses)
    with svc.db.autocommit() as cur:
        fetch_table_columns(cur, db, table)  # existence check
        cur.execute(sql)
    return {"database": db, "table": table, "altered": True, "operations": len(clauses), "sql": sql}


def rename_table(
    svc: Services, table: str, new_name: str, database: str | None = None
) -> dict[str, Any]:
    """Rename a table within the same database."""
    db = svc.resolve_database(database)
    validate_identifier(table, "table")
    validate_identifier(new_name, "table")
    with svc.db.autocommit() as cur:
        if not table_exists(cur, db, table):
            raise ToolExecutionError(ErrorCategory.INVALID_TABLE, "The table does not exist.")
        if table_exists(cur, db, new_name):
            raise ToolExecutionError(ErrorCategory.ALREADY_EXISTS, "A table with the new name already exists.")
        cur.execute(f"RENAME TABLE {qualified_table(db, table)} TO {qualified_table(db, new_name)}")
    return {"database": db, "old_name": table, "new_name": new_name, "renamed": True}


def drop_table(
    svc: Services,
    table: str,
    confirm: str | None,
    database: str | None = None,
    if_exists: bool = False,
) -> dict[str, Any]:
    """Drop a table (destructive: requires permission and confirm=<table>)."""
    db = svc.resolve_database(database)
    validate_identifier(table, "table")
    if svc.permissions.require_confirmation:
        require_confirmation(confirm, table, f"Dropping table '{table}'")
    with svc.db.autocommit() as cur:
        if not table_exists(cur, db, table):
            if if_exists:
                return {"database": db, "table": table, "dropped": False, "note": "Table did not exist."}
            raise ToolExecutionError(ErrorCategory.INVALID_TABLE, "The table does not exist.")
        cur.execute(f"DROP TABLE {qualified_table(db, table)}")
    return {"database": db, "table": table, "dropped": True}


def truncate_table(
    svc: Services, table: str, confirm: str | None, database: str | None = None
) -> dict[str, Any]:
    """Remove all rows from a table (destructive: requires confirm=<table>)."""
    db = svc.resolve_database(database)
    validate_identifier(table, "table")
    if svc.permissions.require_confirmation:
        require_confirmation(confirm, table, f"Truncating table '{table}'")
    with svc.db.autocommit() as cur:
        fetch_table_columns(cur, db, table)
        cur.execute(f"TRUNCATE TABLE {qualified_table(db, table)}")
    return {"database": db, "table": table, "truncated": True}


