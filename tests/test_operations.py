"""Operation-level unit tests against the fake connection manager."""

from __future__ import annotations

import pytest
from mysql.connector import errors as mysql_errors

from mysql_mcp.errors import ErrorCategory, ToolExecutionError
from mysql_mcp.operations import data, database, info, query, tables
from mysql_mcp.validators import AlterOperation, ColumnDefinition, Condition, IndexDefinition, OrderBy, SqlStatement


def last_sql(fake_db, pattern: str) -> tuple[str, tuple]:
    import re

    for sql, params in reversed(fake_db.executed):
        if re.search(pattern, sql, re.I):
            return sql, params
    raise AssertionError(f"no SQL matching {pattern}: {fake_db.sql()}")


# ------------------------------------------------------------------- CRUD
def test_select_is_parameterized_and_read_only(svc, fake_db) -> None:
    fake_db.on(r"^SELECT .* FROM `appdb`\.`users`", lambda s, p: [{"id": 1, "name": "a"}])
    result = data.select_data(
        svc, "users", columns=["id", "name"],
        where=[Condition(column="name", op="=", value="x' OR 1=1 --")],
        order_by=[OrderBy(column="id", direction="DESC")], limit=10,
    )
    sql, params = last_sql(fake_db, r"FROM `appdb`\.`users`")
    assert sql == "SELECT `id`, `name` FROM `appdb`.`users` WHERE (`name` = %s) ORDER BY `id` DESC LIMIT %s OFFSET %s"
    assert params == ("x' OR 1=1 --", 11, 0)
    assert result["rows"] == [{"id": 1, "name": "a"}]
    assert fake_db.modes == ["read_only"]


def test_select_limit_capped_and_has_more(make_services, fake_db) -> None:
    svc = make_services(mcp_max_rows=2)
    fake_db.on(r"FROM `appdb`\.`users`", lambda s, p: [{"id": i} for i in range(3)])
    result = data.select_data(svc, "users", limit=500)
    assert result["limit"] == 2 and result["row_count"] == 2 and result["has_more"] is True


def test_unknown_column_rejected(svc) -> None:
    with pytest.raises(ToolExecutionError) as exc:
        data.select_data(svc, "users", columns=["password_hash"])
    assert exc.value.category is ErrorCategory.INVALID_COLUMN
    assert exc.value.details["unknown_columns"] == ["password_hash"]


def test_missing_table_rejected(svc, fake_db) -> None:
    fake_db.columns = []
    with pytest.raises(ToolExecutionError) as exc:
        data.select_data(svc, "nope")
    assert exc.value.category is ErrorCategory.INVALID_TABLE


def test_insert(svc, fake_db) -> None:
    result = data.insert_data(svc, "users", {"name": "Robert'); DROP TABLE users;--", "age": 3})
    sql, params = last_sql(fake_db, r"^INSERT")
    assert sql == "INSERT INTO `appdb`.`users` (`name`, `age`) VALUES (%s, %s)"
    assert params == ("Robert'); DROP TABLE users;--", 3)
    assert result == {"database": "appdb", "table": "users", "inserted": 1, "last_insert_id": 7}
    assert fake_db.commits == 1


def test_insert_rejects_nested_values_and_bad_columns(svc) -> None:
    with pytest.raises(ToolExecutionError):
        data.insert_data(svc, "users", {"name": {"a": 1}})
    with pytest.raises(ToolExecutionError):
        data.insert_data(svc, "users", {"name`) VALUES (1); --": 1})
    with pytest.raises(ToolExecutionError) as exc:
        data.insert_data(svc, "users", {})
    assert exc.value.category is ErrorCategory.MISSING_PARAMETER


def test_bulk_insert(svc, fake_db) -> None:
    rows = [{"name": "a", "age": 1}, {"name": "b", "age": 2}]
    result = data.bulk_insert_data(svc, "users", rows)
    assert result["inserted"] == 2
    with pytest.raises(ToolExecutionError):
        data.bulk_insert_data(svc, "users", [{"name": "a"}, {"age": 1}])


def test_bulk_insert_limit(make_services) -> None:
    svc = make_services(mcp_max_bulk_rows=1)
    with pytest.raises(ToolExecutionError):
        data.bulk_insert_data(svc, "users", [{"name": "a"}, {"name": "b"}])


def test_bulk_insert_rolls_back_on_duplicate(svc, fake_db) -> None:
    fake_db.fail_on = r"^INSERT"
    with pytest.raises(ToolExecutionError) as exc:
        data.bulk_insert_data(svc, "users", [{"name": "a"}])
    assert exc.value.category is ErrorCategory.DUPLICATE_RECORD
    assert fake_db.rollbacks == 1 and fake_db.commits == 0


