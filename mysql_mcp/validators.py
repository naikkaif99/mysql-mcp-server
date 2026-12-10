"""Input validation and safe SQL building blocks.

Values are always sent as bound parameters. Identifiers (database, table,
column, index and constraint names) cannot be parameterized in MySQL, so they
are validated against a strict allow-list pattern and then back-quoted.
Free-form DDL fragments (column types, defaults) are validated against
explicit grammars instead of being interpolated as raw text.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .errors import ErrorCategory, ToolExecutionError

# ---------------------------------------------------------------------------
# Identifiers
# ---------------------------------------------------------------------------

IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]{0,63}$")
SYSTEM_DATABASES = frozenset({"mysql", "information_schema", "performance_schema", "sys"})

_KIND_TO_CATEGORY = {
    "database": ErrorCategory.INVALID_DATABASE,
    "table": ErrorCategory.INVALID_TABLE,
    "column": ErrorCategory.INVALID_COLUMN,
}


def validate_identifier(name: Any, kind: str = "identifier") -> str:
    """Validate a MySQL identifier and return it unchanged.

    Accepts 1-64 characters: letters, digits, ``_`` and ``$``, not starting
    with a digit. Anything else (quotes, spaces, dots, semicolons, comments)
    is rejected, which makes identifier-based SQL injection impossible.
    """
    category = _KIND_TO_CATEGORY.get(kind, ErrorCategory.VALIDATION)
    if name is None or (isinstance(name, str) and not name.strip()):
        raise ToolExecutionError(ErrorCategory.MISSING_PARAMETER, f"A {kind} name is required.")
    if not isinstance(name, str) or not IDENTIFIER_RE.fullmatch(name):
        raise ToolExecutionError(
            category,
            f"Invalid {kind} name. Use 1-64 letters, digits, '_' or '$', not starting with a digit.",
            details={kind: str(name)[:64]},
        )
    return name


def quote_identifier(name: str, kind: str = "identifier") -> str:
    """Validate and back-quote an identifier."""
    return f"`{validate_identifier(name, kind)}`"


def qualified_table(database: str, table: str) -> str:
    """Return a validated, fully-qualified ```db`.`table``` reference."""
    return f"{quote_identifier(database, 'database')}.{quote_identifier(table, 'table')}"


def require_confirmation(confirm: str | None, expected: str, action: str) -> None:
    """Require ``confirm`` to exactly equal the name of the object being changed."""
    if confirm != expected:
        raise ToolExecutionError(
            ErrorCategory.CONFIRMATION_REQUIRED,
            f"{action} is destructive. Ask the user to confirm, then repeat the call "
            f"with confirm='{expected}'.",
            details={"expected_confirm": expected},
        )


# ---------------------------------------------------------------------------
# Column types and defaults (for CREATE / ALTER TABLE)
# ---------------------------------------------------------------------------

_INT_TYPES = r"TINYINT|SMALLINT|MEDIUMINT|INT|INTEGER|BIGINT"
_SIMPLE_TYPES = (
    r"BOOL|BOOLEAN|DATE|YEAR|TINYTEXT|TEXT|MEDIUMTEXT|LONGTEXT|TINYBLOB|BLOB|MEDIUMBLOB|"
    r"LONGBLOB|JSON|GEOMETRY|POINT|LINESTRING|POLYGON|SERIAL"
)
_ENUM_VALUE = r"'(?:[^'\\]|'')*'"
COLUMN_TYPE_RE = re.compile(
    rf"""^(?:
        (?:{_INT_TYPES})(?:\(\d{{1,3}}\))?(?:\s+UNSIGNED)?(?:\s+ZEROFILL)?
      | (?:DECIMAL|NUMERIC|DEC|FIXED)(?:\(\d{{1,2}}(?:\s*,\s*\d{{1,2}})?\))?(?:\s+UNSIGNED)?
      | (?:FLOAT|DOUBLE|REAL)(?:\(\d{{1,3}}(?:\s*,\s*\d{{1,2}})?\))?(?:\s+UNSIGNED)?
      | BIT(?:\(\d{{1,2}}\))?
      | (?:CHAR|BINARY)(?:\(\d{{1,3}}\))?
      | (?:VARCHAR|VARBINARY)\(\d{{1,5}}\)
      | (?:DATETIME|TIMESTAMP|TIME)(?:\([0-6]\))?
      | (?:ENUM|SET)\(\s*{_ENUM_VALUE}(?:\s*,\s*{_ENUM_VALUE}){{0,254}}\s*\)
      | (?:{_SIMPLE_TYPES})
    )$""",
    re.IGNORECASE | re.VERBOSE,
)

_SAFE_DEFAULT_STRING_RE = re.compile(r"^[\w .,:@/+\-]{0,255}$", re.UNICODE)
_DEFAULT_KEYWORDS = {
    "CURRENT_TIMESTAMP",
    "CURRENT_TIMESTAMP()",
    "NOW()",
    "CURRENT_DATE",
    "CURRENT_TIME",
    "NULL",
}
_SAFE_COMMENT_RE = re.compile(r"^[^'\\\x00\r\n;]{0,1024}$")
_FK_ACTIONS = {"RESTRICT", "CASCADE", "SET NULL", "NO ACTION", "SET DEFAULT"}


def validate_column_type(column_type: str) -> str:
    """Validate a column data type against the supported grammar."""
    normalized = " ".join(column_type.strip().split())
    if not COLUMN_TYPE_RE.fullmatch(normalized):
        raise ToolExecutionError(
            ErrorCategory.VALIDATION,
            "Unsupported or invalid column type.",
            details={"type": column_type[:80]},
        )
    if re.match(r"(ENUM|SET)\s*\(", normalized, re.I):
        # Keep ENUM/SET member literals exactly as given.
        paren = normalized.find("(")
        return normalized[:paren].upper() + normalized[paren:]
    return normalized.upper()


def render_default(value: Any) -> str:
    """Render a DEFAULT literal safely (DDL cannot use bound parameters)."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float, Decimal)):
        return str(value)
    if isinstance(value, str):
        if value.upper() in _DEFAULT_KEYWORDS:
            return value.upper()
        if re.fullmatch(r"-?\d+(\.\d+)?", value):
            return value
        if _SAFE_DEFAULT_STRING_RE.fullmatch(value):
            return "'" + value + "'"
    raise ToolExecutionError(
        ErrorCategory.VALIDATION,
        "Unsupported DEFAULT value. Use a number, boolean, NULL, CURRENT_TIMESTAMP "
        "or a simple string (letters, digits, space and . , : @ / + -).",
    )


