"""Input validation and SQL injection prevention."""

from __future__ import annotations

import pytest

from mysql_mcp.errors import ErrorCategory, ToolExecutionError
from mysql_mcp.validators import (
    AlterOperation,
    ColumnDefinition,
    Condition,
    ForeignKeyDefinition,
    analyze_sql,
    build_where,
    count_placeholders,
    qualified_table,
    referenced_qualifiers,
    render_default,
    require_confirmation,
    validate_column_type,
    validate_identifier,
)

INJECTION_IDENTIFIERS = [
    "users; DROP TABLE users",
    "users`; DROP TABLE x; --",
    "users--",
    "users/*x*/",
    "a b",
    "users'",
    'users"',
    "db.users",
    "1users",
    "",
    "x" * 65,
    "users\x00",
    "ușers‮",
]


@pytest.mark.parametrize("name", ["users", "job_postings", "T1", "_tmp", "a$b", "x" * 64])
def test_valid_identifiers(name: str) -> None:
    assert validate_identifier(name, "table") == name


@pytest.mark.parametrize("name", INJECTION_IDENTIFIERS)
def test_rejects_malicious_identifiers(name: str) -> None:
    with pytest.raises(ToolExecutionError) as exc:
        validate_identifier(name, "table")
    assert exc.value.category in (ErrorCategory.INVALID_TABLE, ErrorCategory.MISSING_PARAMETER)


def test_identifier_categories() -> None:
    with pytest.raises(ToolExecutionError) as exc:
        validate_identifier("bad name", "column")
    assert exc.value.category is ErrorCategory.INVALID_COLUMN
    with pytest.raises(ToolExecutionError) as exc:
        validate_identifier("bad;db", "database")
    assert exc.value.category is ErrorCategory.INVALID_DATABASE
    with pytest.raises(ToolExecutionError) as exc:
        validate_identifier(None, "table")
    assert exc.value.category is ErrorCategory.MISSING_PARAMETER


def test_qualified_table_quotes() -> None:
    assert qualified_table("appdb", "users") == "`appdb`.`users`"


@pytest.mark.parametrize(
    "type_",
    ["INT", "int unsigned", "BIGINT(20) UNSIGNED", "VARCHAR(255)", "DECIMAL(10,2)", "DATETIME(3)",
     "TEXT", "JSON", "ENUM('a','b','it''s')", "BOOLEAN", "TIMESTAMP", "CHAR(36)", "DOUBLE"],
)
def test_valid_column_types(type_: str) -> None:
    validate_column_type(type_)


@pytest.mark.parametrize(
    "type_",
    ["INT; DROP TABLE x", "VARCHAR", "VARCHAR(255) DEFAULT 'x'", "TEXT) ; --", "ENUM('a')); DROP",
     "INT COMMENT 'x'", "BLOB/*", "GARBAGE"],
)
def test_invalid_column_types(type_: str) -> None:
    with pytest.raises(ToolExecutionError):
        validate_column_type(type_)


def test_render_default() -> None:
    assert render_default(None) == "NULL"
    assert render_default(True) == "1"
    assert render_default(5) == "5"
    assert render_default("current_timestamp") == "CURRENT_TIMESTAMP"
    assert render_default("active") == "'active'"
    for bad in ["x'); DROP TABLE t; --", "a\\b", "a'b", {"x": 1}]:
        with pytest.raises(ToolExecutionError):
            render_default(bad)


def test_column_definition_render() -> None:
    col = ColumnDefinition(name="id", type="int unsigned", nullable=False, auto_increment=True, primary_key=True)
    assert col.render() == "`id` INT UNSIGNED NOT NULL AUTO_INCREMENT"
    col = ColumnDefinition(name="status", type="VARCHAR(20)", default="new", comment="state")
    assert col.render() == "`status` VARCHAR(20) NULL DEFAULT 'new' COMMENT 'state'"


def test_column_definition_rejects_bad_name() -> None:
    with pytest.raises(ValueError):
        ColumnDefinition(name="id; DROP", type="INT")


def test_foreign_key_validation() -> None:
    fk = ForeignKeyDefinition(columns=["user_id"], ref_table="users", ref_columns=["id"], on_delete="cascade")
    assert fk.render("appdb") == (
        "FOREIGN KEY (`user_id`) REFERENCES `appdb`.`users` (`id`) ON DELETE CASCADE ON UPDATE RESTRICT"
    )
    with pytest.raises(ValueError):
        ForeignKeyDefinition(columns=["a"], ref_table="t", ref_columns=["id"], on_delete="DROP TABLE")
    with pytest.raises(ValueError):
        ForeignKeyDefinition(columns=["a", "b"], ref_table="t", ref_columns=["id"])


