"""Schema and server information operations (read-only)."""

from __future__ import annotations

from typing import Any

from ..validators import qualified_table, validate_identifier
from .common import Services, fetch_table_columns, serialize_rows, to_json_value


def get_table_schema(svc: Services, table: str, database: str | None = None) -> dict[str, Any]:
    """Return the CREATE TABLE statement plus column, index and foreign key metadata."""
    db = svc.resolve_database(database)
    validate_identifier(table, "table")
    with svc.db.read_only() as cur:
        fetch_table_columns(cur, db, table)
        cur.execute(f"SHOW CREATE TABLE {qualified_table(db, table)}")
        row = cur.fetchone() or {}
        create_sql = row.get("Create Table") or row.get("Create View")
        cur.execute(
            "SELECT TABLE_TYPE AS type, ENGINE AS engine, TABLE_COLLATION AS collation, "
            "AUTO_INCREMENT AS auto_increment, TABLE_ROWS AS estimated_rows, TABLE_COMMENT AS comment "
            "FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
            (db, table),
        )
        meta = serialize_rows(cur.fetchall())
        cur.execute(
            "SELECT COLUMN_NAME AS name, COLUMN_TYPE AS type, IS_NULLABLE = 'YES' AS nullable, "
            "COLUMN_DEFAULT AS `default`, COLUMN_KEY AS `key`, EXTRA AS extra, "
            "CHARACTER_SET_NAME AS charset, COLLATION_NAME AS collation, COLUMN_COMMENT AS comment "
            "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s "
            "ORDER BY ORDINAL_POSITION",
            (db, table),
        )
        columns = serialize_rows(cur.fetchall())
    for col in columns:
        col["nullable"] = bool(col["nullable"])
    return {
        "database": db,
        "table": table,
        "table_info": meta[0] if meta else {},
        "columns": columns,
        "create_statement": create_sql,
    }


def get_table_indexes(svc: Services, table: str, database: str | None = None) -> dict[str, Any]:
    """Return the indexes of a table, with their columns in order."""
    db = svc.resolve_database(database)
    validate_identifier(table, "table")
    with svc.db.read_only() as cur:
        fetch_table_columns(cur, db, table)
        cur.execute(
            "SELECT INDEX_NAME AS name, NON_UNIQUE AS non_unique, SEQ_IN_INDEX AS seq, "
            "COLUMN_NAME AS column_name, SUB_PART AS sub_part, INDEX_TYPE AS index_type, "
            "CARDINALITY AS cardinality, NULLABLE AS nullable "
            "FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s "
            "ORDER BY INDEX_NAME, SEQ_IN_INDEX",
            (db, table),
        )
        rows = cur.fetchall()
    indexes: dict[str, dict[str, Any]] = {}
    for row in rows:
        idx = indexes.setdefault(
            row["name"],
            {
                "name": row["name"],
                "primary": row["name"] == "PRIMARY",
                "unique": not int(row["non_unique"]),
                "type": row["index_type"],
                "columns": [],
            },
        )
        idx["columns"].append(
            {
                "column": row["column_name"],
                "sub_part": to_json_value(row["sub_part"]),
                "cardinality": to_json_value(row["cardinality"]),
                "nullable": row["nullable"] == "YES",
            }
        )
    return {"database": db, "table": table, "indexes": list(indexes.values()), "count": len(indexes)}