def render_comment(comment: str) -> str:
    """Render a COMMENT literal safely."""
    if not _SAFE_COMMENT_RE.fullmatch(comment):
        raise ToolExecutionError(
            ErrorCategory.VALIDATION,
            "Comments may not contain quotes, backslashes, semicolons or line breaks.",
        )
    return "'" + comment + "'"


# ---------------------------------------------------------------------------
# Pydantic input models (they become the tools' JSON input schemas)
# ---------------------------------------------------------------------------

FilterOperator = Literal[
    "=", "!=", "<", "<=", ">", ">=", "LIKE", "NOT LIKE",
    "IN", "NOT IN", "IS NULL", "IS NOT NULL", "BETWEEN",
]


class Condition(BaseModel):
    """A single WHERE condition. Values are always sent as bound parameters."""

    model_config = ConfigDict(extra="forbid")

    column: str = Field(..., description="Column name.")
    op: FilterOperator = Field("=", description="Comparison operator.")
    value: Any = Field(
        None,
        description="Value to compare. A list for IN / NOT IN, a 2-item list for "
        "BETWEEN, omitted for IS NULL / IS NOT NULL.",
    )

    @model_validator(mode="after")
    def _check_value(self) -> "Condition":
        validate_identifier(self.column, "column")
        if self.op in ("IN", "NOT IN"):
            if not isinstance(self.value, list) or not self.value:
                raise ValueError(f"{self.op} requires a non-empty list value")
        elif self.op == "BETWEEN":
            if not isinstance(self.value, list) or len(self.value) != 2:
                raise ValueError("BETWEEN requires a list of exactly two values")
        elif self.op not in ("IS NULL", "IS NOT NULL") and isinstance(self.value, (list, dict)):
            raise ValueError(f"Operator {self.op} requires a scalar value")
        return self


