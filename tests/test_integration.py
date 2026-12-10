"""Integration tests against a live MySQL server.

Three tiers, each opt-in, so the suite never writes to the production database:

1. Connectivity + read-only tools against DB_NAME
   - run when DB_HOST/DB_USER/DB_NAME/DB_PASSWORD are configured (.env or env vars)
   - only SELECT / SHOW / information_schema queries
2. CRUD, DDL, constraints and rollback
   - run only when TEST_DB_NAME is set to an EXISTING, disposable database
   - refuses to run if TEST_DB_NAME equals DB_NAME
   - every table it creates is prefixed ``mcp_it_`` and dropped afterwards
3. create_database / drop_database
   - additionally require TEST_ALLOW_CREATE_DATABASE=1

Run: ``pytest -m integration -v``
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator

import pytest

from mysql_mcp.config import Settings
from mysql_mcp.connection import ConnectionManager
from mysql_mcp.errors import ErrorCategory, ToolExecutionError
from mysql_mcp.operations import data, database, info, query, tables
from mysql_mcp.operations.common import Services
from mysql_mcp.permissions import PermissionManager
from mysql_mcp.validators import (
    AlterOperation,
    ColumnDefinition,
    Condition,
    ForeignKeyDefinition,
    IndexDefinition,
    SqlStatement,
)

pytestmark = pytest.mark.integration


def _base_settings(**overrides) -> Settings | None:
    try:
        settings = Settings(mcp_log_file="", **overrides)  # type: ignore[call-arg]
    except Exception:
        return None
    if not settings.db_password.get_secret_value():
        return None
    return settings


@pytest.fixture(scope="module")
def readonly_svc() -> Iterator[Services]:
    settings = _base_settings(mcp_enabled_tools=["read"])
    if settings is None:
        pytest.skip("Live DB not configured (DB_* and DB_PASSWORD required).")
    manager = ConnectionManager(settings)
    yield Services(settings, PermissionManager.from_settings(settings), manager)
    manager.close()


@pytest.fixture(scope="module")
def write_svc() -> Iterator[Services]:
    test_db = os.environ.get("TEST_DB_NAME", "").strip()
    if not test_db:
        pytest.skip("TEST_DB_NAME not set; write integration tests skipped.")
    settings = _base_settings(
        db_name=test_db,
        mcp_enabled_tools=["all"],
        mcp_allowed_databases=[test_db],
        mcp_allow_raw_write_sql=True,
    )
    if settings is None:
        pytest.skip("Live DB not configured.")
    prod = Settings(mcp_log_file="").db_name  # type: ignore[call-arg]
    if test_db.lower() == prod.lower():
        pytest.fail("TEST_DB_NAME must not be the production DB_NAME.")
    manager = ConnectionManager(settings)
    yield Services(settings, PermissionManager.from_settings(settings), manager)
    manager.close()


# ---------------------------------------------------------------- tier 1
def test_connectivity(readonly_svc: Services) -> None:
    status = readonly_svc.db.ping()
    assert status["connected"] is True
    assert status["default_database"] == readonly_svc.settings.db_name


def test_read_only_tools(readonly_svc: Services) -> None:
    assert readonly_svc.settings.db_name in database.list_databases(readonly_svc)["databases"]
    listing = tables.list_tables(readonly_svc)
    assert listing["database"] == readonly_svc.settings.db_name
    status = info.get_database_status(readonly_svc)
    assert status["connected"] and status["database_exists"]
    base_tables = [t["name"] for t in listing["tables"] if t["type"] == "BASE TABLE"]
    if not base_tables:
        pytest.skip("Database has no tables to inspect.")
    name = base_tables[0]
    assert tables.describe_table(readonly_svc, name)["column_count"] > 0
    assert info.get_table_schema(readonly_svc, name)["create_statement"]
    info.get_table_indexes(readonly_svc, name)
    info.get_table_constraints(readonly_svc, name)
    rows = data.select_data(readonly_svc, name, limit=1)
    assert rows["row_count"] <= 1


def test_raw_write_blocked_by_default_policy(readonly_svc: Services) -> None:
    with pytest.raises(ToolExecutionError):
        query.execute_query(readonly_svc, "UPDATE nonexistent_table SET a = 1 WHERE 1 = 0")


def test_query_timeout_is_applied(readonly_svc: Services) -> None:
    with readonly_svc.db.read_only() as cur:
        if readonly_svc.db.is_mariadb:
            cur.execute("SELECT @@SESSION.max_statement_time AS t")
            assert float(cur.fetchone()["t"]) == float(readonly_svc.settings.db_query_timeout)
        else:
            cur.execute("SELECT @@SESSION.max_execution_time AS t")
            assert int(cur.fetchone()["t"]) == readonly_svc.settings.db_query_timeout * 1000


# ---------------------------------------------------------------- tier 2
@pytest.fixture
def tmp_tables(write_svc: Services) -> Iterator[tuple[str, str]]:
    suffix = uuid.uuid4().hex[:8]
    parent, child = f"mcp_it_parent_{suffix}", f"mcp_it_child_{suffix}"
    try:
        yield parent, child
    finally:
        for name in (child, parent, f"{parent}_renamed"):
            tables.drop_table(write_svc, name, confirm=name, if_exists=True)


def test_full_lifecycle(write_svc: Services, tmp_tables: tuple[str, str]) -> None:
    parent, child = tmp_tables
    tables.create_table(
        write_svc, parent,
        columns=[
            ColumnDefinition(name="id", type="INT UNSIGNED", nullable=False, auto_increment=True),
            ColumnDefinition(name="email", type="VARCHAR(120)", nullable=False, unique=True),
            ColumnDefinition(name="name", type="VARCHAR(80)"),
        ],
        primary_key=["id"],
    )
    tables.create_table(
        write_svc, child,
        columns=[
            ColumnDefinition(name="id", type="INT UNSIGNED", nullable=False, auto_increment=True),
            ColumnDefinition(name="parent_id", type="INT UNSIGNED", nullable=False),
            ColumnDefinition(name="note", type="VARCHAR(200)"),
        ],
        primary_key=["id"],
        indexes=[IndexDefinition(name="idx_parent", columns=["parent_id"])],
        foreign_keys=[ForeignKeyDefinition(name=f"fk_{child}"[:64], columns=["parent_id"],
                                           ref_table=parent, ref_columns=["id"])],
    )

    # CRUD
    ins = data.insert_data(write_svc, parent, {"email": "a@example.test", "name": "A"})
    pid = ins["last_insert_id"]
    data.bulk_insert_data(write_svc, child, [{"parent_id": pid, "note": "n1"}, {"parent_id": pid, "note": "n2"}])
    rows = data.select_data(write_svc, child, where=[Condition(column="parent_id", value=pid)])
    assert rows["row_count"] == 2
    upd = data.update_data(write_svc, parent, {"name": "B"}, where=[Condition(column="id", value=pid)])
    assert upd["updated"] == 1

    # Constraint errors
    with pytest.raises(ToolExecutionError) as exc:
        data.insert_data(write_svc, parent, {"email": "a@example.test"})
    assert exc.value.category is ErrorCategory.DUPLICATE_RECORD
    with pytest.raises(ToolExecutionError) as exc:
        data.insert_data(write_svc, child, {"parent_id": 999999})
    assert exc.value.category is ErrorCategory.FOREIGN_KEY_VIOLATION
    with pytest.raises(ToolExecutionError) as exc:
        data.delete_data(write_svc, parent, where=[Condition(column="id", value=pid)])
    assert exc.value.category is ErrorCategory.FOREIGN_KEY_VIOLATION

    # Transaction rollback: the insert must be undone when the 2nd statement fails.
    with pytest.raises(ToolExecutionError) as exc:
        query.execute_transaction(write_svc, [
            SqlStatement(sql=f"INSERT INTO {parent} (email) VALUES (%s)", params=["rollback@example.test"]),
            SqlStatement(sql=f"INSERT INTO {child} (parent_id) VALUES (%s)", params=[123456789]),
        ])
    assert exc.value.details["rolled_back"] is True
    check = data.select_data(write_svc, parent, where=[Condition(column="email", value="rollback@example.test")])
    assert check["row_count"] == 0

    # Committed transaction
    query.execute_transaction(write_svc, [
        SqlStatement(sql=f"INSERT INTO {parent} (email) VALUES (%s)", params=["tx@example.test"]),
        SqlStatement(sql=f"UPDATE {parent} SET name = %s WHERE email = %s", params=["TX", "tx@example.test"]),
    ])
    joined = query.execute_query(
        write_svc,
        f"SELECT p.email, COUNT(c.id) AS n FROM {parent} p LEFT JOIN {child} c ON c.parent_id = p.id "
        "GROUP BY p.email ORDER BY p.email",
    )
    assert {r["email"]: r["n"] for r in joined["rows"]} == {"a@example.test": 2, "tx@example.test": 0}

    # Metadata
    cons = info.get_table_constraints(write_svc, child)
    assert any(c["type"] == "FOREIGN KEY" and c["references"]["table"] == parent for c in cons["constraints"])
    assert any(r["from_table"] == child for r in info.get_table_constraints(write_svc, parent)["referenced_by"])
    assert "idx_parent" in {i["name"] for i in info.get_table_indexes(write_svc, child)["indexes"]}

    # Table management
    tables.alter_table(write_svc, child, [AlterOperation(action="add_column",
                       column=ColumnDefinition(name="extra", type="INT", default=0))])
    assert "extra" in {c["name"] for c in tables.describe_table(write_svc, child)["columns"]}
    with pytest.raises(ToolExecutionError) as exc:
        tables.alter_table(write_svc, child, [AlterOperation(action="drop_column", name="extra")])
    assert exc.value.category is ErrorCategory.CONFIRMATION_REQUIRED
    tables.alter_table(write_svc, child, [AlterOperation(action="drop_column", name="extra")], confirm=child)

    with pytest.raises(ToolExecutionError):
        data.delete_data(write_svc, child)  # no WHERE
    assert data.delete_data(write_svc, child, allow_all_rows=True, confirm=child)["deleted"] == 2
    tables.drop_table(write_svc, child, confirm=child)
    tables.truncate_table(write_svc, parent, confirm=parent)
    tables.rename_table(write_svc, parent, f"{parent}_renamed")
    assert data.select_data(write_svc, f"{parent}_renamed")["row_count"] == 0


# ---------------------------------------------------------------- tier 3
def test_database_management(write_svc: Services) -> None:
    if os.environ.get("TEST_ALLOW_CREATE_DATABASE") != "1":
        pytest.skip("TEST_ALLOW_CREATE_DATABASE != 1")
    name = f"mcp_it_db_{uuid.uuid4().hex[:8]}"
    settings = write_svc.settings.model_copy(update={"mcp_allowed_databases": [write_svc.settings.db_name, name]})
    svc = Services(settings, PermissionManager.from_settings(settings), write_svc.db)
    database.create_database(svc, name, confirm=name)
    try:
        assert name in database.list_databases(svc)["databases"]
    finally:
        database.drop_database(svc, name, confirm=name)
    assert name not in database.list_databases(svc)["databases"]
