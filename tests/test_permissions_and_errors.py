"""Permission policy, configuration and error translation."""

from __future__ import annotations

import pytest
from mysql.connector import errors as mysql_errors

from mysql_mcp.errors import ErrorCategory, ToolExecutionError, to_tool_error, translate_mysql_error
from mysql_mcp.permissions import TOOL_GROUPS, PermissionManager

from .conftest import make_settings


def pm(**overrides) -> PermissionManager:
    return PermissionManager.from_settings(make_settings(**overrides))


def test_default_policy_is_read_only() -> None:
    policy = pm(mcp_enabled_tools=["read"])
    enabled = policy.enabled_tools
    assert {t for t, g in TOOL_GROUPS.items() if g == "read"} == enabled
    for tool in ("insert_data", "drop_table", "create_database", "alter_table", "truncate_table"):
        with pytest.raises(ToolExecutionError) as exc:
            policy.check_tool(tool)
        assert exc.value.category is ErrorCategory.PERMISSION_DENIED


def test_groups_individual_tools_and_disable() -> None:
    policy = pm(mcp_enabled_tools=["read", "write", "drop_table"], mcp_disabled_tools=["delete_data"])
    assert policy.is_enabled("insert_data")
    assert policy.is_enabled("drop_table")
    assert not policy.is_enabled("delete_data")
    assert not policy.is_enabled("truncate_table")
    assert pm(mcp_enabled_tools=["all"]).enabled_tools == frozenset(TOOL_GROUPS)


def test_unknown_permission_token_rejected() -> None:
    with pytest.raises(ValueError):
        pm(mcp_enabled_tools=["read", "superuser"])


def test_csv_env_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_ENABLED_TOOLS", "read, write ,drop_table")
    monkeypatch.setenv("MCP_ALLOWED_DATABASES", "appdb,reporting")
    from mysql_mcp.config import Settings

    settings = Settings(_env_file=None, db_host="h", db_user="u", db_name="appdb")  # type: ignore[call-arg]
    assert settings.mcp_enabled_tools == ["read", "write", "drop_table"]
    assert settings.allowed_databases == ["appdb", "reporting"]


def test_password_is_secret() -> None:
    settings = make_settings(db_password="hunter2")
    assert "hunter2" not in repr(settings)
    assert "hunter2" not in str(settings.model_dump())


def test_database_allow_list() -> None:
    policy = pm()  # empty list -> DB_NAME only
    assert policy.check_database("appdb") == "appdb"
    for db in ("otherdb", "mysql", "information_schema", "performance_schema", "sys"):
        with pytest.raises(ToolExecutionError) as exc:
            policy.check_database(db)
        assert exc.value.category is ErrorCategory.PERMISSION_DENIED
    with pytest.raises(ToolExecutionError):
        policy.check_database("bad;db")
    wildcard = pm(mcp_allowed_databases=["*"])
    assert wildcard.check_database("otherdb") == "otherdb"
    with pytest.raises(ToolExecutionError):
        wildcard.check_database("mysql")  # system schemas always protected


def test_raw_write_flag() -> None:
    with pytest.raises(ToolExecutionError):
        pm().check_raw_write()
    pm(mcp_allow_raw_write_sql=True).check_raw_write()


@pytest.mark.parametrize(
    ("errno", "category"),
    [
        (1062, ErrorCategory.DUPLICATE_RECORD),
        (1451, ErrorCategory.FOREIGN_KEY_VIOLATION),
        (1452, ErrorCategory.FOREIGN_KEY_VIOLATION),
        (1142, ErrorCategory.DB_PERMISSION_DENIED),
        (1044, ErrorCategory.DB_PERMISSION_DENIED),
        (1045, ErrorCategory.CONNECTION),
        (2003, ErrorCategory.CONNECTION),
        (1049, ErrorCategory.INVALID_DATABASE),
        (1146, ErrorCategory.INVALID_TABLE),
        (1054, ErrorCategory.INVALID_COLUMN),
        (1064, ErrorCategory.SQL_SYNTAX),
        (3024, ErrorCategory.TIMEOUT),
        (1969, ErrorCategory.TIMEOUT),
        (1213, ErrorCategory.TRANSACTION_FAILED),
        (1406, ErrorCategory.DATA_ERROR),
    ],
)
def test_errno_mapping(errno: int, category: ErrorCategory) -> None:
    err = translate_mysql_error(mysql_errors.DatabaseError(msg="x", errno=errno))
    assert err.category is category
    assert err.errno == errno


def test_error_messages_do_not_leak_details() -> None:
    raw = "Duplicate entry 'secret@example.com' for key 'users.email'"
    err = translate_mysql_error(mysql_errors.IntegrityError(msg=raw, errno=1062))
    assert "secret@example.com" not in str(err.to_dict())
    raw = "Access denied for user 'admin'@'10.0.0.5' (using password: YES)"
    err = translate_mysql_error(mysql_errors.ProgrammingError(msg=raw, errno=1045))
    assert "admin" not in str(err.to_dict()) and "10.0.0.5" not in str(err.to_dict())


def test_syntax_error_keeps_only_near_fragment() -> None:
    msg = "You have an error in your SQL syntax; check the manual ... near 'FORM users' at line 1"
    err = translate_mysql_error(mysql_errors.ProgrammingError(msg=msg, errno=1064))
    assert err.details["near"].startswith("FORM users")


def test_unexpected_exceptions_are_generic() -> None:
    err = to_tool_error(RuntimeError("C:\\secret\\path password=abc"))
    assert err.category is ErrorCategory.UNEXPECTED
    assert "secret" not in err.message and "abc" not in err.message
    assert to_tool_error(mysql_errors.PoolError(msg="exhausted")).category is ErrorCategory.CONNECTION
