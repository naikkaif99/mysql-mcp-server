"""End-to-end: launch the server over STDIO exactly as an MCP client (Claude Code) does."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parent.parent


def test_stdio_handshake_and_tool_listing(tmp_path) -> None:
    env = {
        **os.environ,
        "DB_HOST": "127.0.0.1",
        "DB_PORT": "1",          # unreachable on purpose: listing tools must not need the DB
        "DB_USER": "nobody",
        "DB_PASSWORD": "",
        "DB_NAME": "appdb",
        "DB_CONNECT_TIMEOUT": "2",
        "MCP_LOG_FILE": str(tmp_path / "e2e.log"),
    }
    params = StdioServerParameters(command=sys.executable, args=["-m", "mysql_mcp"], env=env, cwd=str(ROOT))

    async def run() -> tuple[list[str], dict]:
        with open(tmp_path / "stderr.log", "w") as errlog:
            async with stdio_client(params, errlog=errlog) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    result = await session.call_tool("list_tables", {})
                    return [t.name for t in tools.tools], result.structured_content

    names, payload = asyncio.run(run())
    assert len(names) == 21
    # The DB is unreachable: the call must fail cleanly with a categorized error.
    assert payload["success"] is False
    assert payload["error"]["category"] == "connection_error"
    log_text = (tmp_path / "e2e.log").read_text(encoding="utf-8")
    assert '"tool": "list_tables"' in log_text and "nobody" not in log_text
