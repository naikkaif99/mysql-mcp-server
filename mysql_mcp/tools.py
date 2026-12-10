"""MCP tool definitions.

Each database operation is registered as its own MCP tool with a description
written for tool selection by an AI agent and a typed input schema. All tools
share one execution wrapper that enforces the permission policy, measures
duration, writes an audit log entry and returns a uniform response:

    {"success": true,  "tool": ..., "data": {...}, "duration_ms": ...}
    {"success": false, "tool": ..., "error": {"category": ..., "message": ...}, "duration_ms": ...}
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from mcp_types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field

from .errors import to_tool_error
from .logging_setup import get_logger
from .operations import data as data_ops
from .operations import database as database_ops
from .operations import info as info_ops
from .operations import query as query_ops
from .operations import tables as table_ops
from .operations.common import Services
from .permissions import TOOL_GROUPS
from .validators import (
    AlterOperation,
    ColumnDefinition,
    Condition,
    ForeignKeyDefinition,
    IndexDefinition,
    OrderBy,
    SqlStatement,
)

# ----------------------------------------------------------------- shared types

DatabaseArg = Annotated[
    str | None,
    Field(description="Database name. Omit to use the server's default database (DB_NAME)."),
]

TableArg = Annotated[
    str,
    Field(description="Exact table name (use list_tables to discover names).")
]

ConfirmArg = Annotated[
    str | None,
    Field(
        description="Safety confirmation. Must exactly equal the name of the object being changed. "
        "Only supply it after the user has explicitly approved this destructive action."
    ),
]

WhereArg = Annotated[
    list[Condition] | None,
    Field(description="Filter conditions, e.g. [{\"column\": \"id\", \"op\": \"=\", \"value\": 5}]."),
]

MatchArg = Annotated[
    Literal["all", "any"],
    Field(description="'all' joins conditions with AND, 'any' with OR.")
]

READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False
)

WRITE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False
)

DESTRUCTIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=False
)

OPERATION_TYPES = {
    "list_databases": "read",
    "create_database": "ddl",
    "drop_database": "ddl",
    "list_tables": "read",
    "describe_table": "read",
    "create_table": "ddl",
    "alter_table": "ddl",
    "rename_table": "ddl",
    "drop_table": "ddl",
    "select_data": "read",
    "insert_data": "insert",
    "bulk_insert_data": "insert",
    "update_data": "update",
    "delete_data": "delete",
    "truncate_table": "ddl",
    "execute_query": "query",
    "execute_transaction": "transaction",
    "get_table_schema": "read",
    "get_table_indexes": "read",
    "get_table_constraints": "read",
    "get_database_status": "read",
}


def _client_id(ctx: Context | None) -> str | None:
    """Best-effort client identifier from the MCP initialize handshake."""

    if ctx is None:
        return None

    try:
        params = ctx.session.client_params
        info_ = getattr(params, "client_info", None)

        if info_ is not None:
            return f"{info_.name}/{info_.version}"

    except Exception:
        return None

    return None


def _request_id(ctx: Context | None) -> str | None:
    if ctx is None:
        return None

    try:
        return ctx.request_id
    except Exception:
        return None


def execute_tool(
    svc: Services,
    tool: str,
    func: Callable[..., dict[str, Any]],
    ctx: Context | None = None,
    *,
    database_name: str | None = None,
    table_name: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Run one tool with permission checks, error translation and audit logging."""

    start = time.perf_counter()
    logger = get_logger()

    audit = {
        "tool": tool,
        "operation": OPERATION_TYPES.get(tool, "unknown"),
        "database": database_name or svc.settings.db_name,
        "table": table_name,
        "client": _client_id(ctx),
        "request_id": _request_id(ctx),
    }

    try:
        svc.permissions.check_tool(tool)

        result = func(svc, **kwargs)

        duration = round((time.perf_counter() - start) * 1000, 2)

        logger.info(
            "tool succeeded",
            extra={
                **audit,
                "status": "success",
                "duration_ms": duration
            }
        )

        return {
            "success": True,
            "tool": tool,
            "data": result,
            "duration_ms": duration
        }

    except Exception as exc:
        error = to_tool_error(exc)

        duration = round((time.perf_counter() - start) * 1000, 2)

        level = (
            logger.error
            if error.category.value == "unexpected_error"
            else logger.warning
        )

        level(
            "tool failed",
            extra={
                **audit,
                "status": "error",
                "duration_ms": duration,
                "error_category": error.category.value
            },
        )

        if error.category.value == "unexpected_error":
            logger.debug("unexpected error type: %s", type(exc).__name__)

        return {
            "success": False,
            "tool": tool,
            "error": error.to_dict(),
            "duration_ms": duration
        }


