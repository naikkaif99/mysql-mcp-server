"""Raw SQL operations: execute_query and execute_transaction.

Safety model:

* Exactly one statement per SQL string (statement separators are detected
  outside literals and comments); executable comments are rejected.
* Values are passed through ``params`` and bound by the driver.
* Read statements run inside ``START TRANSACTION READ ONLY`` so the MySQL
  server itself refuses any write, and the transaction is always rolled back.
* Write statements are limited to INSERT / UPDATE / DELETE / REPLACE, each
  gated by the matching tool permission; DDL, CALL, SET, USE, GRANT and other
  statements are refused (use the dedicated tools instead).
* UPDATE / DELETE without WHERE are refused.
* References to databases outside ``MCP_ALLOWED_DATABASES`` (and to system
  schemas) are refused.
"""

from __future__ import annotations

import re
from typing import Any

from ..errors import ErrorCategory, ToolExecutionError
from ..validators import (
    SYSTEM_DATABASES,
    SqlStatement,
    analyze_sql,
    count_placeholders,
    quote_identifier,
    referenced_qualifiers,
    strip_sql_literals,
)
from .common import Services, serialize_rows

_DML_TOOL = {
    "INSERT": ("insert_data",),
    "REPLACE": ("insert_data", "delete_data"),
    "UPDATE": ("update_data",),
    "DELETE": ("delete_data",),
    "WITH": ("update_data", "delete_data"),
}


def _check_params(sql: str, params: list[Any]) -> None:
    expected = count_placeholders(sql)
    if expected != len(params):
        raise ToolExecutionError(
            ErrorCategory.VALIDATION,
            f"The SQL has {expected} %s placeholder(s) but {len(params)} parameter(s) were given.",
        )
    for value in params:
        if isinstance(value, (dict, list)):
            raise ToolExecutionError(ErrorCategory.VALIDATION, "Parameters must be scalar values.")


def _check_database_references(svc: Services, cursor: Any, sql: str) -> None:
    qualifiers = referenced_qualifiers(sql)
    if not qualifiers:
        return
    blocked = qualifiers & SYSTEM_DATABASES
    if not blocked:
        cursor.execute("SHOW DATABASES")
        server_dbs = {str(next(iter(r.values()))).lower() for r in cursor.fetchall()}
        blocked = {q for q in qualifiers & server_dbs if not svc.permissions.database_visible(q)}
    if blocked:
        raise ToolExecutionError(
            ErrorCategory.PERMISSION_DENIED,
            "The query references a database that is not permitted by MCP_ALLOWED_DATABASES.",
        )


def _check_dml(svc: Services, sql: str, keyword: str) -> None:
    for tool in _DML_TOOL.get(keyword, ("update_data", "delete_data")):
        svc.permissions.check_tool(tool)
    body = strip_sql_literals(sql)
    if re.match(r"\s*\(*\s*(UPDATE|DELETE)\b", body, re.I) and not re.search(r"\bWHERE\b", body, re.I):
        raise ToolExecutionError(
            ErrorCategory.PERMISSION_DENIED,
            "UPDATE/DELETE without WHERE is refused in raw SQL. Use update_data/delete_data "
            "with allow_all_rows=true and confirmation instead.",
        )


