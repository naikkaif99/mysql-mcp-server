"""Operation-level access control.

Every tool belongs to one permission group. Administrators enable groups or
individual tools through ``MCP_ENABLED_TOOLS`` / ``MCP_DISABLED_TOOLS`` and
restrict reachable databases through ``MCP_ALLOWED_DATABASES``.

These checks are an additional layer on top of MySQL's own privileges, which
are always enforced by the server for the configured account and are never
bypassed.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import Settings
from .errors import ErrorCategory, ToolExecutionError
from .validators import SYSTEM_DATABASES, validate_identifier

READ = "read"
WRITE = "write"
DDL = "ddl"
DESTRUCTIVE = "destructive"
ADMIN = "admin"
GROUPS = (READ, WRITE, DDL, DESTRUCTIVE, ADMIN)

TOOL_GROUPS: dict[str, str] = {
    # Database management
    "list_databases": READ,
    "create_database": ADMIN,
    "drop_database": DESTRUCTIVE,
    # Table management
    "list_tables": READ,
    "describe_table": READ,
    "create_table": DDL,
    "alter_table": DDL,
    "rename_table": DDL,
    "drop_table": DESTRUCTIVE,
    # Data operations
    "select_data": READ,
    "insert_data": WRITE,
    "bulk_insert_data": WRITE,
    "update_data": WRITE,
    "delete_data": WRITE,
    "truncate_table": DESTRUCTIVE,
    # Query operations
    "execute_query": READ,
    "execute_transaction": WRITE,
    # Database information
    "get_table_schema": READ,
    "get_table_indexes": READ,
    "get_table_constraints": READ,
    "get_database_status": READ,
}

# Tools that always require an explicit confirm=<object name> argument.
CONFIRMATION_TOOLS = frozenset(
    {"drop_database", "drop_table", "truncate_table", "create_database"}
)


@dataclass(frozen=True)
class PermissionManager:
    """Evaluate tool and database access against the configured policy."""

    enabled_tools: frozenset[str]
    allowed_databases: frozenset[str]
    allow_any_database: bool
    require_confirmation: bool
    allow_raw_write_sql: bool

    @classmethod
    def from_settings(cls, settings: Settings) -> "PermissionManager":
        """Build the effective policy from settings."""
        enabled: set[str] = set()
        for token in (t.lower() for t in settings.mcp_enabled_tools):
            if token == "all":
                enabled.update(TOOL_GROUPS)
            elif token in GROUPS:
                enabled.update(t for t, g in TOOL_GROUPS.items() if g == token)
            elif token in TOOL_GROUPS:
                enabled.add(token)
            else:
                raise ValueError(f"Unknown entry in MCP_ENABLED_TOOLS: {token!r}")
        for token in (t.lower() for t in settings.mcp_disabled_tools):
            if token in GROUPS:
                enabled.difference_update(t for t, g in TOOL_GROUPS.items() if g == token)
            elif token in TOOL_GROUPS:
                enabled.discard(token)
            else:
                raise ValueError(f"Unknown entry in MCP_DISABLED_TOOLS: {token!r}")

        allowed = settings.allowed_databases
        allow_any = "*" in allowed
        names = frozenset(d.lower() for d in allowed if d != "*")
        return cls(
            enabled_tools=frozenset(enabled),
            allowed_databases=names,
            allow_any_database=allow_any,
            require_confirmation=settings.mcp_require_confirmation,
            allow_raw_write_sql=settings.mcp_allow_raw_write_sql,
        )

    def is_enabled(self, tool: str) -> bool:
        """Return True if the tool is enabled by policy."""
        return tool in self.enabled_tools

    def check_tool(self, tool: str) -> None:
        """Raise if the tool is not enabled."""
        if not self.is_enabled(tool):
            group = TOOL_GROUPS.get(tool, "unknown")
            raise ToolExecutionError(
                ErrorCategory.PERMISSION_DENIED,
                f"The '{tool}' operation is disabled by the server's permission policy "
                f"(group '{group}'). A database administrator must enable it in MCP_ENABLED_TOOLS.",
            )

    def check_database(self, database: str) -> str:
        """Validate a database name and ensure the policy allows access to it."""
        validate_identifier(database, "database")
        lowered = database.lower()
        if lowered in SYSTEM_DATABASES:
            raise ToolExecutionError(
                ErrorCategory.PERMISSION_DENIED,
                "System databases cannot be accessed through this server.",
            )
        if not self.allow_any_database and lowered not in self.allowed_databases:
            raise ToolExecutionError(
                ErrorCategory.PERMISSION_DENIED,
                "Access to this database is not permitted by MCP_ALLOWED_DATABASES.",
                details={"database": database},
            )
        return database

    def database_visible(self, database: str) -> bool:
        """Return True if a database should be listed to clients."""
        lowered = database.lower()
        if lowered in SYSTEM_DATABASES:
            return False
        return self.allow_any_database or lowered in self.allowed_databases

    def check_raw_write(self) -> None:
        """Raise unless raw write SQL is enabled."""
        if not self.allow_raw_write_sql:
            raise ToolExecutionError(
                ErrorCategory.PERMISSION_DENIED,
                "Raw write SQL is disabled (MCP_ALLOW_RAW_WRITE_SQL=false). Use insert_data, "
                "update_data or delete_data, or ask an administrator to enable it.",
            )
