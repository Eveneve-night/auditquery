"""Scenario-agnostic read-only SQL data store with C-level SQLite safety gate.

Supports:
- Opening any existing SQLite file in strict read-only mode (``mode=ro``).
- Auto-loading a folder of CSV files into an in-memory SQLite database with
  automatic numeric/text type inference so users can drop CSVs and query them.
- Safe multi-table ``SELECT`` / ``JOIN`` / ``GROUP BY`` / ``WITH`` (CTE) while
  blocking writes, DDL, PRAGMA, ATTACH, comments, multi-statements, and
  non-whitelisted SQL functions via SQLite's C-level ``set_authorizer``.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Sequence


class SqlSafetyError(ValueError):
    """Raised when candidate SQL violates read-only or structural safety rules."""


@dataclass(frozen=True)
class SqlQueryResult:
    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]
    executed_sql: str
    tables_read: tuple[str, ...]
    truncated: bool


# SQLite authorizer action codes (from sqlite3.h).
_WRITE_AND_DDL = {
    1, 2, 3, 4, 5, 6, 7, 8,          # CREATE_*
    9,                                # DELETE
    10, 11, 12, 13, 14, 15, 16, 17,   # DROP_*
    18,                               # INSERT
    23,                               # UPDATE
    26, 27, 28, 29, 30,               # ALTER/REINDEX/ANALYZE/VTABLE
    32,                               # SAVEPOINT
}
_SQLITE_PRAGMA = 19
_SQLITE_READ = 20
_SQLITE_ATTACH = 24
_SQLITE_DETACH = 25
_SQLITE_FUNCTION = 31
_SQLITE_OK = 0
_SQLITE_DENY = 1

ALLOWED_SQL_FUNCTIONS = frozenset({
    "COUNT", "SUM", "AVG", "MIN", "MAX", "TOTAL",
    "ROUND", "ABS", "COALESCE", "IFNULL", "NULLIF",
    "LOWER", "UPPER", "LENGTH", "TRIM", "LTRIM", "RTRIM", "SUBSTR", "SUBSTRING",
    "REPLACE", "INSTR", "GROUP_CONCAT",
    "DATE", "TIME", "DATETIME", "STRFTIME", "JULIANDAY",
    "TYPEOF", "PRINTF", "LIKE",
})

_QUOTED = re.compile(
    r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|`(?:``|[^`])*`|\[(?:\]\]|[^\]])*\]"
)
_SEMICOLON = re.compile(r";")
_COMMENT = re.compile(r"--|/\*|\*/")
_SELECT_OR_WITH = re.compile(r"^\s*(?:SELECT|WITH)\b", re.IGNORECASE)
_WRITE_KW = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|TRUNCATE|ATTACH|DETACH|PRAGMA|VACUUM|REINDEX)\b",
    re.IGNORECASE,
)
_LIMIT_TAIL = re.compile(r"\bLIMIT\s+(\d+)(?:\s+OFFSET\s+\d+)?\s*$", re.IGNORECASE)
_SAFE_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _mask_quoted(sql: str) -> str:
    return _QUOTED.sub(lambda m: " " * len(m.group(0)), sql)


def _infer_sqlite_type(values: list[str]) -> str:
    non_empty = [v.strip() for v in values if v is not None and v.strip() != ""]
    if not non_empty:
        return "TEXT"
    is_int = True
    is_float = True
    for v in non_empty:
        if is_int:
            try:
                int(v)
            except ValueError:
                is_int = False
        if is_float:
            try:
                float(v)
            except ValueError:
                is_float = False
        if not is_int and not is_float:
            return "TEXT"
    return "INTEGER" if is_int else "REAL"


def _coerce_value(raw: str, col_type: str) -> Any:
    if raw is None or raw.strip() == "":
        return None
    val = raw.strip()
    if col_type == "INTEGER":
        return int(val)
    if col_type == "REAL":
        return float(val)
    return raw


class ReadonlyDataStore:
    """Scenario-agnostic read-only SQLite/CSV data store."""

    def __init__(
        self,
        *,
        db_path: Path | None = None,
        connection: sqlite3.Connection | None = None,
        allowed_tables: Sequence[str] | None = None,
        default_max_rows: int = 200,
        default_timeout_ms: int = 2000,
    ) -> None:
        if (db_path is None) == (connection is None):
            raise ValueError("Provide exactly one of db_path or connection")
        self._db_path = Path(db_path).resolve() if db_path is not None else None
        self._shared_conn = connection
        self._allowed_tables = frozenset(allowed_tables) if allowed_tables else None
        self.default_max_rows = default_max_rows
        self.default_timeout_ms = default_timeout_ms

    @classmethod
    def from_sqlite(
        cls,
        db_path: str | Path,
        *,
        allowed_tables: Sequence[str] | None = None,
    ) -> "ReadonlyDataStore":
        path = Path(db_path).resolve()
        if not path.is_file():
            raise FileNotFoundError(f"SQLite file not found: {path}")
        return cls(db_path=path, allowed_tables=allowed_tables)

    @classmethod
    def from_csv_dir(cls, directory: str | Path) -> "ReadonlyDataStore":
        """Load every ``*.csv`` file in ``directory`` into a read-only SQLite DB."""
        folder = Path(directory).resolve()
        if not folder.is_dir():
            raise FileNotFoundError(f"CSV directory not found: {folder}")
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        csv_files = sorted(folder.glob("*.csv"))
        if not csv_files:
            raise FileNotFoundError(f"No CSV files found in {folder}")
        loaded_tables: list[str] = []
        for csv_path in csv_files:
            table_name = re.sub(r"[^A-Za-z0-9_]", "_", csv_path.stem)
            if not table_name or table_name[0].isdigit():
                table_name = "t_" + table_name
            with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
                reader = csv.reader(handle)
                rows = list(reader)
            if not rows:
                continue
            headers = [re.sub(r"[^A-Za-z0-9_]", "_", h.strip()) or f"col_{i}" for i, h in enumerate(rows[0])]
            data_rows = rows[1:]
            col_types = [
                _infer_sqlite_type([r[i] for r in data_rows if i < len(r)])
                for i in range(len(headers))
            ]
            col_defs = ", ".join(f'"{h}" {t}' for h, t in zip(headers, col_types))
            conn.execute(f'CREATE TABLE "{table_name}" ({col_defs})')
            if data_rows:
                placeholders = ", ".join("?" for _ in headers)
                coerced = [
                    tuple(
                        _coerce_value(r[i] if i < len(r) else "", col_types[i])
                        for i in range(len(headers))
                    )
                    for r in data_rows
                ]
                conn.executemany(f'INSERT INTO "{table_name}" VALUES ({placeholders})', coerced)
            loaded_tables.append(table_name)
        conn.commit()
        conn.execute("PRAGMA query_only = ON")
        return cls(connection=conn, allowed_tables=loaded_tables)

    def _acquire_connection(self) -> tuple[sqlite3.Connection, bool]:
        if self._shared_conn is not None:
            return self._shared_conn, False
        assert self._db_path is not None
        conn = sqlite3.connect(f"file:{self._db_path.as_posix()}?mode=ro", uri=True)
        conn.execute("PRAGMA query_only = ON")
        return conn, True

    def list_tables(self) -> list[str]:
        conn, should_close = self._acquire_connection()
        try:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view') "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
            tables = [r[0] for r in rows]
            if self._allowed_tables is not None:
                tables = [t for t in tables if t in self._allowed_tables]
            return tables
        finally:
            if should_close:
                conn.close()

    def inspect_schema(self, table: str | None = None, *, sample_rows: int = 3) -> dict[str, Any]:
        """Dynamically introspect tables, columns, row counts and sample rows."""
        tables = self.list_tables()
        if table is not None:
            if table not in tables:
                raise SqlSafetyError(f"Unknown or unauthorized table: {table}")
            tables = [table]
        conn, should_close = self._acquire_connection()
        try:
            result: dict[str, Any] = {}
            for tbl in tables:
                if not _SAFE_IDENT.fullmatch(tbl):
                    continue
                cols = conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()
                count = int(conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0])
                samples = conn.execute(f'SELECT * FROM "{tbl}" LIMIT ?', (sample_rows,)).fetchall()
                col_names = [c[1] for c in cols]
                result[tbl] = {
                    "row_count": count,
                    "columns": [
                        {"name": c[1], "type": c[2] or "TEXT", "pk": bool(c[5])}
                        for c in cols
                    ],
                    "sample_rows": [dict(zip(col_names, s)) for s in samples],
                }
            return result
        finally:
            if should_close:
                conn.close()

    def _validate_and_normalize_sql(self, sql: str, max_rows: int) -> str:
        if not isinstance(sql, str) or not sql.strip():
            raise SqlSafetyError("SQL must be a non-empty string")
        cleaned = sql.strip().rstrip(";").strip()
        masked = _mask_quoted(cleaned)
        if _SEMICOLON.search(masked):
            raise SqlSafetyError("Multi-statement SQL is not allowed")
        if _COMMENT.search(masked):
            raise SqlSafetyError("SQL comments are not allowed")
        if not _SELECT_OR_WITH.match(masked):
            raise SqlSafetyError("Only SELECT / WITH read-only queries are allowed")
        if _WRITE_KW.search(masked):
            raise SqlSafetyError("Write, DDL, PRAGMA, or ATTACH keywords are not allowed")

        limit_match = _LIMIT_TAIL.search(masked)
        if limit_match:
            requested = int(limit_match.group(1))
            if requested > max_rows:
                raise SqlSafetyError(f"LIMIT {requested} exceeds max_rows ({max_rows})")
            return cleaned
        return f"{cleaned} LIMIT {max_rows + 1}"

    def execute_readonly(
        self,
        sql: str,
        params: Sequence[Any] = (),
        *,
        max_rows: int | None = None,
        timeout_ms: int | None = None,
    ) -> SqlQueryResult:
        """Validate SQL structurally + via SQLite C authorizer, then execute read-only."""
        limit = max_rows if max_rows is not None else self.default_max_rows
        budget_ms = timeout_ms if timeout_ms is not None else self.default_timeout_ms
        exec_sql = self._validate_and_normalize_sql(sql, limit)
        has_explicit_limit = bool(_LIMIT_TAIL.search(_mask_quoted(sql.strip().rstrip(";").strip())))

        conn, should_close = self._acquire_connection()
        tables_read: set[str] = set()
        denied_reason: list[str] = []

        def authorizer(action: int, arg1: str | None, arg2: str | None, _db: str | None, _trig: str | None) -> int:
            if action in _WRITE_AND_DDL:
                denied_reason.append("Write or DDL operation blocked")
                return _SQLITE_DENY
            if action in (_SQLITE_ATTACH, _SQLITE_DETACH, _SQLITE_PRAGMA):
                denied_reason.append("PRAGMA/ATTACH/DETACH blocked")
                return _SQLITE_DENY
            if action == _SQLITE_FUNCTION:
                fn = str(arg2 or "").upper()
                if fn not in ALLOWED_SQL_FUNCTIONS:
                    denied_reason.append(f"Disallowed SQL function: {fn}")
                    return _SQLITE_DENY
            if action == _SQLITE_READ and arg1:
                tbl = str(arg1)
                if tbl.startswith("sqlite_"):
                    denied_reason.append(f"System table access blocked: {tbl}")
                    return _SQLITE_DENY
                if self._allowed_tables is not None and tbl not in self._allowed_tables:
                    denied_reason.append(f"Unauthorized table: {tbl}")
                    return _SQLITE_DENY
                tables_read.add(tbl)
            return _SQLITE_OK

        deadline = time.monotonic() + (budget_ms / 1000.0)

        def progress() -> int:
            return 1 if time.monotonic() > deadline else 0

        try:
            conn.set_authorizer(authorizer)
            conn.set_progress_handler(progress, 1000)
            cursor = conn.execute(exec_sql, tuple(params))
            columns = tuple(desc[0] for desc in (cursor.description or ()))
            fetched = cursor.fetchall()
            truncated = False
            if not has_explicit_limit and len(fetched) > limit:
                fetched = fetched[:limit]
                truncated = True
            return SqlQueryResult(
                columns=columns,
                rows=tuple(tuple(r) for r in fetched),
                executed_sql=sql.strip().rstrip(";").strip(),
                tables_read=tuple(sorted(tables_read)),
                truncated=truncated,
            )
        except sqlite3.DatabaseError as exc:
            if denied_reason:
                raise SqlSafetyError(denied_reason[0]) from None
            if "interrupted" in str(exc).lower():
                raise SqlSafetyError(f"Query timed out after {budget_ms}ms") from None
            raise SqlSafetyError(f"SQL execution error: {exc}") from None
        finally:
            conn.set_authorizer(None)
            conn.set_progress_handler(None, 0)
            if should_close:
                conn.close()
