import contextvars
import re
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from . import config

_lock = threading.RLock()
_init_lock = threading.Lock()
_local = threading.local()
_ctx_conn = contextvars.ContextVar("tradehub_db_conn", default=None)
_ctx_depth = contextvars.ContextVar("tradehub_db_depth", default=0)
_initialized_targets = set()
_initializing = threading.local()

_PG_INTERVAL_RE = re.compile(
    r"datetime\(\s*'now'\s*,\s*'([+-]\d+)\s+(seconds?|minutes?|hours?|days?|months?|years?)'\s*\)",
    re.IGNORECASE,
)
_QMARK_RE = re.compile(r"'(?:''|[^'])*'|\?")
_PRAGMA_TABLE_INFO_RE = re.compile(r"^\s*PRAGMA\s+table_info\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)\s*;?\s*$", re.IGNORECASE)


def dialect():
    return config.DB_BACKEND


class _PgCursor:
    def __init__(self, cur):
        self._cur = cur
        self.lastrowid = None

    @property
    def rowcount(self):
        return self._cur.rowcount

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()


class _PostgresConnection:
    """DBAPI-style adapter exposing sqlite3-like execute/commit/rollback on psycopg3."""

    def __init__(self, raw):
        self._raw = raw

    @property
    def in_transaction(self):
        return bool(self._raw.info.in_transaction)

    def execute(self, sql, params=()):
        pragma = _PRAGMA_TABLE_INFO_RE.match(sql or "")
        if pragma:
            table = pragma.group(1).replace("'", "''")
            sql = (
                "SELECT column_name AS name, data_type AS type FROM information_schema.columns "
                f"WHERE table_schema = current_schema() AND table_name = '{table}' ORDER BY ordinal_position"
            )
            params = ()
        else:
            sql, params = self._translate(sql, params)
        cur = self._raw.cursor()
        cur.execute(sql, tuple(params) if params else None)
        return _PgCursor(cur)

    @staticmethod
    def _translate(sql, params):
        def repl(match):
            token = match.group(0)
            return token if token.startswith("'") else "%s"

        text = _QMARK_RE.sub(repl, sql or "")
        text = re.sub(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", text, flags=re.IGNORECASE)
        text = _PG_INTERVAL_RE.sub(
            lambda m: f"(CURRENT_TIMESTAMP + INTERVAL '{m.group(1)} {m.group(2)}')",
            text,
            flags=re.IGNORECASE,
        )
        text = re.sub(r"datetime\(\s*'now'\s*\)", "CURRENT_TIMESTAMP", text, flags=re.IGNORECASE)
        if re.search(r"^\s*INSERT\s+INTO\b", text, re.IGNORECASE) and "on conflict" not in text.lower():
            text = text.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
        return text, params

    def commit(self):
        self._raw.commit()

    def rollback(self):
        self._raw.rollback()

    def close(self):
        self._raw.close()


def _open_connection():
    if config.DB_BACKEND == "postgres":
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise RuntimeError(
                "DATABASE_URL points to Postgres, but psycopg is not installed. "
                "Install psycopg[binary] (pip install 'psycopg[binary]')."
            ) from exc
        raw = psycopg.connect(config.DATABASE_URL, autocommit=True, row_factory=dict_row)
        return _PostgresConnection(raw)
    db_path = config.DB_PATH
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _split_script(sql):
    statements = []
    buf = ""
    for line in (sql or "").splitlines(True):
        buf += line
        if sqlite3.complete_statement(buf):
            statements.append(buf)
            buf = ""
    if buf.strip():
        statements.append(buf)
    return statements


def _run_script(conn, sql):
    for stmt in _split_script(sql):
        if stmt.strip().strip(";").strip():
            conn.execute(stmt)


def _target_key():
    if config.DB_BACKEND == "postgres":
        return "pg:" + config.DATABASE_URL
    return "sqlite:" + str(Path(config.DB_PATH).resolve())


def mark_initialized():
    _initialized_targets.add(_target_key())


@contextmanager
def initializing_schema():
    prev = getattr(_initializing, "active", False)
    _initializing.active = True
    try:
        yield
        mark_initialized()
    finally:
        _initializing.active = prev


def _ensure_initialized(conn):
    key = _target_key()
    if key in _initialized_targets or getattr(_initializing, "active", False):
        return
    with _init_lock:
        if key in _initialized_targets:
            return
        from . import migrations

        depth = _get_depth()
        _set_depth(max(1, depth))
        try:
            with initializing_schema():
                migrations.apply()
        finally:
            _set_depth(depth)


def connect():
    scoped = _ctx_conn.get()
    if scoped is not None:
        _ensure_initialized(scoped)
        return scoped
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = _open_connection()
        _local.conn = conn
    _ensure_initialized(conn)
    return conn


@contextmanager
def session_scope():
    """Bind a dedicated connection for the lifetime of a request or unit of work.

    Nested callers (routes, services, helpers) share this connection via contextvars,
    while concurrent requests and threads each get their own connection.
    """
    existing = _ctx_conn.get()
    if existing is not None:
        yield existing
        return
    conn = _open_connection()
    token_conn = _ctx_conn.set(conn)
    token_depth = _ctx_depth.set(0)
    try:
        _ensure_initialized(conn)
        yield conn
    except BaseException:
        if _get_depth() > 0:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        _ctx_conn.reset(token_conn)
        _ctx_depth.reset(token_depth)
        try:
            if config.DB_BACKEND == "sqlite" and getattr(conn, "in_transaction", False):
                conn.rollback()
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass


@contextmanager
def bind_connection(conn, *, in_transaction=True):
    """Temporarily route db helpers to an externally owned connection (e.g. Alembic)."""
    token_conn = _ctx_conn.set(conn)
    token_depth = _ctx_depth.set(1 if in_transaction else 0)
    try:
        yield conn
    finally:
        _ctx_conn.reset(token_conn)
        _ctx_depth.reset(token_depth)


def _get_depth():
    if _ctx_conn.get() is not None:
        return _ctx_depth.get()
    return getattr(_local, "depth", 0)


def _set_depth(value):
    if _ctx_conn.get() is not None:
        _ctx_depth.set(value)
    else:
        _local.depth = value


@contextmanager
def transaction(immediate=True):
    """Run a block atomically on the active connection.

    Nested blocks join the outer transaction. When called inside session_scope()
    (or an HTTP request via SessionScopeMiddleware) the connection belongs to that
    session; otherwise it uses the calling thread's connection.
    """
    with _lock:
        conn = connect()
        depth = _get_depth()
        outermost = depth == 0
        if outermost:
            conn.execute(("BEGIN IMMEDIATE" if immediate else "BEGIN") if config.DB_BACKEND == "sqlite" else "BEGIN")
        _set_depth(depth + 1)
        try:
            yield conn
        except BaseException:
            _set_depth(depth)
            if outermost:
                conn.rollback()
            raise
        else:
            _set_depth(depth)
            if outermost:
                conn.commit()


def _row_to_dict(cursor, row):
    if row is None:
        return None
    if isinstance(row, dict):
        return row
    if isinstance(row, sqlite3.Row):
        return dict(row)
    columns = [d[0] for d in (cursor.description or [])]
    return dict(zip(columns, row))


def get(sql, params=()):
    cursor = connect().execute(sql, params)
    return _row_to_dict(cursor, cursor.fetchone())


def all(sql, params=()):
    cursor = connect().execute(sql, params)
    return [_row_to_dict(cursor, row) for row in cursor.fetchall()]


def run(sql, params=()):
    conn = connect()
    cursor = conn.execute(sql, params)
    if _get_depth() == 0:
        conn.commit()
    return {"changes": cursor.rowcount, "lastInsertRowid": getattr(cursor, "lastrowid", None)}


def exec(sql, params=()):
    conn = connect()
    if not params:
        _run_script(conn, sql)
    else:
        conn.execute(sql, params)
    if _get_depth() == 0:
        conn.commit()


def script(sql):
    conn = connect()
    _run_script(conn, sql)
    if _get_depth() == 0:
        conn.commit()
