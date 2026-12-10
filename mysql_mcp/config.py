"""Configuration management.

All settings are read from environment variables (optionally loaded from a
.env file). Credentials are never hard-coded; passwords and authentication
tokens are held as SecretStr values.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CsvList = Annotated[list[str], NoDecode]


def _split_csv(value: object) -> list[str]:
    """Turn a comma-separated string (or list) into a clean list of tokens."""
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return [str(item).strip() for item in value if str(item).strip()]  # type: ignore[union-attr]


class Settings(BaseSettings):
    """Runtime settings for the MySQL MCP server."""

    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Connection -----------------------------------------------------
    db_host: str = Field(..., description="MySQL host name or IP address.")
    db_port: int = Field(3306, ge=1, le=65535)
    db_user: str = Field(..., min_length=1)
    db_password: SecretStr = Field(SecretStr(""))
    db_name: str = Field(..., min_length=1)

    db_pool_name: str = "mysql_mcp_pool"
    db_pool_size: int = Field(5, ge=1, le=32)

    db_connect_timeout: int = Field(10, ge=1, le=120)
    db_query_timeout: int = Field(30, ge=1, le=3600)
    db_lock_wait_timeout: int = Field(10, ge=1, le=3600)

    db_ssl_ca: str | None = Field(
        None,
        description="Path to a CA bundle to enable TLS."
    )
    db_ssl_verify_identity: bool = False

    # --- Remote MCP Authentication ------------------------------------
    mcp_auth_token: SecretStr = Field(
        SecretStr(""),
        description="Bearer token used to authenticate remote MCP requests."
    )

    # --- Access control -------------------------------------------------
    # Tokens: group names (read, write, ddl, destructive, admin),
    # individual tool names, or "all".

    mcp_enabled_tools: CsvList = Field(
        default_factory=lambda: ["read"]
    )
    mcp_disabled_tools: CsvList = Field(
        default_factory=list
    )

    # Empty -> only DB_NAME.
    # "*" -> any database the MySQL account can access.
    mcp_allowed_databases: CsvList = Field(
        default_factory=list
    )

    mcp_require_confirmation: bool = True
    mcp_allow_raw_write_sql: bool = False

    # --- Limits ---------------------------------------------------------
    mcp_max_rows: int = Field(1000, ge=1, le=100_000)
    mcp_max_bulk_rows: int = Field(1000, ge=1, le=100_000)

    mcp_max_transaction_statements: int = Field(
        50,
        ge=1,
        le=1000
    )

    mcp_max_sql_length: int = Field(
        20_000,
        ge=100,
        le=1_000_000
    )

    # --- Logging --------------------------------------------------------
    mcp_log_level: str = "INFO"

    mcp_log_file: str | None = Field(
        str(PROJECT_ROOT / "logs" / "mysql_mcp.log"),
        description="JSON-lines log file. Empty string disables file logging."
    )

    # --- Validators -----------------------------------------------------

    @field_validator(
        "mcp_enabled_tools",
        "mcp_disabled_tools",
        "mcp_allowed_databases",
        mode="before"
    )
    @classmethod
    def _parse_csv(cls, value: object) -> list[str]:
        return _split_csv(value)

    @field_validator("mcp_log_level")
    @classmethod
    def _upper_level(cls, value: str) -> str:
        value = value.upper()

        if value not in {
            "DEBUG",
            "INFO",
            "WARNING",
            "ERROR",
            "CRITICAL"
        }:
            raise ValueError(
                "MCP_LOG_LEVEL must be DEBUG, INFO, WARNING, ERROR or CRITICAL"
            )

        return value

    # --- Properties -----------------------------------------------------

    @property
    def allowed_databases(self) -> list[str]:
        """Effective database allow-list (defaults to configured DB_NAME)."""
        return self.mcp_allowed_databases or [self.db_name]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the cached settings instance (loaded once per process)."""
    return Settings()  # type: ignore[call-arg]