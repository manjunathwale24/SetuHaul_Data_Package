"""Database adapter supporting SQLite (local/tests) and Aurora Serverless v2 PostgreSQL."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any
from urllib.parse import quote_plus

try:
    import psycopg  # type: ignore
    from psycopg.rows import dict_row  # type: ignore

    DB_INTEGRITY_ERRORS: tuple[type[BaseException], ...] = (
        sqlite3.IntegrityError,
        psycopg.IntegrityError,
    )
    DB_OPERATIONAL_ERRORS: tuple[type[BaseException], ...] = (
        sqlite3.OperationalError,
        psycopg.OperationalError,
    )
except ImportError:  # local SQLite-only test environment
    psycopg = None  # type: ignore
    dict_row = None  # type: ignore
    DB_INTEGRITY_ERRORS = (sqlite3.IntegrityError,)
    DB_OPERATIONAL_ERRORS = (sqlite3.OperationalError,)

ROOT = Path(__file__).resolve().parents[1]
POSTGRES_SCHEMA_PATH = Path(__file__).with_name("postgres_schema.sql")
DEFAULT_SQLITE_SEED = ROOT / "setuhaul_schema_and_seed.sql"

_PRAGMA_TABLE_INFO = re.compile(r"^\s*PRAGMA\s+table_info\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)\s*;?\s*$", re.I)
_PRAGMA_FK = re.compile(r"^\s*PRAGMA\s+foreign_keys\s*=.*$", re.I)
_PRAGMA_FK_CHECK = re.compile(r"^\s*PRAGMA\s+foreign_key_check\s*;?\s*$", re.I)
_SQLITE_MASTER = re.compile(
    r"SELECT\s+1\s+FROM\s+sqlite_master\s+WHERE\s+type\s*=\s*'table'\s+AND\s+name\s*=\s*\?",
    re.I,
)
_INSERT_OR_IGNORE = re.compile(r"^\s*INSERT\s+OR\s+IGNORE\s+INTO\s+", re.I)
_INSERT_OR_REPLACE_ESC = re.compile(
    r"^\s*INSERT\s+OR\s+REPLACE\s+INTO\s+service_escalations\s+VALUES\s*\(", re.I
)
_INSERT_OR_REPLACE_HOLDS = re.compile(
    r"^\s*INSERT\s+OR\s+REPLACE\s+INTO\s+service_holds\b", re.I
)


def is_postgres_dsn(target: str | None) -> bool:
    return bool(target and target.startswith(("postgres://", "postgresql://", "dataapi://")))


def resolve_database_target(explicit: str | None = None) -> str:
    """Resolve DB target from CLI arg, DATABASE_URL, Aurora Data API, or Secrets Manager."""
    if explicit and explicit != ":memory:":
        return explicit
    env_url = os.environ.get("DATABASE_URL")
    if env_url:
        return env_url
    cluster_arn = os.environ.get("DB_CLUSTER_ARN")
    secret_arn = os.environ.get("DB_SECRET_ARN")
    if cluster_arn and secret_arn:
        return f"dataapi://{cluster_arn}"
    if secret_arn:
        import boto3  # type: ignore

        sm = boto3.client("secretsmanager", region_name=os.environ.get("AWS_REGION"))
        raw = json.loads(sm.get_secret_value(SecretId=secret_arn)["SecretString"])
        host = os.environ.get("DB_HOST") or raw["host"]
        port = int(os.environ.get("DB_PORT") or raw.get("port") or 5432)
        dbname = os.environ.get("DB_NAME") or raw.get("dbname") or "setuhaul"
        user = quote_plus(raw["username"])
        pw = quote_plus(raw["password"])
        return f"postgresql://{user}:{pw}@{host}:{port}/{dbname}?sslmode=require"
    return explicit or ":memory:"


def _split_sql_statements(script: str) -> list[str]:
    """Split SQL statements on ';' while preserving single-quoted strings and $$...$$ blocks."""
    stmts: list[str] = []
    buf: list[str] = []
    in_single = False
    in_dollar = False
    i = 0
    while i < len(script):
        if not in_single and script[i : i + 2] == "$$":
            in_dollar = not in_dollar
            buf.append("$$")
            i += 2
            continue
        ch = script[i]
        if ch == "'" and not in_dollar:
            if in_single and i + 1 < len(script) and script[i + 1] == "'":
                buf.append("''")
                i += 2
                continue
            in_single = not in_single
        if ch == ";" and not in_single and not in_dollar:
            s = "".join(buf).strip()
            if s:
                stmts.append(s)
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        stmts.append(tail)
    return stmts


def _replace_qmarks(sql: str, style: str = "percent") -> str:
    """Convert SQLite '?' placeholders to '%s' or ':pN' outside string literals."""
    out: list[str] = []
    in_single = False
    in_double = False
    p_idx = 0
    i = 0
    while i < len(sql):
        ch = sql[i]
        if ch == "'" and not in_double:
            if in_single and i + 1 < len(sql) and sql[i + 1] == "'":
                out.append("''")
                i += 2
                continue
            in_single = not in_single
            out.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            out.append(ch)
        elif ch == "?" and not in_single and not in_double:
            if style == "named":
                out.append(f":p{p_idx}")
                p_idx += 1
            else:
                out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def translate_sqlite_to_postgres(sql: str) -> tuple[str | None, str]:
    """Translate SetuHaul SQLite SQL idioms into PostgreSQL SQL.

    Returns (kind, translated_sql) where kind is None for normal SQL,
    'noop' for ignored PRAGMAs, or 'empty' for PRAGMA foreign_key_check.
    """
    stripped = sql.strip()
    if not stripped:
        return "noop", ""
    if _PRAGMA_FK.match(stripped):
        return "noop", ""
    if _PRAGMA_FK_CHECK.match(stripped):
        return "empty", ""
    if m := _PRAGMA_TABLE_INFO.match(stripped):
        tbl = m.group(1).lower()
        return None, (
            "SELECT column_name AS name FROM information_schema.columns "
            f"WHERE table_schema = 'public' AND table_name = '{tbl}'"
        )
    if stripped.upper() == "BEGIN IMMEDIATE":
        return None, "BEGIN"
    if _SQLITE_MASTER.search(stripped):
        return None, (
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name = %s"
        )

    out = stripped
    if _INSERT_OR_IGNORE.match(out):
        out = _INSERT_OR_IGNORE.sub("INSERT INTO ", out, count=1).rstrip(";") + " ON CONFLICT DO NOTHING"
    elif _INSERT_OR_REPLACE_ESC.match(out):
        out = _INSERT_OR_REPLACE_ESC.sub(
            "INSERT INTO service_escalations (case_id, shipment_id, created_min, record) VALUES (",
            out,
            count=1,
        ).rstrip(";") + (
            " ON CONFLICT (case_id) DO UPDATE SET "
            "shipment_id=EXCLUDED.shipment_id, created_min=EXCLUDED.created_min, record=EXCLUDED.record"
        )
    elif _INSERT_OR_REPLACE_HOLDS.match(out):
        out = re.sub(r"^\s*INSERT\s+OR\s+REPLACE\s+INTO\s+", "INSERT INTO ", out, count=1, flags=re.I)
        out = out.rstrip(";") + (
            " ON CONFLICT (group_key) DO UPDATE SET "
            "shipment_id=EXCLUDED.shipment_id, eta_min=EXCLUDED.eta_min, "
            "created_min=EXCLUDED.created_min, not_before=EXCLUDED.not_before, "
            "finish_by=EXCLUDED.finish_by, eta_id=EXCLUDED.eta_id"
        )

    out = out.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
    out = out.replace("INTEGER PRIMARY KEY", "BIGSERIAL PRIMARY KEY")
    out = _replace_qmarks(out)
    return None, out


class PgRow(dict):
    """Row supporting both dict key lookup (row['col']) and positional index (row[0])."""

    def __init__(self, mapping: dict[str, Any]):
        super().__init__(mapping)
        self._values = list(mapping.values())

    def __getitem__(self, key: str | int) -> Any:
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)


class _EmptyCursor:
    lastrowid = None
    rowcount = 0

    def fetchone(self) -> None:
        return None

    def fetchall(self) -> list[Any]:
        return []

    def __iter__(self):
        return iter(())


class PgCursorWrapper:
    def __init__(self, cursor: Any, lastrowid: int | None = None):
        self._cursor = cursor
        self.lastrowid = lastrowid

    @property
    def rowcount(self) -> int:
        return int(getattr(self._cursor, "rowcount", 0) or 0)

    def fetchone(self) -> PgRow | None:
        row = self._cursor.fetchone()
        return PgRow(row) if row is not None else None

    def fetchall(self) -> list[PgRow]:
        return [PgRow(r) for r in self._cursor.fetchall()]

    def __iter__(self):
        return (PgRow(r) for r in self._cursor)


class PostgresConnectionWrapper:
    """psycopg v3 wrapper matching the sqlite3.Connection subset used by SlotEngine/Service."""

    def __init__(self, dsn: str):
        if psycopg is None:
            raise RuntimeError("psycopg[binary]>=3.2 is required for PostgreSQL connections")
        self._conn = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)

    @property
    def in_transaction(self) -> bool:
        try:
            # psycopg.pq.TransactionStatus.IDLE == 0
            return self._conn.info.transaction_status != 0
        except Exception:
            return False

    def create_function(self, *args: Any, **kwargs: Any) -> None:
        # to_minutes() is installed natively in postgres_schema.sql
        return None

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> Any:
        kind, translated = translate_sqlite_to_postgres(sql)
        if kind in ("noop", "empty"):
            return _EmptyCursor()

        returning_id = False
        upper = translated.lstrip().upper()
        if upper.startswith("INSERT INTO ") and "RETURNING" not in upper:
            if "SERVICE_ETAS" in upper:
                translated = translated.rstrip(";") + " RETURNING eta_id"
                returning_id = True
            elif "SERVICE_AUDIT_LOG" in upper:
                translated = translated.rstrip(";") + " RETURNING audit_id"
                returning_id = True
            elif "SLOT_HOLDS" in upper:
                translated = translated.rstrip(";") + " RETURNING hold_id"
                returning_id = True

        cur = self._conn.execute(translated, params)
        last_id = None
        if returning_id:
            row = cur.fetchone()
            if row:
                last_id = next(iter(row.values()))
        return PgCursorWrapper(cur, lastrowid=last_id)

    def executescript(self, script: str) -> None:
        for stmt in _split_sql_statements(script):
            self.execute(stmt)

    def commit(self) -> None:
        if self.in_transaction:
            self._conn.commit()

    def rollback(self) -> None:
        if self.in_transaction:
            self._conn.rollback()

    def close(self) -> None:
        self._conn.close()


def _to_data_api_param(idx: int, value: Any) -> dict[str, Any]:
    name = f"p{idx}"
    if value is None:
        return {"name": name, "value": {"isNull": True}}
    if isinstance(value, bool):
        return {"name": name, "value": {"booleanValue": value}}
    if isinstance(value, int):
        return {"name": name, "value": {"longValue": value}}
    if isinstance(value, float):
        return {"name": name, "value": {"doubleValue": value}}
    return {"name": name, "value": {"stringValue": str(value)}}


def _from_data_api_field(field: dict[str, Any]) -> Any:
    if field.get("isNull"):
        return None
    for k in ("stringValue", "longValue", "doubleValue", "booleanValue", "blobValue"):
        if k in field:
            return field[k]
    return None


class _DataApiCursor:
    def __init__(self, rows: list[PgRow], rowcount: int, lastrowid: int | None = None):
        self._rows = rows
        self._idx = 0
        self.rowcount = rowcount
        self.lastrowid = lastrowid

    def fetchone(self) -> PgRow | None:
        if self._idx >= len(self._rows):
            return None
        r = self._rows[self._idx]
        self._idx += 1
        return r

    def fetchall(self) -> list[PgRow]:
        rest = self._rows[self._idx :]
        self._idx = len(self._rows)
        return rest

    def __iter__(self):
        return iter(self._rows[self._idx :])


class AuroraDataApiConnectionWrapper:
    """Aurora Serverless v2 Data API wrapper (no VPC/NAT needed for Lambda)."""

    def __init__(self, cluster_arn: str, secret_arn: str, database: str = "setuhaul", region: str | None = None):
        import boto3  # type: ignore

        self._rds = boto3.client("rds-data", region_name=region or os.environ.get("AWS_REGION"))
        self._cluster_arn = cluster_arn
        self._secret_arn = secret_arn
        self._database = database
        self._tx_id: str | None = None

    @property
    def in_transaction(self) -> bool:
        return self._tx_id is not None

    def create_function(self, *args: Any, **kwargs: Any) -> None:
        return None

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> Any:
        kind, translated = translate_sqlite_to_postgres(sql)
        if kind in ("noop", "empty"):
            return _EmptyCursor()

        upper = translated.lstrip().upper().rstrip(";")
        if upper == "BEGIN":
            if self._tx_id is None:
                self._tx_id = self._rds.begin_transaction(
                    resourceArn=self._cluster_arn,
                    secretArn=self._secret_arn,
                    database=self._database,
                )["transactionId"]
            return _EmptyCursor()
        if upper == "COMMIT":
            self.commit()
            return _EmptyCursor()
        if upper == "ROLLBACK":
            self.rollback()
            return _EmptyCursor()

        # Re-convert %s (from translate_sqlite_to_postgres) to :pN for RDS Data API
        idx = 0
        named_sql = []
        i = 0
        in_single = False
        while i < len(translated):
            ch = translated[i]
            if ch == "'":
                if in_single and i + 1 < len(translated) and translated[i + 1] == "'":
                    named_sql.append("''")
                    i += 2
                    continue
                in_single = not in_single
                named_sql.append(ch)
            elif not in_single and translated[i : i + 2] == "%s":
                named_sql.append(f":p{idx}")
                idx += 1
                i += 2
                continue
            else:
                named_sql.append(ch)
            i += 1
        final_sql = "".join(named_sql)

        returning_id = False
        if upper.startswith("INSERT INTO ") and "RETURNING" not in upper:
            if "SERVICE_ETAS" in upper:
                final_sql = final_sql.rstrip(";") + " RETURNING eta_id"
                returning_id = True
            elif "SERVICE_AUDIT_LOG" in upper:
                final_sql = final_sql.rstrip(";") + " RETURNING audit_id"
                returning_id = True
            elif "SLOT_HOLDS" in upper:
                final_sql = final_sql.rstrip(";") + " RETURNING hold_id"
                returning_id = True

        kwargs: dict[str, Any] = {
            "resourceArn": self._cluster_arn,
            "secretArn": self._secret_arn,
            "database": self._database,
            "sql": final_sql,
            "includeResultMetadata": True,
        }
        if params:
            kwargs["parameters"] = [_to_data_api_param(n, v) for n, v in enumerate(params)]
        if self._tx_id is not None:
            kwargs["transactionId"] = self._tx_id

        try:
            resp = self._rds.execute_statement(**kwargs)
        except Exception as exc:
            msg = str(exc)
            if any(tok in msg.lower() for tok in ("unique constraint", "duplicate key", "23505", "23503", "violates")):
                raise sqlite3.IntegrityError(msg) from exc
            raise sqlite3.OperationalError(msg) from exc

        cols = [c.get("label") or c.get("name") or f"c{n}" for n, c in enumerate(resp.get("columnMetadata") or [])]
        rows = [
            PgRow({cols[n]: _from_data_api_field(f) for n, f in enumerate(rec)})
            for rec in (resp.get("records") or [])
        ]
        last_id = None
        if returning_id and rows:
            last_id = next(iter(rows[0].values()))
        return _DataApiCursor(rows, int(resp.get("numberOfRecordsUpdated") or len(rows)), lastrowid=last_id)

    def executescript(self, script: str) -> None:
        for stmt in _split_sql_statements(script):
            self.execute(stmt)

    def commit(self) -> None:
        if self._tx_id is not None:
            self._rds.commit_transaction(
                resourceArn=self._cluster_arn,
                secretArn=self._secret_arn,
                transactionId=self._tx_id,
            )
            self._tx_id = None

    def rollback(self) -> None:
        if self._tx_id is not None:
            self._rds.rollback_transaction(
                resourceArn=self._cluster_arn,
                secretArn=self._secret_arn,
                transactionId=self._tx_id,
            )
            self._tx_id = None

    def close(self) -> None:
        self._tx_id = None


def _seed_insert_order() -> tuple[str, ...]:
    return (
        "facilities", "facility_rules", "facility_contacts",
        "carriers", "vehicle_types", "vehicles", "drivers",
        "docks", "dock_status_events", "appointment_slots",
        "shipments", "eta_updates", "appointments",
        "facility_checkins", "chat_threads", "chat_messages",
        "driver_exceptions", "operational_messages",
    )


def seed_postgres_if_empty(conn: PostgresConnectionWrapper | AuroraDataApiConnectionWrapper, seed_path: Path = DEFAULT_SQLITE_SEED) -> None:
    """Create PostgreSQL schema and seed operational rows idempotently."""
    conn.executescript(POSTGRES_SCHEMA_PATH.read_text(encoding="utf-8"))
    has_rows = conn.execute("SELECT 1 FROM shipments LIMIT 1").fetchone()
    if has_rows:
        return
    inserts_by_table: dict[str, list[str]] = {t: [] for t in _seed_insert_order()}
    for line in seed_path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s.upper().startswith("INSERT INTO "):
            continue
        m = re.match(r'^INSERT INTO\s+"?([A-Za-z_][A-Za-z0-9_]*)"?\s+', s, re.I)
        if m and m.group(1) in inserts_by_table:
            stmt = s.rstrip(";") + " ON CONFLICT DO NOTHING"
            inserts_by_table[m.group(1)].append(stmt)
    for tbl in _seed_insert_order():
        for stmt in inserts_by_table[tbl]:
            conn.execute(stmt)


def open_database(target: str = ":memory:") -> sqlite3.Connection | PostgresConnectionWrapper | AuroraDataApiConnectionWrapper:
    if target.startswith("dataapi://"):
        cluster_arn = target[len("dataapi://") :]
        return AuroraDataApiConnectionWrapper(
            cluster_arn=cluster_arn,
            secret_arn=os.environ["DB_SECRET_ARN"],
            database=os.environ.get("DB_NAME", "setuhaul"),
        )
    if is_postgres_dsn(target):
        return PostgresConnectionWrapper(target)
    conn = sqlite3.connect(target, isolation_level=None, check_same_thread=False, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn
