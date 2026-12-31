from __future__ import annotations

import sqlite3


def test_old_device_rows_migrate_space_validity_and_syslog_last_seen(tmp_path):
    from app import database

    db = tmp_path / "legacy-attention.db"
    with sqlite3.connect(db) as conn:
        conn.executescript(
            "CREATE TABLE devices ("
            "id INTEGER PRIMARY KEY, name TEXT, free_space INTEGER NOT NULL DEFAULT 0, "
            "total_space INTEGER NOT NULL DEFAULT 0);"
            "CREATE TABLE syslog ("
            "id INTEGER PRIMARY KEY, ts TEXT NOT NULL, device_id INTEGER);"
            "INSERT INTO devices (id, name, free_space, total_space) "
            "VALUES (1, 'known-space', 1024, 4096), (2, 'legacy-zero', 0, 4096);"
            "INSERT INTO syslog (ts, device_id) "
            "VALUES ('2026-12-20 10:30:00', 1);"
        )

    original_path = database.settings.db_path
    database._local.conn = None
    database.settings.db_path = db
    try:
        database._migrate()
        rows = database.query(
            "SELECT id, free_space_known, last_syslog_at FROM devices ORDER BY id"
        )
    finally:
        database.get_conn().close()
        database.settings.db_path = original_path
        database._local.conn = None

    assert rows[0]["free_space_known"] == 1
    assert rows[0]["last_syslog_at"] == "2026-12-20 10:30:00"
    assert rows[1]["free_space_known"] == 0
    assert rows[1]["last_syslog_at"] is None