class OrderBy(BaseModel):
    """ORDER BY clause item."""

    model_config = ConfigDict(extra="forbid")

    column: str
    direction: Literal["ASC", "DESC"] = "ASC"

    @field_validator("column")
    @classmethod
    def _col(cls, value: str) -> str:
        return validate_identifier(value, "column")


class ColumnDefinition(BaseModel):
    """Column definition for create_table / alter_table."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., description="Column name.")
    type: str = Field(..., description="MySQL data type, e.g. 'INT UNSIGNED', 'VARCHAR(255)', "
                      "'DECIMAL(10,2)', 'DATETIME', \"ENUM('a','b')\".")
    nullable: bool = Field(True, description="Allow NULL values.")
    default: Any = Field(None, description="Default value (omit for no default).")
    has_default: bool = Field(False, description="Set true to emit DEFAULT (needed for DEFAULT NULL).")
    auto_increment: bool = False
    unique: bool = False
    primary_key: bool = Field(False, description="Single-column primary key shortcut.")
    on_update_current_timestamp: bool = False
    comment: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return validate_identifier(value, "column")

    @field_validator("type")
    @classmethod
    def _type(cls, value: str) -> str:
        return validate_column_type(value)

    def render(self) -> str:
        """Render the column definition as SQL."""
        parts = [quote_identifier(self.name, "column"), self.type]
        parts.append("NULL" if self.nullable and not self.primary_key else "NOT NULL")
        if self.has_default or self.default is not None:
            parts.append("DEFAULT " + render_default(self.default))
        if self.on_update_current_timestamp:
            parts.append("ON UPDATE CURRENT_TIMESTAMP")
        if self.auto_increment:
            parts.append("AUTO_INCREMENT")
        if self.unique:
            parts.append("UNIQUE")
        if self.comment:
            parts.append("COMMENT " + render_comment(self.comment))
        return " ".join(parts)


class IndexDefinition(BaseModel):
    """Index definition."""

    model_config = ConfigDict(extra="forbid")

    name: str
    columns: list[str] = Field(..., min_length=1)
    unique: bool = False

    @model_validator(mode="after")
    def _check(self) -> "IndexDefinition":
        validate_identifier(self.name, "index")
        for col in self.columns:
            validate_identifier(col, "column")
        return self

    def render(self) -> str:
        cols = ", ".join(quote_identifier(c, "column") for c in self.columns)
        kind = "UNIQUE INDEX" if self.unique else "INDEX"
        return f"{kind} {quote_identifier(self.name, 'index')} ({cols})"


class ForeignKeyDefinition(BaseModel):
    """Foreign key definition."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(None, description="Constraint name (optional).")
    columns: list[str] = Field(..., min_length=1)
    ref_table: str
    ref_columns: list[str] = Field(..., min_length=1)
    ref_database: str | None = Field(None, description="Defaults to the same database.")
    on_delete: str = "RESTRICT"
    on_update: str = "RESTRICT"

    @model_validator(mode="after")
    def _check(self) -> "ForeignKeyDefinition":
        if self.name:
            validate_identifier(self.name, "constraint")
        for col in [*self.columns, *self.ref_columns]:
            validate_identifier(col, "column")
        validate_identifier(self.ref_table, "table")
        if self.ref_database:
            validate_identifier(self.ref_database, "database")
        if len(self.columns) != len(self.ref_columns):
            raise ValueError("columns and ref_columns must have the same length")
        for attr in ("on_delete", "on_update"):
            action = " ".join(getattr(self, attr).upper().split())
            if action not in _FK_ACTIONS:
                raise ValueError(f"{attr} must be one of {sorted(_FK_ACTIONS)}")
            setattr(self, attr, action)
        return self

    def render(self, default_database: str) -> str:
        cols = ", ".join(quote_identifier(c, "column") for c in self.columns)
        ref_cols = ", ".join(quote_identifier(c, "column") for c in self.ref_columns)
        ref = qualified_table(self.ref_database or default_database, self.ref_table)
        prefix = f"CONSTRAINT {quote_identifier(self.name, 'constraint')} " if self.name else ""
        return (
            f"{prefix}FOREIGN KEY ({cols}) REFERENCES {ref} ({ref_cols}) "
            f"ON DELETE {self.on_delete} ON UPDATE {self.on_update}"
        )