def test_alter_operation_requires_fields() -> None:
    with pytest.raises(ValueError):
        AlterOperation(action="add_column")
    op = AlterOperation(action="rename_column", name="old", new_name="new")
    assert op.render("appdb") == "RENAME COLUMN `old` TO `new`"


def test_build_where_parameterizes_values() -> None:
    conds = [
        Condition(column="name", op="=", value="x' OR '1'='1"),
        Condition(column="age", op="BETWEEN", value=[1, 9]),
        Condition(column="id", op="IN", value=[1, 2, 3]),
        Condition(column="email", op="IS NULL"),
    ]
    sql, params = build_where(conds)
    assert sql == " WHERE (`name` = %s) AND (`age` BETWEEN %s AND %s) AND (`id` IN (%s, %s, %s)) AND (`email` IS NULL)"
    assert params == ["x' OR '1'='1", 1, 9, 1, 2, 3]
    assert "OR '1'='1" not in sql


def test_condition_validation() -> None:
    with pytest.raises(ValueError):
        Condition(column="id", op="IN", value=[])
    with pytest.raises(ValueError):
        Condition(column="id", op="BETWEEN", value=[1])
    with pytest.raises(ValueError):
        Condition(column="id", op="DROP", value=1)  # type: ignore[arg-type]


def test_require_confirmation() -> None:
    require_confirmation("users", "users", "Drop")
    for bad in (None, "", "yes", "true", "USERS"):
        with pytest.raises(ToolExecutionError) as exc:
            require_confirmation(bad, "users", "Drop")
        assert exc.value.category is ErrorCategory.CONFIRMATION_REQUIRED


# --------------------------------------------------------------- raw SQL analysis
@pytest.mark.parametrize(
    ("sql", "kind"),
    [
        ("SELECT * FROM users", "read"),
        ("  select 1;", "read"),
        ("(SELECT 1) UNION (SELECT 2)", "read"),
        ("SHOW TABLES", "read"),
        ("EXPLAIN SELECT 1", "read"),
        ("WITH c AS (SELECT 1) SELECT * FROM c", "read"),
        ("INSERT INTO t (a) VALUES (%s)", "dml"),
        ("UPDATE t SET a = 1 WHERE id = 2", "dml"),
        ("DELETE FROM t WHERE id = 1", "dml"),
        ("DROP TABLE t", "other"),
        ("GRANT ALL ON *.* TO x", "other"),
        ("CALL proc()", "other"),
        ("SET GLOBAL max_connections = 1", "other"),
    ],
)
def test_analyze_sql_classification(sql: str, kind: str) -> None:
    assert analyze_sql(sql, 10_000)[0] == kind


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1; DROP TABLE users",
        "SELECT 1;DELETE FROM t",
        "SELECT * FROM t WHERE a = 'x'; DROP TABLE t; -- '",
        "SELECT /*! 1; DROP TABLE t */",
        "SELECT * INTO OUTFILE '/tmp/x' FROM t",
        "SELECT LOAD_FILE('/etc/passwd')",
        "SELECT SLEEP(100)",
        "SELECT * FROM t FOR UPDATE",
        "SELECT 'unterminated",
    ],
)
def test_analyze_sql_rejects_dangerous(sql: str) -> None:
    with pytest.raises(ToolExecutionError):
        analyze_sql(sql, 10_000)


def test_semicolons_inside_literals_are_allowed() -> None:
    assert analyze_sql("SELECT * FROM t WHERE a = 'x;y' -- trailing; comment", 10_000)[0] == "read"
    assert analyze_sql("SELECT `we;ird` FROM t", 10_000)[0] == "read"


def test_sql_length_limit() -> None:
    with pytest.raises(ToolExecutionError):
        analyze_sql("SELECT " + "1," * 100 + "1", 50)


def test_count_placeholders_ignores_literals() -> None:
    assert count_placeholders("SELECT * FROM t WHERE a = %s AND b = '%s' AND c = %s") == 2


def test_referenced_qualifiers() -> None:
    assert referenced_qualifiers("SELECT u.id FROM `mysql`.`user` u") == {"u", "mysql"}
    assert referenced_qualifiers("SELECT 'a.b' FROM t") == set()
    assert "otherdb" in referenced_qualifiers("SHOW TABLES FROM otherdb")
