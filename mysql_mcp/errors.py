"""Centralized error handling.

Every failure is converted into a :class:`ToolExecutionError` with a stable
``category`` and a safe, user-facing message. Raw driver messages (which can
contain row values, host names or user names) are never returned, except for
the "near '...'" fragment of a syntax error, which only echoes the caller's own
SQL and is needed to fix it.
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Any

import mysql.connector
from mysql.connector import errors as mysql_errors


class ErrorCategory(str, Enum):
    """Stable error categories returned to MCP clients."""

    VALIDATION = "validation_error"
    MISSING_PARAMETER = "missing_parameter"
    INVALID_DATABASE = "invalid_database"
    INVALID_TABLE = "invalid_table"
    INVALID_COLUMN = "invalid_column"
    PERMISSION_DENIED = "permission_denied"
    CONFIRMATION_REQUIRED = "confirmation_required"
    DB_PERMISSION_DENIED = "database_permission_denied"
    CONNECTION = "connection_error"
    DUPLICATE_RECORD = "duplicate_record"
    ALREADY_EXISTS = "already_exists"
    FOREIGN_KEY_VIOLATION = "foreign_key_violation"
    SQL_SYNTAX = "sql_syntax_error"
    DATA_ERROR = "data_error"
    TIMEOUT = "timeout"
    TRANSACTION_FAILED = "transaction_failed"
    UNEXPECTED = "unexpected_error"


class ToolExecutionError(ValueError):
    """A safe, categorized error raised by any layer of the server.

    Subclasses ``ValueError`` so that, when raised inside a Pydantic validator
    of a tool input model, it is reported as a normal schema validation error.
    """

    def __init__(
        self,
        category: ErrorCategory,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        errno: int | None = None,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.message = message
        self.details = details or {}
        self.errno = errno

    def to_dict(self) -> dict[str, Any]:
        """Serialize for the MCP response."""
        payload: dict[str, Any] = {"category": self.category.value, "message": self.message}
        if self.errno is not None:
            payload["mysql_errno"] = self.errno
        if self.details:
            payload["details"] = self.details
        return payload


# errno -> (category, safe message)
_ERRNO_MAP: dict[int, tuple[ErrorCategory, str]] = {
    # Authentication / connectivity
    1045: (ErrorCategory.CONNECTION, "Authentication with the MySQL server failed."),
    1040: (ErrorCategory.CONNECTION, "The MySQL server has too many connections."),
    2003: (ErrorCategory.CONNECTION, "Cannot connect to the MySQL server."),
    2005: (ErrorCategory.CONNECTION, "Unknown MySQL server host."),
    2006: (ErrorCategory.CONNECTION, "The MySQL server has gone away."),
    2013: (ErrorCategory.CONNECTION, "Lost connection to the MySQL server during the query."),
    2055: (ErrorCategory.CONNECTION, "Lost connection to the MySQL server."),
    # Privileges enforced by MySQL itself
    1044: (ErrorCategory.DB_PERMISSION_DENIED, "The MySQL account lacks access to this database."),
    1142: (ErrorCategory.DB_PERMISSION_DENIED, "The MySQL account lacks the privilege for this command."),
    1143: (ErrorCategory.DB_PERMISSION_DENIED, "The MySQL account lacks the column privilege."),
    1227: (ErrorCategory.DB_PERMISSION_DENIED, "The MySQL account lacks the privilege for this operation."),
    1370: (ErrorCategory.DB_PERMISSION_DENIED, "The MySQL account lacks the routine privilege."),
    1792: (ErrorCategory.PERMISSION_DENIED, "Write attempted inside a read-only query."),
    # Unknown objects
    1049: (ErrorCategory.INVALID_DATABASE, "The database does not exist."),
    1008: (ErrorCategory.INVALID_DATABASE, "The database does not exist."),
    1146: (ErrorCategory.INVALID_TABLE, "The table does not exist."),
    1051: (ErrorCategory.INVALID_TABLE, "The table does not exist."),
    1054: (ErrorCategory.INVALID_COLUMN, "Unknown column."),
    1091: (ErrorCategory.INVALID_COLUMN, "The column or key does not exist."),
    1176: (ErrorCategory.VALIDATION, "The index does not exist."),
    # Existing objects
    1007: (ErrorCategory.ALREADY_EXISTS, "The database already exists."),
    1050: (ErrorCategory.ALREADY_EXISTS, "The table already exists."),
    1060: (ErrorCategory.ALREADY_EXISTS, "Duplicate column name."),
    1061: (ErrorCategory.ALREADY_EXISTS, "Duplicate index name."),
    1826: (ErrorCategory.ALREADY_EXISTS, "Duplicate foreign key constraint name."),
    # Integrity
    1062: (ErrorCategory.DUPLICATE_RECORD, "A record with the same unique key already exists."),
    1586: (ErrorCategory.DUPLICATE_RECORD, "A record with the same unique key already exists."),
    1451: (ErrorCategory.FOREIGN_KEY_VIOLATION, "The row is referenced by a foreign key in another table."),
    1452: (ErrorCategory.FOREIGN_KEY_VIOLATION, "The referenced parent row does not exist (foreign key)."),
    1216: (ErrorCategory.FOREIGN_KEY_VIOLATION, "The referenced parent row does not exist (foreign key)."),
    1217: (ErrorCategory.FOREIGN_KEY_VIOLATION, "The row is referenced by a foreign key in another table."),
    1215: (ErrorCategory.FOREIGN_KEY_VIOLATION, "The foreign key constraint definition is invalid."),
    3780: (ErrorCategory.FOREIGN_KEY_VIOLATION, "Foreign key columns have incompatible types."),
    # Syntax
    1064: (ErrorCategory.SQL_SYNTAX, "SQL syntax error."),
    1149: (ErrorCategory.SQL_SYNTAX, "SQL syntax error."),
    # Data
    1048: (ErrorCategory.DATA_ERROR, "A column that cannot be NULL received NULL."),
    1364: (ErrorCategory.DATA_ERROR, "A required column has no value and no default."),
    1366: (ErrorCategory.DATA_ERROR, "Incorrect value for a column type."),
    1406: (ErrorCategory.DATA_ERROR, "Value too long for the column."),
    1264: (ErrorCategory.DATA_ERROR, "Numeric value out of range for the column."),
    1265: (ErrorCategory.DATA_ERROR, "Value truncated for the column."),
    1292: (ErrorCategory.DATA_ERROR, "Incorrect date/time or numeric value."),
    1136: (ErrorCategory.DATA_ERROR, "Column count does not match value count."),
    3819: (ErrorCategory.DATA_ERROR, "A CHECK constraint was violated."),
    4025: (ErrorCategory.DATA_ERROR, "A CHECK constraint was violated."),
    # Time limits / locking
    3024: (ErrorCategory.TIMEOUT, "The query exceeded the maximum execution time."),
    1969: (ErrorCategory.TIMEOUT, "The query exceeded the maximum execution time."),
    1205: (ErrorCategory.TIMEOUT, "Lock wait timeout exceeded; the transaction was rolled back."),
    1213: (ErrorCategory.TRANSACTION_FAILED, "Deadlock detected; the transaction was rolled back."),
}

_NEAR_RE = re.compile(r"near '(.{0,120})", re.DOTALL)


def translate_mysql_error(exc: mysql_errors.Error) -> ToolExecutionError:
    """Convert a mysql-connector exception into a safe :class:`ToolExecutionError`."""
    errno = getattr(exc, "errno", None)
    if errno in _ERRNO_MAP:
        category, message = _ERRNO_MAP[errno]
        details: dict[str, Any] = {}
        if category is ErrorCategory.SQL_SYNTAX:
            match = _NEAR_RE.search(str(getattr(exc, "msg", "")))
            if match:
                details["near"] = match.group(1).rstrip("'")
        return ToolExecutionError(category, message, details=details, errno=errno)

    if isinstance(exc, mysql_errors.PoolError):
        return ToolExecutionError(
            ErrorCategory.CONNECTION, "No database connection is available (pool exhausted)."
        )
    if isinstance(exc, (mysql_errors.InterfaceError, mysql_errors.OperationalError)):
        return ToolExecutionError(
            ErrorCategory.CONNECTION, "A database connection error occurred.", errno=errno
        )
    if isinstance(exc, mysql_errors.ProgrammingError):
        return ToolExecutionError(
            ErrorCategory.SQL_SYNTAX, "The SQL statement could not be executed.", errno=errno
        )
    if isinstance(exc, mysql_errors.IntegrityError):
        return ToolExecutionError(
            ErrorCategory.DATA_ERROR, "An integrity constraint was violated.", errno=errno
        )
    if isinstance(exc, mysql_errors.DataError):
        return ToolExecutionError(ErrorCategory.DATA_ERROR, "Invalid data value.", errno=errno)
    return ToolExecutionError(
        ErrorCategory.UNEXPECTED, "The database reported an unexpected error.", errno=errno
    )


def to_tool_error(exc: BaseException) -> ToolExecutionError:
    """Normalize any exception into a :class:`ToolExecutionError`."""
    if isinstance(exc, ToolExecutionError):
        return exc
    if isinstance(exc, mysql.connector.Error):
        return translate_mysql_error(exc)
    if isinstance(exc, TimeoutError):
        return ToolExecutionError(ErrorCategory.TIMEOUT, "The operation timed out.")
    return ToolExecutionError(ErrorCategory.UNEXPECTED, "An unexpected internal error occurred.")