def test_update_requires_where(svc, fake_db) -> None:
    with pytest.raises(ToolExecutionError) as exc:
        data.update_data(svc, "users", {"age": 1})
    assert exc.value.category is ErrorCategory.MISSING_PARAMETER
    with pytest.raises(ToolExecutionError) as exc:
        data.update_data(svc, "users", {"age": 1}, allow_all_rows=True)
    assert exc.value.category is ErrorCategory.CONFIRMATION_REQUIRED
    data.update_data(svc, "users", {"age": 1}, allow_all_rows=True, confirm="users")
    assert last_sql(fake_db, r"^UPDATE")[0] == "UPDATE `appdb`.`users` SET `age` = %s"


def test_update_with_where(svc, fake_db) -> None:
    data.update_data(svc, "users", {"name": "z"}, where=[Condition(column="id", value=5)])
    sql, params = last_sql(fake_db, r"^UPDATE")
    assert sql == "UPDATE `appdb`.`users` SET `name` = %s WHERE (`id` = %s)"
    assert params == ("z", 5)


def test_delete(svc, fake_db) -> None:
    with pytest.raises(ToolExecutionError):
        data.delete_data(svc, "users")
    data.delete_data(svc, "users", where=[Condition(column="id", op="IN", value=[1, 2])])
    assert last_sql(fake_db, r"^DELETE")[0] == "DELETE FROM `appdb`.`users` WHERE (`id` IN (%s, %s))"


def test_foreign_key_violation_on_delete(svc, fake_db) -> None:
    fake_db.fail_on = r"^DELETE"
    fake_db.fail_error = mysql_errors.IntegrityError(msg="Cannot delete parent row", errno=1451)
    with pytest.raises(ToolExecutionError) as exc:
        data.delete_data(svc, "users", where=[Condition(column="id", value=1)])
    assert exc.value.category is ErrorCategory.FOREIGN_KEY_VIOLATION
    assert fake_db.rollbacks == 1


# ------------------------------------------------------- database management
def test_list_databases_filters_by_policy(svc) -> None:
    assert database.list_databases(svc)["databases"] == ["appdb"]


def test_create_database_requires_confirmation(svc, fake_db) -> None:
    with pytest.raises(ToolExecutionError) as exc:
        database.create_database(svc, "newdb", confirm=None)
    assert exc.value.category is ErrorCategory.CONFIRMATION_REQUIRED
    result = database.create_database(svc, "newdb", confirm="newdb")
    assert "CREATE DATABASE `newdb` CHARACTER SET utf8mb4" in fake_db.sql()
    assert result["note"]  # not in allow-list yet


def test_drop_database_protections(make_services, fake_db) -> None:
    svc = make_services(mcp_allowed_databases=["appdb", "scratch"])
    with pytest.raises(ToolExecutionError):
        database.drop_database(svc, "appdb", confirm="appdb")  # default DB protected
    with pytest.raises(ToolExecutionError):
        database.drop_database(svc, "otherdb", confirm="otherdb")  # not allowed
    with pytest.raises(ToolExecutionError) as exc:
        database.drop_database(svc, "scratch", confirm="wrong")
    assert exc.value.category is ErrorCategory.CONFIRMATION_REQUIRED
    fake_db.on(r"information_schema\.SCHEMATA", lambda s, p: [{"present": 1}])
    fake_db.on(r"COUNT\(\*\) AS n", lambda s, p: [{"n": 3}])
    assert database.drop_database(svc, "scratch", confirm="scratch")["tables_removed"] == 3
    assert "DROP DATABASE `scratch`" in fake_db.sql()


# ---------------------------------------------------------- table management
def test_create_table_sql(svc, fake_db) -> None:
    fake_db.on(r"information_schema\.TABLES", lambda s, p: [])
    result = tables.create_table(
        svc, "jobs",
        columns=[
            ColumnDefinition(name="id", type="BIGINT UNSIGNED", nullable=False, auto_increment=True),
            ColumnDefinition(name="title", type="VARCHAR(200)", nullable=False),
            ColumnDefinition(name="user_id", type="INT"),
        ],
        primary_key=["id"],
        indexes=[IndexDefinition(name="idx_title", columns=["title"])],
    )
    assert result["created"] is True
    sql = last_sql(fake_db, r"^CREATE TABLE")[0]
    assert "CREATE TABLE `appdb`.`jobs`" in sql
    assert "PRIMARY KEY (`id`)" in sql and "INDEX `idx_title` (`title`)" in sql
    assert fake_db.modes[-1] == "autocommit"


