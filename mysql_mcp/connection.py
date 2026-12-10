"""Centralized MySQL connection management.

* A single lazily-created connection pool per process.
* Connect timeout, per-statement execution limit and lock-wait timeout.
* Every borrowed connection is returned to the pool (or closed) on exit.
* ``transaction()`` commits on success and rolls back on any exception.
* ``read_only()`` runs statements inside ``START TRANSACTION READ ONLY`` so the
  server itself rejects writes, then always rolls back.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import mysql.connector
from mysql.connector import errors as mysql_errors
from mysql.connector.pooling import MySQLConnectionPool, PooledMySQLConnection

from .config import Settings
from .errors import ErrorCategory, ToolExecutionError, translate_mysql_error
from .logging_setup import get_logger


class ConnectionManager:
    """Owns the connection pool and hands out configured connections."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._pool: MySQLConnectionPool | None = None
        self._lock = threading.Lock()
        self._is_mariadb: bool | None = None
        self._server_version: str | None = None

    # ------------------------------------------------------------------ pool
    def _connection_kwargs(self) -> dict[str, Any]:
        s = self._settings
        kwargs: dict[str, Any] = {
            "host": s.db_host,
            "port": s.db_port,
            "user": s.db_user,
            "password": s.db_password.get_secret_value(),
            "database": s.db_name,
            "connection_timeout": s.db_connect_timeout,
            "autocommit": False,
            "charset": "utf8mb4",
            "use_unicode": True,
            "get_warnings": False,
            "raise_on_warnings": False,
        }
        if s.db_ssl_ca:
            kwargs["ssl_ca"] = s.db_ssl_ca
            kwargs["ssl_verify_cert"] = True
            kwargs["ssl_verify_identity"] = s.db_ssl_verify_identity
        return kwargs

    def _get_pool(self) -> MySQLConnectionPool:
        if self._pool is None:
            with self._lock:
                if self._pool is None:
                    try:
                        self._pool = MySQLConnectionPool(
                            pool_name=self._settings.db_pool_name,
                            pool_size=self._settings.db_pool_size,
                            pool_reset_session=True,
                            **self._connection_kwargs(),
                        )
                    except mysql_errors.Error as exc:
                        get_logger().error(
                            "Failed to create the connection pool",
                            extra={"error_category": translate_mysql_error(exc).category.value},
                        )
                        raise translate_mysql_error(exc) from None
        return self._pool

    def _configure_session(self, conn: PooledMySQLConnection) -> None:
        """Apply per-session safety limits (re-applied after each pool reset)."""
        s = self._settings
        cursor = conn.cursor()
        try:
            if self._is_mariadb is None:
                cursor.execute("SELECT VERSION()")
                version = str(cursor.fetchone()[0])
                self._server_version = version
                self._is_mariadb = "mariadb" in version.lower()
            if self._is_mariadb:
                cursor.execute("SET SESSION max_statement_time = %s", (float(s.db_query_timeout),))
            else:
                cursor.execute("SET SESSION max_execution_time = %s", (s.db_query_timeout * 1000,))
            cursor.execute("SET SESSION innodb_lock_wait_timeout = %s", (s.db_lock_wait_timeout,))
            cursor.execute(
                "SET SESSION net_read_timeout = %s, net_write_timeout = %s",
                (s.db_query_timeout + 30, s.db_query_timeout + 30),
            )
        finally:
            cursor.close()

    @contextmanager
    def connection(self) -> Iterator[PooledMySQLConnection]:
        """Borrow a configured connection; always returned to the pool."""
        try:
            conn = self._get_pool().get_connection()
        except mysql_errors.Error as exc:
            raise translate_mysql_error(exc) from None
        try:
            if not conn.is_connected():
                conn.reconnect(attempts=2, delay=1)
            self._configure_session(conn)
            yield conn
        finally:
            try:
                if conn.in_transaction:
                    conn.rollback()
            except mysql_errors.Error:
                pass
            try:
                conn.close()  # returns a pooled connection to the pool
            except mysql_errors.Error:
                pass

    # ---------------------------------------------------------- transactions
    @contextmanager
    def transaction(self) -> Iterator[Any]:
        """Yield a dictionary cursor inside a transaction.

        Commits when the block finishes; rolls back on any exception and
        re-raises it as a categorized :class:`ToolExecutionError`.
        """
        with self.connection() as conn:
            cursor = conn.cursor(dictionary=True)
            try:
                conn.start_transaction()
                yield cursor
                conn.commit()
            except BaseException as exc:
                try:
                    conn.rollback()
                except mysql_errors.Error:
                    get_logger().warning("Rollback failed", extra={"error_category": "transaction_failed"})
                if isinstance(exc, mysql_errors.Error):
                    raise translate_mysql_error(exc) from None
                raise
            finally:
                cursor.close()

    @contextmanager
    def read_only(self) -> Iterator[Any]:
        """Yield a dictionary cursor inside a READ ONLY transaction (always rolled back)."""
        with self.connection() as conn:
            cursor = conn.cursor(dictionary=True)
            try:
                conn.start_transaction(readonly=True)
                yield cursor
            except mysql_errors.Error as exc:
                raise translate_mysql_error(exc) from None
            finally:
                try:
                    conn.rollback()
                except mysql_errors.Error:
                    pass
                cursor.close()

    @contextmanager
    def autocommit(self) -> Iterator[Any]:
        """Yield a cursor in autocommit mode (for DDL, which commits implicitly)."""
        with self.connection() as conn:
            conn.autocommit = True
            cursor = conn.cursor(dictionary=True)
            try:
                yield cursor
            except mysql_errors.Error as exc:
                raise translate_mysql_error(exc) from None
            finally:
                cursor.close()
                conn.autocommit = False

    # ---------------------------------------------------------------- status
    def ping(self) -> dict[str, Any]:
        """Verify connectivity and return basic server information."""
        with self.read_only() as cur:
            cur.execute("SELECT VERSION() AS version, CURRENT_USER() AS account, DATABASE() AS db")
            row = cur.fetchone() or {}
        return {
            "connected": True,
            "server_version": row.get("version"),
            "server_flavor": "MariaDB" if self._is_mariadb else "MySQL",
            "account": row.get("account"),
            "default_database": row.get("db"),
        }

    @property
    def is_mariadb(self) -> bool:
        """True if the connected server is MariaDB (known after first use)."""
        return bool(self._is_mariadb)

    def pool_info(self) -> dict[str, Any]:
        """Return pool configuration (no credentials)."""
        return {
            "pool_name": self._settings.db_pool_name,
            "pool_size": self._settings.db_pool_size,
            "initialized": self._pool is not None,
        }

    def close(self) -> None:
        """Close all idle pooled connections (called on shutdown)."""
        pool = self._pool
        if pool is None:
            return
        try:
            pool._remove_connections()  # noqa: SLF001 - no public API for this
        except Exception:  # pragma: no cover - best effort on shutdown
            pass
        self._pool = None


def ensure_connected(manager: ConnectionManager) -> None:
    """Raise a connection error if the database cannot be reached."""
    try:
        manager.ping()
    except ToolExecutionError:
        raise
    except mysql.connector.Error as exc:
        raise translate_mysql_error(exc) from None
    except Exception:
        raise ToolExecutionError(ErrorCategory.CONNECTION, "Cannot connect to the database.") from None