def get_table_constraints(svc: Services, table: str, database: str | None = None) -> dict[str, Any]:
    """Return PK / UNIQUE / FOREIGN KEY / CHECK constraints and incoming references."""
    db = svc.resolve_database(database)
    validate_identifier(table, "table")
    with svc.db.read_only() as cur:
        fetch_table_columns(cur, db, table)
        cur.execute(
            "SELECT tc.CONSTRAINT_NAME AS name, tc.CONSTRAINT_TYPE AS type, "
            "kcu.COLUMN_NAME AS column_name, kcu.ORDINAL_POSITION AS pos, "
            "kcu.REFERENCED_TABLE_SCHEMA AS ref_database, kcu.REFERENCED_TABLE_NAME AS ref_table, "
            "kcu.REFERENCED_COLUMN_NAME AS ref_column, rc.UPDATE_RULE AS on_update, rc.DELETE_RULE AS on_delete "
            "FROM information_schema.TABLE_CONSTRAINTS tc "
            "LEFT JOIN information_schema.KEY_COLUMN_USAGE kcu "
            "  ON kcu.CONSTRAINT_SCHEMA = tc.CONSTRAINT_SCHEMA AND kcu.CONSTRAINT_NAME = tc.CONSTRAINT_NAME "
            "  AND kcu.TABLE_NAME = tc.TABLE_NAME "
            "LEFT JOIN information_schema.REFERENTIAL_CONSTRAINTS rc "
            "  ON rc.CONSTRAINT_SCHEMA = tc.CONSTRAINT_SCHEMA AND rc.CONSTRAINT_NAME = tc.CONSTRAINT_NAME "
            "  AND rc.TABLE_NAME = tc.TABLE_NAME "
            "WHERE tc.TABLE_SCHEMA = %s AND tc.TABLE_NAME = %s "
            "ORDER BY tc.CONSTRAINT_TYPE, tc.CONSTRAINT_NAME, kcu.ORDINAL_POSITION",
            (db, table),
        )
        rows = cur.fetchall()

        check_clauses: dict[str, str] = {}
        try:
            cur.execute(
                "SELECT cc.CONSTRAINT_NAME AS name, cc.CHECK_CLAUSE AS clause "
                "FROM information_schema.CHECK_CONSTRAINTS cc "
                "JOIN information_schema.TABLE_CONSTRAINTS tc "
                "  ON tc.CONSTRAINT_SCHEMA = cc.CONSTRAINT_SCHEMA AND tc.CONSTRAINT_NAME = cc.CONSTRAINT_NAME "
                "WHERE tc.TABLE_SCHEMA = %s AND tc.TABLE_NAME = %s AND tc.CONSTRAINT_TYPE = 'CHECK'",
                (db, table),
            )
            check_clauses = {r["name"]: r["clause"] for r in cur.fetchall()}
        except Exception:  # CHECK_CONSTRAINTS missing on older servers
            check_clauses = {}

        cur.execute(
            "SELECT kcu.CONSTRAINT_NAME AS name, kcu.TABLE_SCHEMA AS from_database, "
            "kcu.TABLE_NAME AS from_table, kcu.COLUMN_NAME AS from_column, "
            "kcu.REFERENCED_COLUMN_NAME AS to_column "
            "FROM information_schema.KEY_COLUMN_USAGE kcu "
            "WHERE kcu.REFERENCED_TABLE_SCHEMA = %s AND kcu.REFERENCED_TABLE_NAME = %s "
            "ORDER BY kcu.TABLE_NAME, kcu.CONSTRAINT_NAME, kcu.ORDINAL_POSITION",
            (db, table),
        )
        incoming = serialize_rows(cur.fetchall())

    constraints: dict[str, dict[str, Any]] = {}
    for row in rows:
        con = constraints.setdefault(
            row["name"], {"name": row["name"], "type": row["type"], "columns": []}
        )
        if row["column_name"]:
            con["columns"].append(row["column_name"])
        if row["type"] == "FOREIGN KEY":
            con.setdefault("references", {"database": row["ref_database"], "table": row["ref_table"], "columns": []})
            con["references"]["columns"].append(row["ref_column"])
            con["on_update"], con["on_delete"] = row["on_update"], row["on_delete"]
        if row["type"] == "CHECK" and row["name"] in check_clauses:
            con["check_clause"] = check_clauses[row["name"]]
    visible_incoming = [r for r in incoming if svc.permissions.database_visible(r["from_database"])]
    return {
        "database": db,
        "table": table,
        "constraints": list(constraints.values()),
        "referenced_by": visible_incoming,
    }


_STATUS_VARS = (
    "Uptime", "Threads_connected", "Threads_running", "Questions",
    "Slow_queries", "Aborted_connects", "Connections", "Max_used_connections",
)


def get_database_status(svc: Services, database: str | None = None) -> dict[str, Any]:
    """Return server health, connection info and database size statistics."""
    db = svc.resolve_database(database)
    with svc.db.read_only() as cur:
        cur.execute("SELECT VERSION() AS version, CURRENT_USER() AS account")
        server = cur.fetchone() or {}
        placeholders = ", ".join(["%s"] * len(_STATUS_VARS))
        cur.execute(f"SHOW GLOBAL STATUS WHERE Variable_name IN ({placeholders})", _STATUS_VARS)
        status = {r["Variable_name"]: to_json_value(r["Value"]) for r in cur.fetchall()}
        cur.execute(
            "SELECT COUNT(*) AS table_count, COALESCE(SUM(DATA_LENGTH), 0) AS data_bytes, "
            "COALESCE(SUM(INDEX_LENGTH), 0) AS index_bytes, COALESCE(SUM(TABLE_ROWS), 0) AS estimated_rows "
            "FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s",
            (db,),
        )
        size = {k: to_json_value(v) for k, v in (cur.fetchone() or {}).items()}
        cur.execute(
            "SELECT DEFAULT_CHARACTER_SET_NAME AS charset, DEFAULT_COLLATION_NAME AS collation "
            "FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s",
            (db,),
        )
        schema = cur.fetchone() or {}
    return {
        "connected": True,
        "server_version": server.get("version"),
        "server_flavor": "MariaDB" if svc.db.is_mariadb else "MySQL",
        "account": server.get("account"),
        "database": db,
        "database_exists": bool(schema),
        "charset": schema.get("charset"),
        "collation": schema.get("collation"),
        "size": size,
        "server_status": status,
        "pool": svc.db.pool_info(),
        "limits": {
            "query_timeout_seconds": svc.settings.db_query_timeout,
            "max_rows": svc.settings.mcp_max_rows,
        },
    }
