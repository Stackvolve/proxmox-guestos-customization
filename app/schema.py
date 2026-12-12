"""SQLite-friendly schema helpers for additive Task and BatchRequest columns."""
from __future__ import annotations

from sqlalchemy import inspect, text

from app import db


_TASK_EXTRA_COLUMNS = (
    ('updated_at', 'DATETIME'),
    ('remote_id', 'VARCHAR(128)'),
    ('template_vmid', 'INTEGER'),
    ('hostname', 'VARCHAR(128)'),
    ('batch_id', 'VARCHAR(36)'),
    ('request_id', 'VARCHAR(64)'),
    ('change_ref', 'VARCHAR(128)'),
    ('callback_url', 'VARCHAR(2048)'),
    ('callback_status', 'VARCHAR(16)'),
    ('sequence_no', 'INTEGER'),
    ('submitter', 'VARCHAR(128)'),
    ('error_code', 'VARCHAR(64)'),
    ('error_details', 'TEXT'),
    ('options_json', 'TEXT'),
    ('event_log', 'TEXT'),
)

_BATCH_EXTRA_COLUMNS = (
    ('change_ref', 'VARCHAR(128)'),
)


def _add_missing_columns(insp, table, columns):
    existing = {col['name'] for col in insp.get_columns(table)}
    for name, col_type in columns:
        if name not in existing:
            db.session.execute(text(f'ALTER TABLE {table} ADD COLUMN {name} {col_type}'))


def ensure_task_schema():
    """Create missing tables and add new Task columns when upgrading in place."""
    db.create_all()
    bind = db.session.get_bind()
    if bind is None:
        return
    insp = inspect(bind)
    tables = set(insp.get_table_names())
    if 'task' not in tables:
        return
    _add_missing_columns(insp, 'task', _TASK_EXTRA_COLUMNS)
    if 'batch_request' in tables:
        _add_missing_columns(insp, 'batch_request', _BATCH_EXTRA_COLUMNS)
        db.session.execute(text('CREATE INDEX IF NOT EXISTS ix_batch_request_change_ref ON batch_request (change_ref)'))
    # SQLite additive indexes for high-volume task APIs.
    db.session.execute(text('CREATE INDEX IF NOT EXISTS ix_task_batch_id ON task (batch_id)'))
    db.session.execute(text('CREATE INDEX IF NOT EXISTS ix_task_request_id ON task (request_id)'))
    db.session.execute(text('CREATE INDEX IF NOT EXISTS ix_task_change_ref ON task (change_ref)'))
    db.session.execute(text('CREATE INDEX IF NOT EXISTS ix_task_status_timestamp ON task (status, timestamp)'))
    db.session.execute(text('CREATE INDEX IF NOT EXISTS ix_task_remote_timestamp ON task (remote_id, timestamp)'))
    db.session.commit()