def run_tool(*args: Any, **kwargs: Any) -> CallToolResult:
    """Run a tool via execute_tool and wrap the response for MCP."""

    response = execute_tool(*args, **kwargs)

    return CallToolResult(
        content=[
            TextContent(
                type="text",
                text=json.dumps(
                    response,
                    default=str,
                    ensure_ascii=False
                )
            )
        ],
        structured_content=response,
        is_error=not response["success"],
    )


def register_tools(server: MCPServer, svc: Services) -> list[str]:
    """Register only enabled database tools. Returns registered names."""

    registered_tools: list[str] = []

    def describe(name: str, text: str) -> str:
        group = TOOL_GROUPS[name]

        status = (
            "enabled"
            if svc.permissions.is_enabled(name)
            else "DISABLED by server policy"
        )

        return f"{text}\n\nPermission group: {group} ({status})."

    def register_tool_if_enabled(**kwargs: Any):
        name = kwargs["name"]

        if not svc.permissions.is_enabled(name):
            return lambda func: func

        decorator = server.tool(**kwargs)

        def register(func):
            registered_tools.append(name)
            return decorator(func)

        return register

    # ===================================================== Database management

    @register_tool_if_enabled(
        name="list_databases",
        description=describe(
            "list_databases",
            "List the databases this server is allowed to access (system schemas are hidden). "
            "Use first when the user asks which databases exist."
        ),
        annotations=READ_ONLY,
    )
    def list_databases_tool(ctx: Context) -> CallToolResult:
        return run_tool(
            svc,
            "list_databases",
            database_ops.list_databases,
            ctx
        )

    @register_tool_if_enabled(
        name="create_database",
        description=describe(
            "create_database",
            "Create a NEW database. Only use when the user explicitly asks to create a database. "
            "Requires confirm=<database name> after explicit user approval."
        ),
        annotations=WRITE,
    )
    def create_database_tool(
        ctx: Context,
        name: Annotated[str, Field(description="Name of the database to create.")],
        confirm: ConfirmArg = None,
        charset: Annotated[str, Field(description="Character set, e.g. utf8mb4.")] = "utf8mb4",
        collation: Annotated[str | None, Field(description="Optional collation, e.g. utf8mb4_unicode_ci.")] = None,
    ) -> CallToolResult:
        return run_tool(
            svc,
            "create_database",
            database_ops.create_database,
            ctx,
            database_name=name,
            name=name,
            confirm=confirm,
            charset=charset,
            collation=collation
        )

    @register_tool_if_enabled(
        name="drop_database",
        description=describe(
            "drop_database",
            "PERMANENTLY delete an entire database and all its tables. Destructive and irreversible. "
            "Never call without explicit user approval; requires confirm=<database name>. "
            "The default database (DB_NAME) can never be dropped."
        ),
        annotations=DESTRUCTIVE,
    )
    def drop_database_tool(
        ctx: Context,
        name: Annotated[str, Field(description="Database to drop.")],
        confirm: ConfirmArg = None,
    ) -> CallToolResult:
        return run_tool(
            svc,
            "drop_database",
            database_ops.drop_database,
            ctx,
            database_name=name,
            name=name,
            confirm=confirm
        )

    # ========================================================== Table management

    @register_tool_if_enabled(
        name="list_tables",
        description=describe(
            "list_tables",
            "List tables (and views) in a database with engine, estimated row count and size. "
            "Use to discover table names before any table or data operation."
        ),
        annotations=READ_ONLY,
    )
    def list_tables_tool(
        ctx: Context,
        database: DatabaseArg = None,
        include_views: Annotated[bool, Field(description="Include views in the result.")] = True,
    ) -> CallToolResult:
        return run_tool(
            svc,
            "list_tables",
            table_ops.list_tables,
            ctx,
            database_name=database,
            database=database,
            include_views=include_views
        )

    @register_tool_if_enabled(
        name="describe_table",
        description=describe(
            "describe_table",
            "Show a table's columns: name, type, nullability, default, key and extra flags. "
            "Use before inserting/updating to learn exact column names and types."
        ),
        annotations=READ_ONLY,
    )
    def describe_table_tool(
        ctx: Context,
        table: TableArg,
        database: DatabaseArg = None
    ) -> CallToolResult:
        return run_tool(
            svc,
            "describe_table",
            table_ops.describe_table,
            ctx,
            database_name=database,
            table_name=table,
            table=table,
            database=database
        )

    @register_tool_if_enabled(
        name="create_table",
        description=describe(
            "create_table",
            "Create a NEW table from structured column definitions, with optional primary key, "
            "indexes and foreign keys. Only when the user asks to create a table."
        ),
        annotations=WRITE,
    )
    def create_table_tool(
        ctx: Context,
        table: Annotated[str, Field(description="Name of the new table.")],
        columns: Annotated[list[ColumnDefinition], Field(description="Column definitions.", min_length=1)],
        database: DatabaseArg = None,
        primary_key: Annotated[list[str] | None, Field(description="Primary key column names.")] = None,
        indexes: Annotated[list[IndexDefinition] | None, Field(description="Secondary indexes.")] = None,
        foreign_keys: Annotated[list[ForeignKeyDefinition] | None, Field(description="Foreign keys.")] = None,
        engine: Annotated[str, Field(description="Storage engine.")] = "InnoDB",
        charset: Annotated[str, Field(description="Default character set.")] = "utf8mb4",
        comment: Annotated[str | None, Field(description="Table comment.")] = None,
        if_not_exists: Annotated[bool, Field(description="Do nothing if the table already exists.")] = False,
    ) -> CallToolResult:
        return run_tool(
            svc,
            "create_table",
            table_ops.create_table,
            ctx,
            database_name=database,
            table_name=table,
            table=table,
            columns=columns,
            database=database,
            primary_key=primary_key,
            indexes=indexes,
            foreign_keys=foreign_keys,
            engine=engine,
            charset=charset,
            comment=comment,
            if_not_exists=if_not_exists
        )

    @register_tool_if_enabled(
        name="alter_table",
        description=describe(
            "alter_table",
            "Change an EXISTING table's structure: add/modify/rename/drop columns, add/drop indexes, "
            "foreign keys or primary key. Only when the user explicitly asks to change a table. "
            "drop_*/modify_column operations are destructive and require confirm=<table name>."
        ),
        annotations=DESTRUCTIVE,
    )
    def alter_table_tool(
        ctx: Context,
        table: TableArg,
        operations: Annotated[list[AlterOperation], Field(description="Operations to apply in order.", min_length=1)],
        database: DatabaseArg = None,
        confirm: ConfirmArg = None,
    ) -> CallToolResult:
        return run_tool(
            svc,
            "alter_table",
            table_ops.alter_table,
            ctx,
            database_name=database,
            table_name=table,
            table=table,
            operations=operations,
            database=database,
            confirm=confirm
        )

    @register_tool_if_enabled(
        name="rename_table",
        description=describe(
            "rename_table",
            "Rename an existing table within the same database."
        ),
        annotations=WRITE,
    )
    def rename_table_tool(
        ctx: Context,
        table: TableArg,
        new_name: Annotated[str, Field(description="New table name.")],
        database: DatabaseArg = None,
    ) -> CallToolResult:
        return run_tool(
            svc,
            "rename_table",
            table_ops.rename_table,
            ctx,
            database_name=database,
            table_name=table,
            table=table,
            new_name=new_name,
            database=database
        )

    @register_tool_if_enabled(
        name="drop_table",
        description=describe(
            "drop_table",
            "PERMANENTLY delete a table and all its data. Destructive and irreversible. Never call "
            "without explicit user approval; requires confirm=<table name>."
        ),
        annotations=DESTRUCTIVE,
    )
    def drop_table_tool(
        ctx: Context,
        table: TableArg,
        confirm: ConfirmArg = None,
        database: DatabaseArg = None,
        if_exists: Annotated[bool, Field(description="Succeed without error if the table is missing.")] = False,
    ) -> CallToolResult:
        return run_tool(
            svc,
            "drop_table",
            table_ops.drop_table,
            ctx,
            database_name=database,
            table_name=table,
            table=table,
            confirm=confirm,
            database=database,
            if_exists=if_exists
        )

    # =========================================================== Data operations

    @register_tool_if_enabled(
        name="select_data",
        description=describe(
            "select_data",
            "Read rows from ONE table with optional column list, structured WHERE filters, ordering "
            "and paging. Preferred for simple reads; use execute_query for joins/aggregates."
        ),
        annotations=READ_ONLY,
    )
    def select_data_tool(
        ctx: Context,
        table: TableArg,
        database: DatabaseArg = None,
        columns: Annotated[list[str] | None, Field(description="Columns to return (default all).")] = None,
        where: WhereArg = None,
        match: MatchArg = "all",
        order_by: Annotated[list[OrderBy] | None, Field(description="Sort order.")] = None,
        limit: Annotated[int, Field(description="Maximum rows to return (capped by server).", ge=1)] = 100,
        offset: Annotated[int, Field(description="Rows to skip for paging.", ge=0)] = 0,
        distinct: Annotated[bool, Field(description="Return only distinct rows.")] = False,
    ) -> CallToolResult:
        return run_tool(
            svc,
            "select_data",
            data_ops.select_data,
            ctx,
            database_name=database,
            table_name=table,
            table=table,
            database=database,
            columns=columns,
            where=where,
            match=match,
            order_by=order_by,
            limit=limit,
            offset=offset,
            distinct=distinct
        )

    @register_tool_if_enabled(
        name="insert_data",
        description=describe(
            "insert_data",
            "Insert ONE row into a table. 'data' maps column names to values. "
            "Use bulk_insert_data for many rows."
        ),
        annotations=WRITE,
    )
    def insert_data_tool(
        ctx: Context,
        table: TableArg,
        data: Annotated[dict[str, Any], Field(description="Column -> value mapping.")],
        database: DatabaseArg = None,
    ) -> CallToolResult:
        return run_tool(
            svc,
            "insert_data",
            data_ops.insert_data,
            ctx,
            database_name=database,
            table_name=table,
            table=table,
            data=data,
            database=database
        )

    @register_tool_if_enabled(
        name="bulk_insert_data",
        description=describe(
            "bulk_insert_data",
            "Insert MANY rows into one table atomically (all rows or none). Every row must have "
            "the same columns."
        ),
        annotations=WRITE,
    )
    def bulk_insert_data_tool(
        ctx: Context,
        table: TableArg,
        rows: Annotated[list[dict[str, Any]], Field(description="Rows to insert.", min_length=1)],
        database: DatabaseArg = None,
    ) -> CallToolResult:
        return run_tool(
            svc,
            "bulk_insert_data",
            data_ops.bulk_insert_data,
            ctx,
            database_name=database,
            table_name=table,
            table=table,
            rows=rows,
            database=database
        )

    @register_tool_if_enabled(
        name="update_data",
        description=describe(
            "update_data",
            "Update existing rows of one table. 'values' maps columns to new values; 'where' selects "
            "the rows and is required. Updating every row needs allow_all_rows=true and "
            "confirm=<table name> after explicit user approval."
        ),
        annotations=WRITE,
    )
    def update_data_tool(
        ctx: Context,
        table: TableArg,
        values: Annotated[dict[str, Any], Field(description="Column -> new value mapping.")],
        where: WhereArg = None,
        match: MatchArg = "all",
        database: DatabaseArg = None,
        allow_all_rows: Annotated[bool, Field(description="Allow an update without WHERE.")] = False,
        confirm: ConfirmArg = None,
    ) -> CallToolResult:
        return run_tool(
            svc,
            "update_data",
            data_ops.update_data,
            ctx,
            database_name=database,
            table_name=table,
            table=table,
            values=values,
            where=where,
            match=match,
            database=database,
            allow_all_rows=allow_all_rows,
            confirm=confirm
        )

    @register_tool_if_enabled(
        name="delete_data",
        description=describe(
            "delete_data",
            "Delete specific rows from one table selected by 'where' (required). Deleting every row "
            "needs allow_all_rows=true and confirm=<table name> after explicit user approval."
        ),
        annotations=DESTRUCTIVE,
    )
    def delete_data_tool(
        ctx: Context,
        table: TableArg,
        where: WhereArg = None,
        match: MatchArg = "all",
        database: DatabaseArg = None,
        allow_all_rows: Annotated[bool, Field(description="Allow a delete without WHERE.")] = False,
        confirm: ConfirmArg = None,
    ) -> CallToolResult:
        return run_tool(
            svc,
            "delete_data",
            data_ops.delete_data,
            ctx,
            database_name=database,
            table_name=table,
            table=table,
            where=where,
            match=match,
            database=database,
            allow_all_rows=allow_all_rows,
            confirm=confirm
        )

    @register_tool_if_enabled(
        name="truncate_table",
        description=describe(
            "truncate_table",
            "Remove ALL rows from a table instantly (cannot be rolled back; resets AUTO_INCREMENT). "
            "Never call without explicit user approval; requires confirm=<table name>."
        ),
        annotations=DESTRUCTIVE,
    )
    def truncate_table_tool(
        ctx: Context,
        table: TableArg,
        confirm: ConfirmArg = None,
        database: DatabaseArg = None
    ) -> CallToolResult:
        return run_tool(
            svc,
            "truncate_table",
            table_ops.truncate_table,
            ctx,
            database_name=database,
            table_name=table,
            table=table,
            confirm=confirm,
            database=database
        )

    # ========================================================== Query operations

    @register_tool_if_enabled(
        name="execute_query",
        description=describe(
            "execute_query",
            "Run ONE custom SQL statement with %s placeholders and 'params' values. Use for joins, "
            "aggregates, GROUP BY and other reads the structured tools cannot express. SELECT/SHOW/"
            "EXPLAIN run in a read-only transaction. INSERT/UPDATE/DELETE need "
            "MCP_ALLOW_RAW_WRITE_SQL; DDL is refused (use the dedicated tools)."
        ),
        annotations=READ_ONLY,
    )
    def execute_query_tool(
        ctx: Context,
        sql: Annotated[str, Field(description="A single SQL statement using %s placeholders.")],
        params: Annotated[list[Any] | None, Field(description="Values for the %s placeholders, in order.")] = None,
        database: DatabaseArg = None,
        max_rows: Annotated[int | None, Field(description="Maximum rows to return.", ge=1)] = None,
    ) -> CallToolResult:
        return run_tool(
            svc,
            "execute_query",
            query_ops.execute_query,
            ctx,
            database_name=database,
            sql=sql,
            params=params,
            database=database,
            max_rows=max_rows
        )

    @register_tool_if_enabled(
        name="execute_transaction",
        description=describe(
            "execute_transaction",
            "Run several INSERT/UPDATE/DELETE/SELECT statements atomically in one transaction. If any "
            "statement fails, ALL changes are rolled back. Use when related changes must succeed "
            "together (e.g. parent and child rows)."
        ),
        annotations=WRITE,
    )
    def execute_transaction_tool(
        ctx: Context,
        statements: Annotated[list[SqlStatement], Field(description="Statements in execution order.", min_length=1)],
        database: DatabaseArg = None,
    ) -> CallToolResult:
        return run_tool(
            svc,
            "execute_transaction",
            query_ops.execute_transaction,
            ctx,
            database_name=database,
            statements=statements,
            database=database
        )

    # ====================================================== Database information

    @register_tool_if_enabled(
        name="get_table_schema",
        description=describe(
            "get_table_schema",
            "Get a table's full definition: CREATE TABLE statement, engine, collation and detailed columns."
        ),
        annotations=READ_ONLY,
    )
    def get_table_schema_tool(
        ctx: Context,
        table: TableArg,
        database: DatabaseArg = None
    ) -> CallToolResult:
        return run_tool(
            svc,
            "get_table_schema",
            info_ops.get_table_schema,
            ctx,
            database_name=database,
            table_name=table,
            table=table,
            database=database
        )

    @register_tool_if_enabled(
        name="get_table_indexes",
        description=describe(
            "get_table_indexes",
            "List a table's indexes (primary, unique, secondary) with their ordered columns."
        ),
        annotations=READ_ONLY,
    )
    def get_table_indexes_tool(
        ctx: Context,
        table: TableArg,
        database: DatabaseArg = None
    ) -> CallToolResult:
        return run_tool(
            svc,
            "get_table_indexes",
            info_ops.get_table_indexes,
            ctx,
            database_name=database,
            table_name=table,
            table=table,
            database=database
        )

    @register_tool_if_enabled(
        name="get_table_constraints",
        description=describe(
            "get_table_constraints",
            "List a table's constraints (PRIMARY KEY, UNIQUE, FOREIGN KEY with referenced table, CHECK) "
            "and which other tables reference it. Use to understand relationships between tables."
        ),
        annotations=READ_ONLY,
    )
    def get_table_constraints_tool(
        ctx: Context,
        table: TableArg,
        database: DatabaseArg = None
    ) -> CallToolResult:
        return run_tool(
            svc,
            "get_table_constraints",
            info_ops.get_table_constraints,
            ctx,
            database_name=database,
            table_name=table,
            table=table,
            database=database
        )

    @register_tool_if_enabled(
        name="get_database_status",
        description=describe(
            "get_database_status",
            "Check connectivity and get server version, uptime, connection counts and database size. "
            "Use for health checks or when the user asks about the database server."
        ),
        annotations=READ_ONLY,
    )
    def get_database_status_tool(
        ctx: Context,
        database: DatabaseArg = None
    ) -> CallToolResult:
        return run_tool(
            svc,
            "get_database_status",
            info_ops.get_database_status,
            ctx,
            database_name=database,
            database=database
        )

    return registered_tools