AlterAction = Literal[
    "add_column", "modify_column", "rename_column", "drop_column",
    "add_index", "drop_index", "add_foreign_key", "drop_foreign_key",
    "add_primary_key", "drop_primary_key",
]
DESTRUCTIVE_ALTER_ACTIONS = frozenset(
    {"drop_column", "modify_column", "drop_index", "drop_foreign_key", "drop_primary_key"}
)


class AlterOperation(BaseModel):
    """One ALTER TABLE operation. Supply only the fields the action needs."""

    model_config = ConfigDict(extra="forbid")

    action: AlterAction
    column: ColumnDefinition | None = Field(None, description="For add_column / modify_column.")
    after: str | None = Field(None, description="add_column/modify_column: place after this column.")
    name: str | None = Field(
        None, description="drop_column / drop_index / drop_foreign_key: object name; "
        "rename_column: current column name."
    )
    new_name: str | None = Field(None, description="rename_column: new column name.")
    index: IndexDefinition | None = Field(None, description="For add_index.")
    foreign_key: ForeignKeyDefinition | None = Field(None, description="For add_foreign_key.")
    columns: list[str] | None = Field(None, description="For add_primary_key.")

    @model_validator(mode="after")
    def _check(self) -> "AlterOperation":
        needs = {
            "add_column": ("column",),
            "modify_column": ("column",),
            "rename_column": ("name", "new_name"),
            "drop_column": ("name",),
            "add_index": ("index",),
            "drop_index": ("name",),
            "add_foreign_key": ("foreign_key",),
            "drop_foreign_key": ("name",),
            "add_primary_key": ("columns",),
            "drop_primary_key": (),
        }[self.action]
        for field in needs:
            if getattr(self, field) in (None, []):
                raise ValueError(f"action '{self.action}' requires '{field}'")
        for field in ("name", "new_name", "after"):
            if getattr(self, field):
                validate_identifier(getattr(self, field), "identifier")
        for col in self.columns or []:
            validate_identifier(col, "column")
        return self

    def render(self, database: str) -> str:
        """Render this operation as an ALTER TABLE clause."""
        after = f" AFTER {quote_identifier(self.after, 'column')}" if self.after else ""
        match self.action:
            case "add_column":
                return f"ADD COLUMN {self.column.render()}{after}"  # type: ignore[union-attr]
            case "modify_column":
                return f"MODIFY COLUMN {self.column.render()}{after}"  # type: ignore[union-attr]
            case "rename_column":
                return (
                    f"RENAME COLUMN {quote_identifier(self.name, 'column')} "  # type: ignore[arg-type]
                    f"TO {quote_identifier(self.new_name, 'column')}"  # type: ignore[arg-type]
                )
            case "drop_column":
                return f"DROP COLUMN {quote_identifier(self.name, 'column')}"  # type: ignore[arg-type]
            case "add_index":
                return f"ADD {self.index.render()}"  # type: ignore[union-attr]
            case "drop_index":
                return f"DROP INDEX {quote_identifier(self.name, 'index')}"  # type: ignore[arg-type]
            case "add_foreign_key":
                return f"ADD {self.foreign_key.render(database)}"  # type: ignore[union-attr]
            case "drop_foreign_key":
                return f"DROP FOREIGN KEY {quote_identifier(self.name, 'constraint')}"  # type: ignore[arg-type]
            case "add_primary_key":
                cols = ", ".join(quote_identifier(c, "column") for c in self.columns or [])
                return f"ADD PRIMARY KEY ({cols})"
            case "drop_primary_key":
                return "DROP PRIMARY KEY"
        raise ToolExecutionError(ErrorCategory.VALIDATION, "Unknown alter action.")


