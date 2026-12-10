# MySQL Database MCP Server

A production-ready [Model Context Protocol](https://modelcontextprotocol.io) server that exposes MySQL
database operations as **21 independent MCP tools** over STDIO. An AI agent (e.g. Claude Code) picks the
right tool from the tool descriptions; the server enforces validation, an operation-level permission
policy, confirmation for destructive actions, timeouts, and structured error handling, all layered
on top of MySQL's own account privileges, which are never bypassed.

---

## Contents
1. [Architecture](#architecture)
2. [Technology stack](#technology-stack)
3. [Installation](#installation)
4. [Configuration](#configuration)
5. [Tools](#tools)
6. [Permissions & security](#permissions--security)
7. [Claude Code integration](#claude-code-integration)
8. [Running](#running)
9. [Testing](#testing)
10. [Logging](#logging)
11. [Troubleshooting](#troubleshooting)
12. [Limitations](#limitations)

---

## Architecture

```
MCP/
├── mysql_mcp/
│   ├── server.py          # MCP server initialization (MCPServer/FastMCP), STDIO transport, lifespan
│   ├── tools.py           # 21 MCP tool definitions + shared execution wrapper (permissions, audit, errors)
│   ├── config.py          # Pydantic settings from environment / .env
│   ├── connection.py      # Connection pool, session timeouts, transaction / read-only contexts
│   ├── permissions.py     # Tool groups, enabled tools, database allow-list
│   ├── validators.py      # Identifier/type validation, input models, WHERE builder, raw-SQL analysis
│   ├── errors.py          # Error categories, MySQL errno -> safe message translation
│   ├── logging_setup.py   # JSON logs to stderr + rotating file (never stdout)
│   └── operations/        # Pure database logic, independent of MCP
│       ├── database.py    # list / create / drop database
│       ├── tables.py      # list / describe / create / alter / rename / drop / truncate table
│       ├── data.py        # select / insert / bulk insert / update / delete
│       ├── query.py       # execute_query / execute_transaction
│       ├── info.py        # schema, indexes, constraints, server status
│       └── common.py      # Services container, JSON serialization, schema lookups
├── tests/                 # unit, MCP-layer, STDIO end-to-end and live integration tests
├── .env.example           # configuration template
├── .mcp.json              # Claude Code project configuration
└── pyproject.toml
```

**Request flow**

```
Claude Code ──STDIO──▶ MCPServer ──▶ tool function (input schema validated by Pydantic)
                                         │
                                         ▼
                                  execute_tool()  ── permission check ── audit log ── error translation
                                         │
                                         ▼
                              operations/*.py  ── identifier + column validation
                                         │
                                         ▼
                              ConnectionManager ── pooled connection, timeouts,
                                                   transaction / READ ONLY / autocommit
                                         │
                                         ▼
                                       MySQL   (account privileges always enforced)
```

Every tool returns the same envelope (also as JSON text; `isError` is set on failure):

```json
{"success": true,  "tool": "select_data", "data": {...}, "duration_ms": 12.4}
{"success": false, "tool": "drop_table",  "error": {"category": "confirmation_required",
  "message": "...", "details": {"expected_confirm": "jobs"}}, "duration_ms": 0.3}
```

## Technology stack

| Component | Version used |
|---|---|
| Python | 3.11+ (developed on 3.13) |
| Official MCP Python SDK (`mcp`) | 2.3.0 |
| MySQL driver (`mysql-connector-python`) | 26.10 |
| Pydantic / pydantic-settings | 2.14 / 2.16 |
| python-dotenv | 1.2 |
| pytest | 9.2 |

> **FastMCP note:** in MCP SDK 2.x the high-level `FastMCP` class was renamed to
> `mcp.server.mcpserver.MCPServer` (`mcp.server.fastmcp` now only raises a migration error). This
> project uses `MCPServer`, which has the same decorator-based API.

## Installation

```powershell
cd C:\Users\mohdk\MCP
py -3.13 -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
copy .env.example .env      # then edit .env
```

If `pip` fails with TLS or "InvalidChunkLength" errors (a proxy or antivirus inspecting HTTPS), use
`uv` with the system certificate store:

```powershell
$env:UV_LINK_MODE="copy"; uv pip install --system-certs --python .venv\Scripts\python.exe -e ".[dev]"
```

## Configuration

All settings come from environment variables, optionally loaded from `.env` in the project root.
Real environment variables override `.env`. Credentials are never hard-coded; the password is held as
a `SecretStr` and never logged.

| Variable | Default | Purpose |
|---|---|---|
| `DB_HOST` | *(required)* | MySQL host |
| `DB_PORT` | `3306` | Port |
| `DB_USER` | *(required)* | MySQL account |
| `DB_PASSWORD` | empty | Password |
| `DB_NAME` | *(required)* | Default database; cannot be dropped through the server |
| `DB_POOL_SIZE` | `5` | Connection pool size (1–32) |
| `DB_CONNECT_TIMEOUT` | `10` | Seconds to establish a connection |
| `DB_QUERY_TIMEOUT` | `30` | Per-statement limit, enforced by the server (`max_execution_time` on MySQL, `max_statement_time` on MariaDB) |
| `DB_LOCK_WAIT_TIMEOUT` | `10` | `innodb_lock_wait_timeout` for the session |
| `DB_SSL_CA` | unset | CA bundle path; enables TLS with certificate verification |
| `DB_SSL_VERIFY_IDENTITY` | `false` | Also verify the server host name |
| `MCP_ENABLED_TOOLS` | `read` | Groups / tool names / `all` (see below) |
| `MCP_DISABLED_TOOLS` | empty | Groups / tool names to remove |
| `MCP_ALLOWED_DATABASES` | empty (= `DB_NAME`) | Comma list; `*` = any non-system database |
| `MCP_REQUIRE_CONFIRMATION` | `true` | Require `confirm=<name>` for destructive actions |
| `MCP_ALLOW_RAW_WRITE_SQL` | `false` | Allow INSERT/UPDATE/DELETE through `execute_query` |
| `MCP_MAX_ROWS` | `1000` | Max rows returned by any read |
| `MCP_MAX_BULK_ROWS` | `1000` | Max rows per `bulk_insert_data` |
| `MCP_MAX_TRANSACTION_STATEMENTS` | `50` | Max statements per `execute_transaction` |
| `MCP_MAX_SQL_LENGTH` | `20000` | Max characters per SQL string |
| `MCP_LOG_LEVEL` | `INFO` | Log level |
| `MCP_LOG_FILE` | `logs/mysql_mcp.log` | JSON-lines log file; empty disables |

### Database configuration

The configured account's MySQL privileges are the hard boundary. Recommended: create a dedicated
account with only the privileges you intend to expose, for example read-only:

```sql
CREATE USER 'mcp_reader'@'%' IDENTIFIED BY '<strong password>';
GRANT SELECT, SHOW VIEW ON ai_job_recommendation.* TO 'mcp_reader'@'%';
```

or read/write without DDL:

```sql
GRANT SELECT, INSERT, UPDATE, DELETE ON ai_job_recommendation.* TO 'mcp_writer'@'%';
```

Even if `MCP_ENABLED_TOOLS=all`, a tool fails with `database_permission_denied` when the account lacks
the privilege. Using an `admin`/root account works but removes this safety net.

## Tools

`database` is optional on every tool and defaults to `DB_NAME`. Values are always sent as bound parameters.

### Database management

| Tool | Group | Description | Key parameters |
|---|---|---|---|
| `list_databases` | read | Databases allowed by policy (system schemas hidden) | — |
| `create_database` | admin | Create a database | `name`, `confirm=name`, `charset`, `collation` |
| `drop_database` | destructive | Drop a database (never `DB_NAME` or system schemas) | `name`, `confirm=name` |

### Table management

| Tool | Group | Description | Key parameters |
|---|---|---|---|
| `list_tables` | read | Tables/views with engine, row estimate, size | `include_views` |
| `describe_table` | read | Column metadata | `table` |
| `create_table` | ddl | Create from structured definitions | `table`, `columns[]`, `primary_key`, `indexes[]`, `foreign_keys[]`, `engine`, `charset`, `if_not_exists` |
| `alter_table` | ddl | Structured ALTER operations | `table`, `operations[]`, `confirm` for drops/modify |
| `rename_table` | ddl | Rename a table | `table`, `new_name` |
| `drop_table` | destructive | Drop a table | `table`, `confirm=table`, `if_exists` |

Column definition: `{"name", "type", "nullable", "default", "has_default", "auto_increment", "unique",
"primary_key", "on_update_current_timestamp", "comment"}`. Supported types: integer types (with
`UNSIGNED`), `DECIMAL/NUMERIC(p,s)`, `FLOAT/DOUBLE`, `BIT`, `CHAR/VARCHAR/BINARY/VARBINARY(n)`,
`TEXT`/`BLOB` variants, `DATE/DATETIME/TIMESTAMP/TIME(fsp)`, `YEAR`, `JSON`, `BOOLEAN`, `ENUM/SET(...)`,
spatial types.

`alter_table` actions: `add_column`, `modify_column`*, `rename_column`, `drop_column`*, `add_index`,
`drop_index`*, `add_foreign_key`, `drop_foreign_key`*, `add_primary_key`, `drop_primary_key`*
(* = destructive → requires `confirm=<table>`).

### Data operations

| Tool | Group | Description | Key parameters |
|---|---|---|---|
| `select_data` | read | Read one table | `columns`, `where[]`, `match`, `order_by[]`, `limit`, `offset`, `distinct` |
| `insert_data` | write | Insert one row | `table`, `data{}` |
| `bulk_insert_data` | write | Insert many rows atomically | `table`, `rows[]` |
| `update_data` | write | Update rows | `table`, `values{}`, `where[]` (required) |
| `delete_data` | write | Delete rows | `table`, `where[]` (required) |
| `truncate_table` | destructive | Remove all rows | `table`, `confirm=table` |

`where` items: `{"column": "status", "op": "=", "value": "open"}`; operators `= != < <= > >= LIKE NOT LIKE IN
NOT IN IS NULL IS NOT NULL BETWEEN`; `match` = `all` (AND) or `any` (OR). Update/delete of **every** row
requires `allow_all_rows=true` **and** `confirm=<table>`.

### Query operations

| Tool | Group | Description |
|---|---|---|
| `execute_query` | read | One SQL statement with `%s` placeholders and `params`. SELECT/SHOW/EXPLAIN/WITH run in a `READ ONLY` transaction (server-enforced). INSERT/UPDATE/DELETE/REPLACE require `MCP_ALLOW_RAW_WRITE_SQL=true` plus the matching write tool permission. DDL, `CALL`, `SET`, `USE`, `GRANT`, etc. are refused. |
| `execute_transaction` | write | Several SELECT/INSERT/UPDATE/DELETE/REPLACE statements in one transaction; any failure rolls back everything and reports `failed_statement_index`. DDL is refused because it commits implicitly. |

### Database information

| Tool | Group | Description |
|---|---|---|
| `get_table_schema` | read | `SHOW CREATE TABLE`, engine, collation, detailed columns |
| `get_table_indexes` | read | Indexes with ordered columns, uniqueness, cardinality |
| `get_table_constraints` | read | PK / UNIQUE / FK (with referenced table and rules) / CHECK, plus tables that reference this one |
| `get_database_status` | read | Connectivity, version, account, uptime, threads, database size, pool info |

### Error categories

`validation_error`, `missing_parameter`, `invalid_database`, `invalid_table`, `invalid_column`,
`permission_denied` (server policy), `confirmation_required`, `database_permission_denied` (MySQL
privileges), `connection_error`, `duplicate_record`, `already_exists`, `foreign_key_violation`,
`sql_syntax_error`, `data_error`, `timeout`, `transaction_failed`, `unexpected_error`.

## Permissions & security

**Permission groups** (`MCP_ENABLED_TOOLS`, default `read`):

| Group | Tools |
|---|---|
| `read` | list_databases, list_tables, describe_table, select_data, execute_query, get_table_schema, get_table_indexes, get_table_constraints, get_database_status |
| `write` | insert_data, bulk_insert_data, update_data, delete_data, execute_transaction |
| `ddl` | create_table, alter_table, rename_table |
| `destructive` | drop_table, truncate_table, drop_database |
| `admin` | create_database |

Examples: `MCP_ENABLED_TOOLS=read,write` • `MCP_ENABLED_TOOLS=all` with `MCP_DISABLED_TOOLS=destructive,admin`
• `MCP_ENABLED_TOOLS=read,insert_data`. Disabled tools stay listed (their description says
`DISABLED by server policy`) and return `permission_denied` without touching the database.

**Security controls**

| Threat | Control |
|---|---|
| SQL injection via values | Every value is a bound `%s` parameter |
| Injection via identifiers | Names must match `^[A-Za-z_][A-Za-z0-9_$]{0,63}$`, then are back-quoted; columns are checked against `information_schema` |
| Injection via DDL fragments | Column types, defaults, comments, FK actions, engines and charsets are validated against explicit grammars or allow-lists |
| Stacked queries | One statement per SQL string (detected outside literals and comments); executable comments `/*! */` refused |
| Raw SQL writes | Read statements run in `START TRANSACTION READ ONLY`; writes need `MCP_ALLOW_RAW_WRITE_SQL`; DDL refused; UPDATE/DELETE without WHERE refused |
| File / DoS primitives | `INTO OUTFILE/DUMPFILE`, `LOAD_FILE`, `LOAD DATA`, `SLEEP`, `BENCHMARK`, locking reads refused |
| Unauthorized databases | `MCP_ALLOWED_DATABASES` allow-list; system schemas always blocked; raw SQL scanned for `db.table` references |
| Destructive actions | Group must be enabled **and** `confirm` must equal the object name |
| Runaway queries | Server-side statement timeout, lock-wait timeout, connect timeout, row caps |
| Partial writes | Writes run in transactions; rollback on any error |
| Information leakage | Driver messages replaced by safe category messages; no stack traces, hosts, users or row values in responses or logs |
| Privilege bypass | None possible: the server only ever acts as the configured MySQL account |

## Claude Code integration

The project ships a `.mcp.json` (project scope) that launches the server from its virtualenv:

```json
{
  "mcpServers": {
    "mysql": {
      "type": "stdio",
      "command": "C:/Users/mohdk/MCP/.venv/Scripts/python.exe",
      "args": ["-m", "mysql_mcp"],
      "env": {}
    }
  }
}
```

Credentials are read from `C:\Users\mohdk\MCP\.env`, so they never appear in `.mcp.json`. Open Claude
Code in `C:\Users\mohdk\MCP`, approve the project server when prompted, then check with `/mcp`.

To make it available in every project (user scope) instead:

```powershell
claude mcp add mysql --scope user -- C:/Users/mohdk/MCP/.venv/Scripts/python.exe -m mysql_mcp
```

## Running

```powershell
.venv\Scripts\python -m mysql_mcp      # or: .venv\Scripts\mysql-mcp.exe
```

The process speaks MCP over stdin/stdout and is normally started by the MCP client. To explore it
interactively: `npx @modelcontextprotocol/inspector .venv\Scripts\python.exe -m mysql_mcp`.

## Testing

```powershell
.venv\Scripts\python -m pytest -q                 # unit + MCP + STDIO e2e (no database needed)
.venv\Scripts\python -m pytest -m integration -v  # live tests
```

| Suite | Needs | Covers |
|---|---|---|
| `test_validators.py` | — | identifiers, injection payloads, column types, defaults, WHERE builder, raw-SQL analysis |
| `test_permissions_and_errors.py` | — | permission groups, allow-lists, CSV env parsing, secret masking, errno mapping, no leakage |
| `test_operations.py` | — | all operations' SQL, parameterization, CRUD, DDL, confirmations, rollback, cross-DB blocking |
| `test_tools.py` | — | registration of all 21 tools, schemas, annotations, routing, permissions, confirmation flow, audit log, no stdout |
| `test_stdio_e2e.py` | — | real subprocess over STDIO with the MCP client SDK |
| `test_integration.py` tier 1 | `DB_PASSWORD` set | connectivity, read-only tools, timeouts on the real DB (**read-only**) |
| tier 2 | `TEST_DB_NAME=<existing disposable DB>` | full CRUD/DDL/FK/duplicate/rollback lifecycle in temporary `mcp_it_*` tables |
| tier 3 | tier 2 + `TEST_ALLOW_CREATE_DATABASE=1` | create_database / drop_database on a temporary `mcp_it_db_*` |

Tier 2 refuses to run if `TEST_DB_NAME` equals `DB_NAME`.

## Logging

JSON lines to **stderr** and `logs/mysql_mcp.log` (rotating, 5 × 5 MB); nothing is written to stdout.

```json
{"timestamp": "2026-12-09T12:00:00+00:00", "level": "INFO", "logger": "mysql_mcp", "message": "tool succeeded",
 "tool": "update_data", "operation": "update", "status": "success", "database": "ai_job_recommendation",
 "table": "jobs", "duration_ms": 18.3, "client": "claude-code/2.1.0", "request_id": "5"}
```

Never logged: passwords, SQL parameters, row values, raw driver messages.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `configuration error: ... db_host Field required` | Create `.env` from `.env.example` or set `DB_*` variables |
| `connection_error: Authentication ... failed` | Wrong `DB_USER`/`DB_PASSWORD`, or the account is not allowed from your IP (`'user'@'host'`) |
| `connection_error: Cannot connect` | Host/port wrong, server down, or firewall / security group blocking 3306 |
| `permission_denied ... disabled by the server's permission policy` | Add the group/tool to `MCP_ENABLED_TOOLS` and restart the client |
| `permission_denied ... MCP_ALLOWED_DATABASES` | Add the database to `MCP_ALLOWED_DATABASES` |
| `database_permission_denied` | The MySQL account lacks the privilege; grant it in MySQL (the server never bypasses this) |
| `confirmation_required` | Ask the user, then repeat with `confirm` equal to the table/database name |
| `timeout` | Optimize the query or raise `DB_QUERY_TIMEOUT` |
| Server not shown in `/mcp` | Check the path in `.mcp.json`, approve the project server, see `logs/mysql_mcp.log` |
| `No module named 'mcp.server.fastmcp'` in your own code | SDK 2.x renamed it; import `MCPServer` from `mcp.server.mcpserver` |

## Limitations

- `select_data` reads a single table; joins and aggregates go through `execute_query` (read-only).
- Raw SQL analysis is conservative: an alias that happens to equal a non-allowed database name is refused.
- Stored procedures, triggers, views, events and user management are not exposed as tools (by design).
- `execute_transaction` cannot include DDL, because MySQL commits DDL implicitly.
- `CHECK` constraint details need MySQL 8.0.16+ or MariaDB 10.2+; older servers just omit them.