def test_create_table_validation(svc, fake_db) -> None:
    with pytest.raises(ToolExecutionError):
        tables.create_table(svc, "t", columns=[ColumnDefinition(name="a", type="INT")], primary_key=["missing"])
    with pytest.raises(ToolExecutionError):
        tables.create_table(svc, "t", columns=[ColumnDefinition(name="a", type="INT")], engine="Evil; DROP")
    fake_db.on(r"information_schema\.TABLES", lambda s, p: [{"present": 1}])
    with pytest.raises(ToolExecutionError) as exc:
        tables.create_table(svc, "users", columns=[ColumnDefinition(name="a", type="INT")])
    assert exc.value.category is ErrorCategory.ALREADY_EXISTS


def test_alter_table_destructive_needs_confirm(svc, fake_db) -> None:
    ops = [AlterOperation(action="drop_column", name="age")]
    with pytest.raises(ToolExecutionError) as exc:
        tables.alter_table(svc, "users", ops)
    assert exc.value.category is ErrorCategory.CONFIRMATION_REQUIRED
    tables.alter_table(svc, "users", ops, confirm="users")
    assert "ALTER TABLE `appdb`.`users`\n  DROP COLUMN `age`" in fake_db.sql()
    # Additive changes need no confirmation.
    tables.alter_table(svc, "users", [AlterOperation(action="add_column", column=ColumnDefinition(name="city", type="VARCHAR(80)"))])


def test_rename_and_drop_table(svc, fake_db) -> None:
    fake_db.on(r"information_schema\.TABLES", lambda s, p: [{"present": 1}] if p[1] == "users" else [])
    tables.rename_table(svc, "users", "members")
    assert "RENAME TABLE `appdb`.`users` TO `appdb`.`members`" in fake_db.sql()
    with pytest.raises(ToolExecutionError):
        tables.drop_table(svc, "users", confirm=None)
    tables.drop_table(svc, "users", confirm="users")
    assert "DROP TABLE `appdb`.`users`" in fake_db.sql()


def test_truncate_requires_confirmation(svc, fake_db) -> None:
    with pytest.raises(ToolExecutionError):
        tables.truncate_table(svc, "users", confirm="yes")
    tables.truncate_table(svc, "users", confirm="users")
    assert "TRUNCATE TABLE `appdb`.`users`" in fake_db.sql()


def test_confirmation_can_be_disabled_by_admin(make_services, fake_db) -> None:
    svc = make_services(mcp_require_confirmation=False)
    tables.truncate_table(svc, "users", confirm=None)


# ------------------------------------------------------------ raw SQL tools
def test_execute_query_read(svc, fake_db) -> None:
    fake_db.on(r"^SELECT u\.name", lambda s, p: [{"name": "a", "n": 2}])
    result = query.execute_query(
        svc, "SELECT u.name, COUNT(*) n FROM users u WHERE u.age > %s GROUP BY u.name", [18]
    )
    assert result["rows"] == [{"name": "a", "n": 2}]
    assert fake_db.modes == ["read_only"]
    assert "USE `appdb`" in fake_db.sql()


def test_execute_query_blocks_other_databases(svc) -> None:
    for sql in ("SELECT * FROM mysql.user", "SELECT * FROM `otherdb`.`t`", "SELECT * FROM information_schema.TABLES",
                "SHOW TABLES FROM otherdb"):
        with pytest.raises(ToolExecutionError) as exc:
            query.execute_query(svc, sql)
        assert exc.value.category is ErrorCategory.PERMISSION_DENIED, sql


def test_execute_query_rejects_ddl_and_multi(svc) -> None:
    for sql in ("DROP TABLE users", "SELECT 1; DROP TABLE users", "GRANT ALL ON *.* TO x", "SHOW DATABASES"):
        with pytest.raises(ToolExecutionError):
            query.execute_query(svc, sql)


def test_execute_query_param_count(svc) -> None:
    with pytest.raises(ToolExecutionError):
        query.execute_query(svc, "SELECT * FROM users WHERE id = %s", [])


