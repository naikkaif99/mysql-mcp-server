"""MCP server initialization (STDIO transport).

Run with ``python -m mysql_mcp``. Nothing in this package writes to stdout,
which is reserved for the MCP protocol; logs go to stderr and the log file.
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from mcp.server.mcpserver import MCPServer

from . import __version__
from .config import Settings, get_settings
from .connection import ConnectionManager
from .logging_setup import configure_logging, get_logger
from .operations.common import Services
from .permissions import PermissionManager
from .tools import register_tools

SERVER_INSTRUCTIONS = """\
MySQL database server. Choose the single most specific tool for the user's request:
- Discover structure first: list_tables, describe_table, get_table_schema, get_table_constraints
  (relationships), get_table_indexes. Never guess table or column names.
- Read data: select_data for one table; execute_query for joins/aggregates (read-only).
- Change data: insert_data, bulk_insert_data, update_data, delete_data, or execute_transaction
  when several changes must succeed or fail together.
- Schema changes (create_table, alter_table, rename_table) only when the user explicitly asks.
- Destructive tools (drop_table, drop_database, truncate_table, delete/update of all rows,
  alter_table drops) require the user's explicit approval and confirm=<object name>.
  Never supply confirm without asking the user first.
- Every response has success=true/false; on failure read error.category and error.message.
"""


def build_server(settings: Settings | None = None) -> tuple[MCPServer, Services]:
    """Create the MCP server and its services without starting a transport."""
    settings = settings or get_settings()
    permissions = PermissionManager.from_settings(settings)
    manager = ConnectionManager(settings)
    services = Services(settings=settings, permissions=permissions, db=manager)

    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[None]:
        try:
            yield
        finally:
            manager.close()
            get_logger().info("connection pool closed")

    server = MCPServer(
        name="mysql-mcp",
        title="MySQL Database",
        version=__version__,
        instructions=SERVER_INSTRUCTIONS,
        log_level=settings.mcp_log_level,  # type: ignore[arg-type]
        lifespan=lifespan,
    )
    register_tools(server, services)
    return server, services


def main() -> None:
    """Entry point: configure logging, build the server and serve over STDIO."""
    try:
        settings = get_settings()
    except Exception as exc:  # invalid/missing configuration
        print(f"mysql-mcp: configuration error: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    configure_logging(settings.mcp_log_level, settings.mcp_log_file or None)
    logger = get_logger()
    try:
        server, services = build_server(settings)
    except ValueError as exc:
        logger.error("invalid permission configuration: %s", exc)
        raise SystemExit(2) from None
    logger.info(
        "starting mysql-mcp server",
        extra={"database": settings.db_name, "operation": "startup", "status": "starting"},
    )
    logger.info("enabled tools: %s", ", ".join(sorted(services.permissions.enabled_tools)))
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
