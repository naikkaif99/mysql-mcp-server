"""Data operations (CRUD). All values are sent as bound parameters."""

from __future__ import annotations

from typing import Any, Literal

from ..errors import ErrorCategory, ToolExecutionError
from ..validators import (
    Condition,
    OrderBy,
    build_where,
    condition_columns,
    qualified_table,
    quote_identifier,
    require_confirmation,
    validate_identifier,
)
from .common import Services, ensure_columns_exist, fetch_table_columns, serialize_rows

Match = Literal["all", "any"]


def _check_row_values(row: dict[str, Any]) -> None:
    for key, value in row.items():
        validate_identifier(key, "column")
        if isinstance(value, (dict, list)):
            raise ToolExecutionError(
                ErrorCategory.VALIDATION,
                "Column values must be scalars. Serialize JSON values to a string first.",
                details={"column": key},
            )


def select_data(
    svc: Services,
    table: str,
    database: str | None = None,
    columns: list[str] | None = None,
    where: list[Condition] | None = None,
    match: Match = "all",
    order_by: list[OrderBy] | None = None,
    limit: int = 100,
    offset: int = 0,
    distinct: bool = False,
) -> dict[str, Any]:
    """Read rows from a table with structured filtering, ordering and paging."""
    db = svc.resolve_database(database)
    validate_identifier(table, "table")
    max_rows = svc.settings.mcp_max_rows
    if limit < 1 or offset < 0:
        raise ToolExecutionError(ErrorCategory.VALIDATION, "limit must be >= 1 and offset >= 0.")
    limit = min(limit, max_rows)

    with svc.db.read_only() as cur:
        existing = fetch_table_columns(cur, db, table)
        requested = list(columns or []) + condition_columns(where) + [o.column for o in order_by or []]
        for col in requested:
            validate_identifier(col, "column")
        ensure_columns_exist(requested, existing)

        col_sql = ", ".join(quote_identifier(c, "column") for c in columns) if columns else "*"
        where_sql, params = build_where(where, match)
        order_sql = ""
        if order_by:
            order_sql = " ORDER BY " + ", ".join(
                f"{quote_identifier(o.column, 'column')} {o.direction}" for o in order_by
            )
        sql = (
            f"SELECT {'DISTINCT ' if distinct else ''}{col_sql} FROM {qualified_table(db, table)}"
            f"{where_sql}{order_sql} LIMIT %s OFFSET %s"
        )
        # Fetch one extra row to report truncation without a COUNT(*).
        cur.execute(sql, (*params, limit + 1, offset))
        rows = cur.fetchall()

    truncated = len(rows) > limit
    rows = serialize_rows(rows[:limit])
    return {
        "database": db,
        "table": table,
        "rows": rows,
        "row_count": len(rows),
        "has_more": truncated,
        "limit": limit,
        "offset": offset,
    }


def insert_data(
    svc: Services, table: str, data: dict[str, Any], database: str | None = None
) -> dict[str, Any]:
    """Insert a single row."""
    db = svc.resolve_database(database)
    validate_identifier(table, "table")
    if not data:
        raise ToolExecutionError(ErrorCategory.MISSING_PARAMETER, "'data' must contain at least one column.")
    _check_row_values(data)
    cols = list(data)
    with svc.db.transaction() as cur:
        ensure_columns_exist(cols, fetch_table_columns(cur, db, table))
        sql = (
            f"INSERT INTO {qualified_table(db, table)} "
            f"({', '.join(quote_identifier(c, 'column') for c in cols)}) "
            f"VALUES ({', '.join(['%s'] * len(cols))})"
        )
        cur.execute(sql, tuple(data[c] for c in cols))
        affected, last_id = cur.rowcount, cur.lastrowid
    return {"database": db, "table": table, "inserted": affected, "last_insert_id": last_id or None}