def test_execute_query_write_needs_flag(make_services, fake_db) -> None:
    svc = make_services()
    with pytest.raises(ToolExecutionError) as exc:
        query.execute_query(svc, "UPDATE users SET age = %s WHERE id = %s", [1, 2])
    assert exc.value.category is ErrorCategory.PERMISSION_DENIED
    svc = make_services(mcp_allow_raw_write_sql=True)
    assert query.execute_query(svc, "UPDATE users SET age = %s WHERE id = %s", [1, 2])["affected_rows"] == 1
    with pytest.raises(ToolExecutionError):
        query.execute_query(svc, "DELETE FROM users")  # no WHERE
    svc = make_services(mcp_allow_raw_write_sql=True, mcp_disabled_tools=["update_data"])
    with pytest.raises(ToolExecutionError):
        query.execute_query(svc, "UPDATE users SET age = 1 WHERE id = 2")


def test_transaction_commits(svc, fake_db) -> None:
    result = query.execute_transaction(svc, [
        SqlStatement(sql="INSERT INTO users (name) VALUES (%s)", params=["a"]),
        SqlStatement(sql="UPDATE users SET age = %s WHERE name = %s", params=[3, "a"]),
    ])
    assert result["committed"] and result["statement_count"] == 2
    assert fake_db.commits == 1 and fake_db.rollbacks == 0


def test_transaction_rolls_back_on_failure(svc, fake_db) -> None:
    fake_db.fail_on = r"^UPDATE"
    fake_db.fail_error = mysql_errors.IntegrityError(msg="fk", errno=1452)
    with pytest.raises(ToolExecutionError) as exc:
        query.execute_transaction(svc, [
            SqlStatement(sql="INSERT INTO users (name) VALUES (%s)", params=["a"]),
            SqlStatement(sql="UPDATE users SET age = 1 WHERE id = 9"),
        ])
    assert exc.value.details["rolled_back"] is True
    assert exc.value.details["failed_statement_index"] == 1
    assert exc.value.category is ErrorCategory.FOREIGN_KEY_VIOLATION
    assert fake_db.rollbacks == 1 and fake_db.commits == 0


def test_transaction_rejects_ddl_before_executing(svc, fake_db) -> None:
    with pytest.raises(ToolExecutionError) as exc:
        query.execute_transaction(svc, [
            SqlStatement(sql="INSERT INTO users (name) VALUES ('a')"),
            SqlStatement(sql="DROP TABLE users"),
        ])
    assert exc.value.details["statement_index"] == 1
    assert fake_db.executed == []


# ------------------------------------------------------------------ info
def test_get_table_indexes_groups_columns(svc, fake_db) -> None:
    fake_db.on(r"information_schema\.STATISTICS", lambda s, p: [
        {"name": "PRIMARY", "non_unique": 0, "seq": 1, "column_name": "id", "sub_part": None,
         "index_type": "BTREE", "cardinality": 10, "nullable": ""},
        {"name": "idx_ne", "non_unique": 1, "seq": 1, "column_name": "name", "sub_part": None,
         "index_type": "BTREE", "cardinality": 5, "nullable": "YES"},
        {"name": "idx_ne", "non_unique": 1, "seq": 2, "column_name": "email", "sub_part": None,
         "index_type": "BTREE", "cardinality": 5, "nullable": "YES"},
    ])
    result = info.get_table_indexes(svc, "users")
    assert result["count"] == 2
    assert [c["column"] for c in result["indexes"][1]["columns"]] == ["name", "email"]
    assert result["indexes"][0]["primary"] is True


def test_get_table_constraints_relationships(svc, fake_db) -> None:
    fake_db.on(r"FROM information_schema\.TABLE_CONSTRAINTS tc", lambda s, p: [
        {"name": "PRIMARY", "type": "PRIMARY KEY", "column_name": "id", "pos": 1, "ref_database": None,
         "ref_table": None, "ref_column": None, "on_update": None, "on_delete": None},
        {"name": "fk_user", "type": "FOREIGN KEY", "column_name": "user_id", "pos": 1, "ref_database": "appdb",
         "ref_table": "accounts", "ref_column": "id", "on_update": "CASCADE", "on_delete": "RESTRICT"},
    ])
    fake_db.on(r"WHERE kcu\.REFERENCED_TABLE_SCHEMA", lambda s, p: [
        {"name": "fk_x", "from_database": "appdb", "from_table": "applications", "from_column": "user_id", "to_column": "id"},
        {"name": "fk_y", "from_database": "otherdb", "from_table": "hidden", "from_column": "u", "to_column": "id"},
    ])
    result = info.get_table_constraints(svc, "users")
    fk = [c for c in result["constraints"] if c["type"] == "FOREIGN KEY"][0]
    assert fk["references"] == {"database": "appdb", "table": "accounts", "columns": ["id"]}
    assert [r["from_table"] for r in result["referenced_by"]] == ["applications"]