class SqlStatement(BaseModel):
    """A parameterized SQL statement for execute_transaction."""

    model_config = ConfigDict(extra="forbid")

    sql: str = Field(..., min_length=1, description="SQL with %s placeholders.")
    params: list[Any] = Field(default_factory=list, description="Values bound to the %s placeholders.")


# ---------------------------------------------------------------------------
# WHERE clause builder
# ---------------------------------------------------------------------------


def build_where(
    conditions: list[Condition] | None, match: Literal["all", "any"] = "all"
) -> tuple[str, list[Any]]:
    """Build a parameterized WHERE clause from structured conditions."""
    if not conditions:
        return "", []
    clauses: list[str] = []
    params: list[Any] = []
    for cond in conditions:
        col = quote_identifier(cond.column, "column")
        if cond.op in ("IS NULL", "IS NOT NULL"):
            clauses.append(f"{col} {cond.op}")
        elif cond.op in ("IN", "NOT IN"):
            placeholders = ", ".join(["%s"] * len(cond.value))
            clauses.append(f"{col} {cond.op} ({placeholders})")
            params.extend(cond.value)
        elif cond.op == "BETWEEN":
            clauses.append(f"{col} BETWEEN %s AND %s")
            params.extend(cond.value)
        else:
            clauses.append(f"{col} {cond.op} %s")
            params.append(cond.value)
    joiner = " AND " if match == "all" else " OR "
    return " WHERE " + joiner.join(f"({c})" for c in clauses), params


def condition_columns(conditions: list[Condition] | None) -> list[str]:
    """Columns referenced by a list of conditions."""
    return [c.column for c in conditions or []]


# ---------------------------------------------------------------------------
# Raw SQL analysis (execute_query / execute_transaction)
# ---------------------------------------------------------------------------

READ_KEYWORDS = frozenset({"SELECT", "SHOW", "DESCRIBE", "DESC", "EXPLAIN", "WITH"})
DML_KEYWORDS = frozenset({"INSERT", "UPDATE", "DELETE", "REPLACE"})
_FORBIDDEN_PATTERNS = [
    (re.compile(r"\bINTO\s+(OUTFILE|DUMPFILE)\b", re.I), "File export is not allowed."),
    (re.compile(r"\bLOAD_FILE\s*\(", re.I), "Reading server files is not allowed."),
    (re.compile(r"\bLOAD\s+(DATA|XML)\b", re.I), "LOAD DATA is not allowed."),
    (re.compile(r"\b(SLEEP|BENCHMARK)\s*\(", re.I), "SLEEP/BENCHMARK are not allowed."),
    (re.compile(r"\bFOR\s+(UPDATE|SHARE)\b|\bLOCK\s+IN\s+SHARE\s+MODE\b", re.I),
     "Locking reads are not allowed."),
]