def execute_query(
    svc: Services,
    sql: str,
    params: list[Any] | None = None,
    database: str | None = None,
    max_rows: int | None = None,
) -> dict[str, Any]:
    """Execute a single parameterized SQL statement."""
    params = list(params or [])
    db = svc.resolve_database(database)
    kind, keyword = analyze_sql(sql, svc.settings.mcp_max_sql_length)
    _check_params(sql, params)
    if keyword == "SHOW" and re.match(r"\s*SHOW\s+(DATABASES|SCHEMAS)\b", sql, re.I):
        raise ToolExecutionError(ErrorCategory.VALIDATION, "Use the list_databases tool instead.")
    limit = min(max_rows or svc.settings.mcp_max_rows, svc.settings.mcp_max_rows)

    if kind == "read":
        with svc.db.read_only() as cur:
            _check_database_references(svc, cur, sql)
            cur.execute(f"USE {quote_identifier(db, 'database')}")
            # Server-side cap for SELECTs without their own LIMIT; reset by the pool.
            cur.execute("SET SESSION sql_select_limit = %s", (limit + 1,))
            cur.execute(sql, tuple(params))
            rows = cur.fetchmany(limit + 1) if cur.with_rows else []
            columns = list(cur.column_names) if cur.with_rows else []
            if cur.with_rows:
                cur.fetchall()  # drain remaining rows so the connection is reusable
        truncated = len(rows) > limit
        rows = serialize_rows(rows[:limit])
        return {
            "database": db,
            "statement_type": keyword,
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "truncated": truncated,
        }

    if kind == "dml":
        svc.permissions.check_raw_write()
        _check_dml(svc, sql, keyword)
        with svc.db.transaction() as cur:
            _check_database_references(svc, cur, sql)
            cur.execute(f"USE {quote_identifier(db, 'database')}")
            cur.execute(sql, tuple(params))
            affected, last_id = cur.rowcount, cur.lastrowid
        return {
            "database": db,
            "statement_type": keyword,
            "affected_rows": affected,
            "last_insert_id": last_id or None,
        }

    raise ToolExecutionError(
        ErrorCategory.PERMISSION_DENIED,
        f"{keyword} statements are not allowed in execute_query. Use the dedicated tools "
        "(create_table, alter_table, drop_table, create_database, ...) for schema changes.",
    )


def execute_transaction(
    svc: Services, statements: list[SqlStatement], database: str | None = None
) -> dict[str, Any]:
    """Run several DML statements atomically; any failure rolls back all of them."""
    db = svc.resolve_database(database)
    if not statements:
        raise ToolExecutionError(ErrorCategory.MISSING_PARAMETER, "'statements' must not be empty.")
    if len(statements) > svc.settings.mcp_max_transaction_statements:
        raise ToolExecutionError(
            ErrorCategory.VALIDATION,
            f"Too many statements; the limit is {svc.settings.mcp_max_transaction_statements}.",
        )
    # Validate everything before touching the database.
    kinds: list[str] = []
    for index, stmt in enumerate(statements):
        try:
            kind, keyword = analyze_sql(stmt.sql, svc.settings.mcp_max_sql_length)
            _check_params(stmt.sql, stmt.params)
            if kind == "dml":
                _check_dml(svc, stmt.sql, keyword)
            elif kind != "read":
                raise ToolExecutionError(
                    ErrorCategory.PERMISSION_DENIED,
                    f"{keyword} is not allowed in a transaction (DDL commits implicitly and cannot be "
                    "rolled back). Only SELECT/INSERT/UPDATE/DELETE/REPLACE are permitted.",
                )
        except ToolExecutionError as exc:
            exc.details = {**exc.details, "statement_index": index}
            raise
        kinds.append(kind)

    results: list[dict[str, Any]] = []
    current = -1
    try:
        with svc.db.transaction() as cur:
            for stmt in statements:
                _check_database_references(svc, cur, stmt.sql)
            cur.execute(f"USE {quote_identifier(db, 'database')}")
            for current, (stmt, kind) in enumerate(zip(statements, kinds)):
                cur.execute(stmt.sql, tuple(stmt.params))
                if kind == "read" and cur.with_rows:
                    rows = cur.fetchmany(svc.settings.mcp_max_rows)
                    cur.fetchall()
                    results.append({"index": current, "rows": serialize_rows(rows), "row_count": len(rows)})
                else:
                    results.append(
                        {"index": current, "affected_rows": cur.rowcount, "last_insert_id": cur.lastrowid or None}
                    )
    except ToolExecutionError as exc:
        raise ToolExecutionError(
            ErrorCategory.TRANSACTION_FAILED if exc.category is ErrorCategory.UNEXPECTED else exc.category,
            f"Transaction rolled back: {exc.message}",
            details={**exc.details, "failed_statement_index": current, "rolled_back": True},
            errno=exc.errno,
        ) from None
    return {"database": db, "committed": True, "statement_count": len(statements), "results": results}
