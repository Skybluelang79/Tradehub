"""Baseline TradeHub schema (wraps schema.sql and incremental column/index migrations).

Idempotent by design: running `alembic upgrade head` on a database previously
initialised by app.migrations.apply() applies no-ops for existing objects and
stamps alembic_version to this baseline revision.
"""
import sqlite3
from typing import Sequence, Union

from alembic import op

from app import db, migrations

revision: str = "0001_initial"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    raw = getattr(bind.connection, "driver_connection", None) or bind.connection
    if isinstance(raw, sqlite3.Connection):
        raw.row_factory = sqlite3.Row
    target = db._PostgresConnection(raw) if bind.dialect.name == "postgresql" else raw
    with db.initializing_schema():
        with db.bind_connection(target, in_transaction=True):
            migrations.apply()


def downgrade() -> None:
    raise NotImplementedError(
        "Downgrading the baseline schema is not supported; restore from a database backup."
    )
