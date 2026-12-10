import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from . import config
from . import migrations

_conn = None
_lock = threading.RLock()
# Tracks nested transaction depth. When > 0 the connection has an explicit
# BEGIN in flight, so statement helpers must not auto-commit. The global lock is
# held for the whole outermost transaction, which (with a single SQLite
# connection) also serialises writers.
_tx_depth = 0


def connect():
    global _conn
    if _conn is None:
        Path(config.DB_PATH).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(config.DB_PATH, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        # Take full control of transaction boundaries so db.transaction() can
        # issue explicit BEGIN/COMMIT and the statement helpers never commit a
        # surrounding transaction by accident.
        conn.isolation_level = None
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        _conn = conn
        migrations.apply()
    return _conn


@contextmanager
def transaction(immediate=True):
    """Run a block atomically on the shared connection.

    Every db.run inside the block is deferred until the outermost block commits,
    so a read-modify-write sequence (e.g. balance check + debit) cannot be
    interleaved by another request. Raises roll everything back.
    """
    global _tx_depth
    with _lock:
        conn = connect()
        outermost = _tx_depth == 0
        if outermost:
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        _tx_depth += 1
        try:
            yield conn
        except BaseException:
            _tx_depth -= 1
            if outermost:
                conn.rollback()
            raise
        else:
            _tx_depth -= 1
            if outermost:
                conn.commit()


def get(sql, params=()):
    with _lock:
        row = connect().execute(sql, params).fetchone()
        return dict(row) if row else None


def all(sql, params=()):
    with _lock:
        rows = connect().execute(sql, params).fetchall()
        return [dict(row) for row in rows]


def run(sql, params=()):
    with _lock:
        conn = connect()
        cursor = conn.execute(sql, params)
        if _tx_depth == 0:
            conn.commit()
        return {"changes": cursor.rowcount, "lastInsertRowid": cursor.lastrowid}


def exec(sql, params=()):
    with _lock:
        conn = connect()
        if not params:
            conn.executescript(sql)
        else:
            conn.execute(sql, params)
        if _tx_depth == 0:
            conn.commit()


def script(sql):
    with _lock:
        conn = connect()
        conn.executescript(sql)
        if _tx_depth == 0:
            conn.commit()