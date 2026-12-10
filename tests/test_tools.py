"""MCP layer: tool registration, schemas, routing, permissions and responses."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest

from mysql_mcp.permissions import TOOL_GROUPS
from mysql_mcp.server import build_server

from .conftest import make_settings

EXPECTED_TOOLS = {
    "create_database", "drop_database", "list_databases",
    "create_table", "drop_table", "alter_table", "rename_table", "list_tables", "describe_table",
    "insert_data", "bulk_insert_data", "select_data", "update_data", "delete_data", "truncate_table",
    "execute_query", "execute_transaction",
    "get_table_schema", "get_table_indexes", "get_table_constraints", "get_database_status",
}


def server_with(fake_db, **overrides):
    server, svc = build_server(make_settings(**overrides))
    svc.db = fake_db  # swap in the fake connection manager
    return server


def call(server, name: str, args: dict[str, Any]) -> dict[str, Any]:
    result = asyncio.run(server.call_tool(name, args))
    payload = result.structured_content
    assert payload is not None
    assert result.is_error == (not payload["success"])
    assert json.loads(result.content[0].text) == payload
    return payload


def test_all_tools_registered(fake_db) -> None:
    tools = asyncio.run(server_with(fake_db).list_tools())
    names = {t.name for t in tools}
    assert names == EXPECTED_TOOLS == set(TOOL_GROUPS)
    for tool in tools:
        assert tool.description and len(tool.description) > 40
        assert tool.input_schema["type"] == "object"
        assert "ctx" not in tool.input_schema.get("properties", {})


def test_tool_annotations(fake_db) -> None:
    tools = {t.name: t for t in asyncio.run(server_with(fake_db).list_tools())}
    for name in ("drop_table", "drop_database", "truncate_table", "delete_data", "alter_table"):
        assert tools[name].annotations.destructive_hint is True
    for name in ("select_data", "list_tables", "describe_table", "get_table_schema", "execute_query"):
        assert tools[name].annotations.read_only_hint is True


def test_required_schema_fields(fake_db) -> None:
    tools = {t.name: t for t in asyncio.run(server_with(fake_db).list_tools())}
    assert set(tools["insert_data"].input_schema["required"]) == {"table", "data"}
    assert set(tools["update_data"].input_schema["required"]) == {"table", "values"}
    assert "confirm" in tools["drop_table"].input_schema["properties"]
    assert set(tools["execute_transaction"].input_schema["required"]) == {"statements"}


def test_disabled_tools_are_marked_in_description(fake_db) -> None:
    tools = {t.name: t for t in asyncio.run(server_with(fake_db, mcp_enabled_tools=["read"]).list_tools())}
    assert "DISABLED by server policy" in tools["drop_table"].description
    assert "(enabled)" in tools["select_data"].description


@pytest.mark.parametrize(
    ("tool", "args", "expected_sql"),
    [
        ("insert_data", {"table": "users", "data": {"name": "a"}}, "INSERT INTO `appdb`.`users`"),
        ("update_data", {"table": "users", "values": {"name": "b"}, "where": [{"column": "id", "value": 1}]},
         "UPDATE `appdb`.`users`"),
        ("delete_data", {"table": "users", "where": [{"column": "id", "value": 1}]}, "DELETE FROM `appdb`.`users`"),
        ("select_data", {"table": "users"}, "SELECT * FROM `appdb`.`users`"),
        ("truncate_table", {"table": "users", "confirm": "users"}, "TRUNCATE TABLE `appdb`.`users`"),
    ],
)
def test_tool_routes_to_correct_operation(fake_db, tool, args, expected_sql) -> None:
    payload = call(server_with(fake_db), tool, args)
    assert payload["success"], payload
    assert any(s.startswith(expected_sql) for s in fake_db.sql())


def test_permission_enforced_through_mcp(fake_db) -> None:
    server = server_with(fake_db, mcp_enabled_tools=["read"])
    payload = call(server, "insert_data", {"table": "users", "data": {"name": "a"}})
    assert payload["success"] is False
    assert payload["error"]["category"] == "permission_denied"
    assert fake_db.executed == []  # nothing reached the database


def test_destructive_confirmation_flow(fake_db) -> None:
    server = server_with(fake_db)
    fake_db.on(r"information_schema\.TABLES", lambda s, p: [{"present": 1}])
    first = call(server, "drop_table", {"table": "users"})
    assert first["error"]["category"] == "confirmation_required"
    assert first["error"]["details"]["expected_confirm"] == "users"
    assert not any(s.startswith("DROP") for s in fake_db.sql())
    second = call(server, "drop_table", {"table": "users", "confirm": "users"})
    assert second["success"] is True
    assert "DROP TABLE `appdb`.`users`" in fake_db.sql()


def test_injection_through_tool_is_rejected(fake_db) -> None:
    payload = call(server_with(fake_db), "select_data", {"table": "users; DROP TABLE users"})
    assert payload["error"]["category"] == "invalid_table"
    assert fake_db.executed == []


def test_invalid_nested_input_is_schema_error(fake_db) -> None:
    from mcp.server.mcpserver.exceptions import ToolError

    with pytest.raises(ToolError):
        asyncio.run(server_with(fake_db).call_tool(
            "select_data", {"table": "users", "where": [{"column": "id; --", "value": 1}]}))


def test_missing_required_parameter(fake_db) -> None:
    from mcp.server.mcpserver.exceptions import ToolError

    with pytest.raises(ToolError):
        asyncio.run(server_with(fake_db).call_tool("insert_data", {"table": "users"}))


def test_audit_log_has_metadata_but_no_values(fake_db, caplog) -> None:
    logger = logging.getLogger("mysql_mcp")
    previous_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(caplog.handler)
    try:
        call(server_with(fake_db), "insert_data", {"table": "users", "data": {"email": "secret@example.com"}})
    finally:
        logger.removeHandler(caplog.handler)
        logger.setLevel(previous_level)
    record = next(r for r in caplog.records if getattr(r, "tool", None) == "insert_data")
    assert record.status == "success" and record.table == "users" and record.database == "appdb"
    assert record.operation == "insert" and isinstance(record.duration_ms, float)
    text = " ".join(str(r.__dict__) for r in caplog.records)
    assert "secret@example.com" not in text and "not-a-real-password" not in text


def test_no_stdout_output(fake_db, capsys) -> None:
    call(server_with(fake_db), "list_tables", {})
    assert capsys.readouterr().out == ""