def bulk_insert_data(
    svc: Services, table: str, rows: list[dict[str, Any]], database: str | None = None
) -> dict[str, Any]:
    """Insert many rows atomically (all rows or none)."""
    db = svc.resolve_database(database)
    validate_identifier(table, "table")
    if not rows:
        raise ToolExecutionError(ErrorCategory.MISSING_PARAMETER, "'rows' must contain at least one row.")
    if len(rows) > svc.settings.mcp_max_bulk_rows:
        raise ToolExecutionError(
            ErrorCategory.VALIDATION,
            f"Too many rows ({len(rows)}); the limit is {svc.settings.mcp_max_bulk_rows} per call.",
        )
    cols = list(rows[0])
    if not cols:
        raise ToolExecutionError(ErrorCategory.MISSING_PARAMETER, "Rows must contain at least one column.")
    col_set = set(cols)
    for index, row in enumerate(rows):
        if set(row) != col_set:
            raise ToolExecutionError(
                ErrorCategory.VALIDATION,
                "All rows must have exactly the same columns.",
                details={"row_index": index},
            )
        _check_row_values(row)
    with svc.db.transaction() as cur:
        ensure_columns_exist(cols, fetch_table_columns(cur, db, table))
        sql = (
            f"INSERT INTO {qualified_table(db, table)} "
            f"({', '.join(quote_identifier(c, 'column') for c in cols)}) "
            f"VALUES ({', '.join(['%s'] * len(cols))})"
        )
        cur.executemany(sql, [tuple(r[c] for c in cols) for r in rows])
        affected = cur.rowcount
    return {"database": db, "table": table, "inserted": affected}


def update_data(
    svc: Services,
    table: str,
    values: dict[str, Any],
    where: list[Condition] | None = None,
    match: Match = "all",
    database: str | None = None,
    allow_all_rows: bool = False,
    confirm: str | None = None,
) -> dict[str, Any]:
    """Update rows matching structured conditions."""
    db = svc.resolve_database(database)
    validate_identifier(table, "table")
    if not values:
        raise ToolExecutionError(ErrorCategory.MISSING_PARAMETER, "'values' must contain at least one column.")
    _check_row_values(values)
    _guard_full_table(svc, table, where, allow_all_rows, confirm, "Updating every row")
    with svc.db.transaction() as cur:
        ensure_columns_exist(list(values) + condition_columns(where), fetch_table_columns(cur, db, table))
        set_sql = ", ".join(f"{quote_identifier(c, 'column')} = %s" for c in values)
        where_sql, where_params = build_where(where, match)
        cur.execute(
            f"UPDATE {qualified_table(db, table)} SET {set_sql}{where_sql}",
            (*values.values(), *where_params),
        )
        affected = cur.rowcount
    return {"database": db, "table": table, "updated": affected}


def delete_data(
    svc: Services,
    table: str,
    where: list[Condition] | None = None,
    match: Match = "all",
    database: str | None = None,
    allow_all_rows: bool = False,
    confirm: str | None = None,
) -> dict[str, Any]:
    """Delete rows matching structured conditions."""
    db = svc.resolve_database(database)
    validate_identifier(table, "table")
    _guard_full_table(svc, table, where, allow_all_rows, confirm, "Deleting every row")
    with svc.db.transaction() as cur:
        ensure_columns_exist(condition_columns(where), fetch_table_columns(cur, db, table))
        where_sql, params = build_where(where, match)
        cur.execute(f"DELETE FROM {qualified_table(db, table)}{where_sql}", tuple(params))
        affected = cur.rowcount
    return {"database": db, "table": table, "deleted": affected}


def _guard_full_table(
    svc: Services,
    table: str,
    where: list[Condition] | None,
    allow_all_rows: bool,
    confirm: str | None,
    action: str,
) -> None:
    """Block statements without WHERE unless explicitly allowed and confirmed."""
    if where:
        return
    if not allow_all_rows:
        raise ToolExecutionError(
            ErrorCategory.MISSING_PARAMETER,
            "A 'where' filter is required. To affect every row, pass allow_all_rows=true "
            f"and confirm='{table}' after the user explicitly approves.",
        )
    if svc.permissions.require_confirmation:
        require_confirmation(confirm, table, f"{action} of '{table}'")