def strip_sql_literals(sql: str, keep_identifiers: bool = False) -> str:
    """Remove comments and blank out string/identifier literals.

    The result is used only for analysis (statement counting, keyword
    detection); it is never executed. Raises on unterminated literals and on
    MySQL executable comments (``/*! ... */``), which hide code from analysis.
    With ``keep_identifiers`` back-quoted identifiers are kept (unquoted) so
    that database qualifiers can be inspected.
    """
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "*":
            if sql.startswith("/*!", i) or sql.startswith("/*+", i):
                raise ToolExecutionError(
                    ErrorCategory.VALIDATION, "Executable comments (/*! */, /*+ */) are not allowed."
                )
            end = sql.find("*/", i + 2)
            if end == -1:
                raise ToolExecutionError(ErrorCategory.SQL_SYNTAX, "Unterminated comment.")
            out.append(" ")
            i = end + 2
        elif ch == "#" or (ch == "-" and nxt == "-" and (i + 2 >= n or sql[i + 2] in " \t\r\n")):
            end = sql.find("\n", i)
            out.append(" ")
            i = n if end == -1 else end + 1
        elif ch in ("'", '"', "`"):
            quote = ch
            j = i + 1
            while j < n:
                if sql[j] == "\\" and quote != "`":
                    j += 2
                    continue
                if sql[j] == quote:
                    if j + 1 < n and sql[j + 1] == quote:
                        j += 2
                        continue
                    break
                j += 1
            if j >= n:
                raise ToolExecutionError(ErrorCategory.SQL_SYNTAX, "Unterminated quoted string.")
            if quote != "`":
                out.append(" '' ")
            elif keep_identifiers:
                inner = sql[i + 1 : j].replace("``", "`")
                out.append(inner if IDENTIFIER_RE.fullmatch(inner) else "_invalid_identifier_")
            else:
                out.append(" `x` ")
            i = j + 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def analyze_sql(sql: str, max_length: int) -> tuple[str, str]:
    """Validate a raw SQL string and classify it.

    Returns ``(kind, keyword)`` where kind is ``read``, ``dml`` or ``other``.
    Rejects multiple statements, executable comments and dangerous constructs.
    """
    if not sql or not sql.strip():
        raise ToolExecutionError(ErrorCategory.MISSING_PARAMETER, "The 'sql' parameter is required.")
    if len(sql) > max_length:
        raise ToolExecutionError(
            ErrorCategory.VALIDATION, f"SQL is longer than the {max_length}-character limit."
        )
    stripped = strip_sql_literals(sql).strip()
    body = stripped.rstrip().rstrip(";").rstrip()
    if ";" in body:
        raise ToolExecutionError(
            ErrorCategory.VALIDATION,
            "Only one SQL statement is allowed per call (use execute_transaction for several).",
        )
    for pattern, message in _FORBIDDEN_PATTERNS:
        if pattern.search(body):
            raise ToolExecutionError(ErrorCategory.PERMISSION_DENIED, message)
    match = re.match(r"\(*\s*([A-Za-z]+)", body)
    if not match:
        raise ToolExecutionError(ErrorCategory.SQL_SYNTAX, "Could not determine the statement type.")
    keyword = match.group(1).upper()
    if keyword in READ_KEYWORDS:
        if keyword == "WITH" and re.search(r"\b(INSERT|UPDATE|DELETE|REPLACE)\b", body, re.I):
            return "dml", keyword
        return "read", keyword
    if keyword in DML_KEYWORDS:
        return "dml", keyword
    return "other", keyword


_QUALIFIER_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_$]*)\s*\.\s*(?=[A-Za-z_*])")
_SHOW_SCOPE_RE = re.compile(r"\b(?:FROM|IN)\s+([A-Za-z_][A-Za-z0-9_$]*)", re.I)


def referenced_qualifiers(sql: str) -> set[str]:
    """Return lower-cased names used as ``name.<something>`` qualifiers.

    These may be table aliases or database names; callers compare them with
    the server's database list to find cross-database references. For SHOW
    statements the ``FROM db`` / ``IN db`` targets are included as well.
    """
    text = strip_sql_literals(sql, keep_identifiers=True)
    names = {m.group(1).lower() for m in _QUALIFIER_RE.finditer(text)}
    if re.match(r"\s*SHOW\b", text, re.I):
        names.update(m.group(1).lower() for m in _SHOW_SCOPE_RE.finditer(text))
    return names


def count_placeholders(sql: str) -> int:
    """Count ``%s`` placeholders outside literals and comments."""
    return strip_sql_literals(sql).count("%s")
