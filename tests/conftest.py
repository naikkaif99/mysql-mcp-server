"""Shared fixtures: settings factory and an in-memory fake connection manager."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from mysql.connector import errors as mysql_errors

from mysql_mcp.config import Settings
from mysql_mcp.errors import translate_mysql_error
from mysql_mcp.operations.common import Services
from mysql_mcp.permissions import PermissionManager

Handler = Callable[[str, tuple[Any, ...]], list[dict[str, Any]] | None]


def make_settings(**overrides: Any) -> Settings:
    """Build Settings without reading the real .env file."""
    values: dict[str, Any] = {
        "db_host": "db.example.test",
        "db_user": "tester",
        "db_password": "not-a-real-password",
        "db_name": "appdb",
        "mcp_enabled_tools": ["all"],
        "mcp_log_file": "",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


class FakeCursor:
    """Records statements and answers them from registered handlers."""

    def __init__(self, db: "FakeDB") -> None:
        self.db = db
        self._rows: list[dict[str, Any]] = []
        self.rowcount = 0
        self.lastrowid: int | None = None
        self.with_rows = False
        self.column_names: tuple[str, ...] = ()

    def execute(self, sql: str, params: Any = ()) -> None:
        params = tuple(params or ())
        self.db.executed.append((sql, params))
        if self.db.fail_on and re.search(self.db.fail_on, sql, re.I):
            raise self.db.fail_error
        rows: list[dict[str, Any]] | None = None
        for pattern, handler in self.db.handlers:
            if re.search(pattern, sql, re.I | re.S):
                rows = handler(sql, params)
                break
        self._rows = list(rows or [])
        self.with_rows = rows is not None
        self.column_names = tuple(self._rows[0]) if self._rows else ()
        self.rowcount = len(self._rows) if rows is not None else self.db.default_rowcount
        self.lastrowid = self.db.default_lastrowid

    def executemany(self, sql: str, seq: list[tuple[Any, ...]]) -> None:
        for params in seq:
            self.execute(sql, params)
        self.rowcount = len(seq)

    def fetchone(self) -> dict[str, Any] | None:
        return self._rows.pop(0) if self._rows else None

    def fetchall(self) -> list[dict[str, Any]]:
        rows, self._rows = self._rows, []
        return rows

    def fetchmany(self, size: int) -> list[dict[str, Any]]:
        rows, self._rows = self._rows[:size], self._rows[size:]
        return rows

    def close(self) -> None:
        pass


class FakeDB:
    """Stand-in for ConnectionManager with transaction bookkeeping."""

    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self.handlers: list[tuple[str, Handler]] = []
        self.commits = 0
        self.rollbacks = 0
        self.modes: list[str] = []
        self.fail_on: str | None = None
        self.fail_error: Exception = mysql_errors.IntegrityError(msg="dup", errno=1062)
        self.default_rowcount = 1
        self.default_lastrowid: int | None = 7
        self.is_mariadb = False
        # Sensible defaults: tables exist with columns id, name, email, age.
        self.columns = ["id", "name", "email", "age"]
        self.on(r"information_schema\.COLUMNS WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION$",
                lambda s, p: [{"name": c} for c in self.columns])
        self.on(r"^SHOW DATABASES", lambda s, p: [{"Database": d} for d in ("appdb", "otherdb", "mysql")])

    def on(self, pattern: str, handler: Handler) -> None:
        """Register a handler; earlier registrations win, so new ones go first."""
        self.handlers.insert(0, (pattern, handler))

    def sql(self) -> list[str]:
        return [s for s, _ in self.executed]

    @contextmanager
    def _cursor(self, mode: str, commit: bool) -> Iterator[FakeCursor]:
        self.modes.append(mode)
        cursor = FakeCursor(self)
        try:
            yield cursor
            if commit:
                self.commits += 1
            else:
                self.rollbacks += 1
        except mysql_errors.Error as exc:
            self.rollbacks += 1
            raise translate_mysql_error(exc) from None
        except BaseException:
            self.rollbacks += 1
            raise

    def transaction(self):  # noqa: D102
        return self._cursor("transaction", commit=True)

    def read_only(self):  # noqa: D102
        return self._cursor("read_only", commit=False)

    def autocommit(self):  # noqa: D102
        return self._cursor("autocommit", commit=True)

    def pool_info(self) -> dict[str, Any]:
        return {"pool_name": "fake", "pool_size": 1, "initialized": True}

    def close(self) -> None:
        pass


@pytest.fixture
def fake_db() -> FakeDB:
    return FakeDB()


@pytest.fixture
def make_services(fake_db: FakeDB) -> Callable[..., Services]:
    def factory(**overrides: Any) -> Services:
        settings = make_settings(**overrides)
        return Services(settings=settings, permissions=PermissionManager.from_settings(settings), db=fake_db)  # type: ignore[arg-type]

    return factory


@pytest.fixture
def svc(make_services: Callable[..., Services]) -> Services:
    return make_services()
