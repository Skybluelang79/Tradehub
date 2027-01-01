import os
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

from app import config, db

SERVER_DIR = Path(__file__).resolve().parents[1]


def _alembic_cfg():
    cfg = Config(str(SERVER_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(SERVER_DIR / "alembic"))
    return cfg


def _cleanup_sqlite(path):
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(path) + suffix)
        if candidate.exists():
            candidate.unlink()


def test_alembic_upgrade_head_fresh_and_idempotent(tmp_path, monkeypatch):
    target = tmp_path / "fresh.db"
    monkeypatch.setattr(config, "DB_PATH", str(target))
    monkeypatch.setattr(config, "DATABASE_URL", "")
    monkeypatch.setattr(config, "DB_BACKEND", "sqlite")

    cfg = _alembic_cfg()
    command.upgrade(cfg, "head")
    command.upgrade(cfg, "head")

    raw = sqlite3.connect(str(target))
    versions = [r[0] for r in raw.execute("SELECT version_num FROM alembic_version").fetchall()]
    table_count = raw.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
    fts = raw.execute("SELECT 1 FROM sqlite_master WHERE name = 'item_fts'").fetchone()
    users_cols = [r[1] for r in raw.execute("PRAGMA table_info(users)").fetchall()]
    raw.close()

    assert versions == ["0001_initial"]
    assert table_count > 20
    assert fts is not None
    assert "store_slug" in users_cols and "two_factor_secret" in users_cols


def test_alembic_upgrade_on_preexisting_legacy_db(tmp_path, monkeypatch):
    target = tmp_path / "legacy.db"
    raw = sqlite3.connect(str(target))
    raw.executescript(
        """
        CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT, email TEXT UNIQUE, password TEXT, created_at TEXT);
        INSERT INTO users (id, name, email, password) VALUES ('legacy-1', 'Old User', 'old@example.com', 'x');
        """
    )
    raw.close()

    monkeypatch.setattr(config, "DB_PATH", str(target))
    monkeypatch.setattr(config, "DATABASE_URL", "")
    monkeypatch.setattr(config, "DB_BACKEND", "sqlite")

    command.upgrade(_alembic_cfg(), "head")

    raw = sqlite3.connect(str(target))
    versions = [r[0] for r in raw.execute("SELECT version_num FROM alembic_version").fetchall()]
    user = raw.execute("SELECT name FROM users WHERE id = 'legacy-1'").fetchone()
    has_col = [r[1] for r in raw.execute("PRAGMA table_info(users)").fetchall()]
    raw.close()
    assert versions == ["0001_initial"]
    assert user[0] == "Old User"
    assert "is_admin" in has_col


def test_session_scope_connection_identity_and_rollback():
    fallback_conn = db.connect()
    with db.session_scope() as scoped:
        assert scoped is not fallback_conn
        assert db.connect() is scoped
        with db.session_scope() as nested:
            assert nested is scoped

    with pytest.raises(RuntimeError):
        with db.session_scope():
            with db.transaction():
                db.run("CREATE TEMP TABLE session_rollback_probe (id INTEGER PRIMARY KEY)")
                db.run("INSERT INTO session_rollback_probe (id) VALUES (1)")
                raise RuntimeError("boom")

    with db.session_scope() as other:
        found = db.get(
            "SELECT name FROM sqlite_master WHERE name = 'session_rollback_probe'"
        )
        assert found is None
        assert other is not fallback_conn


def test_session_scope_uses_distinct_connections_across_threads():
    seen = []
    barrier = threading.Barrier(4)

    def worker():
        with db.session_scope():
            barrier.wait(timeout=5)
            conn = db.connect()
            pid = id(conn)
            row = db.get("SELECT 1 AS ok")
            seen.append((pid, row["ok"]))

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: worker(), range(4)))

    assert len(seen) == 4
    assert all(ok == 1 for _, ok in seen)
    assert len({conn_id for conn_id, _ in seen}) == 4


def test_transaction_commit_and_nested_semantics():
    tag = f"tx-test-{threading.get_ident()}-{os.getpid()}"
    with db.session_scope():
        with db.transaction():
            db.run("INSERT INTO platform_settings (key, value) VALUES (?, ?)", (tag, "outer"))
            with db.transaction():
                db.run("UPDATE platform_settings SET value = ? WHERE key = ?", ("inner", tag))
        row = db.get("SELECT value FROM platform_settings WHERE key = ?", (tag,))
        assert row["value"] == "inner"
        db.run("DELETE FROM platform_settings WHERE key = ?", (tag,))


def test_database_url_config_parsing_subprocess():
    code = (
        "from app import config; "
        "print(config.DB_BACKEND); print(config.alembic_database_url())"
    )
    env = dict(os.environ, DATABASE_URL="postgres://u:p@localhost:5432/th")
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(SERVER_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert lines[-2] == "postgres"
    assert lines[-1].startswith("postgresql+psycopg://u:p@localhost:5432/th")

    env_sqlite = dict(os.environ)
    env_sqlite.pop("DATABASE_URL", None)
    env_sqlite["DB_PATH"] = str(SERVER_DIR / "custom_dev.db")
    proc2 = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(SERVER_DIR),
        env=env_sqlite,
        capture_output=True,
        text=True,
        check=True,
    )
    lines2 = [line for line in proc2.stdout.splitlines() if line.strip()]
    assert lines2[-2] == "sqlite"
    assert lines2[-1].startswith("sqlite:///") and lines2[-1].endswith("custom_dev.db")
