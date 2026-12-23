"""Unit tests for panel backup retention and path validation."""


def test_panel_archive_schedule_uses_its_rule_retention(monkeypatch):
    """A panel archive schedule prunes to its own saved limit."""
    from pathlib import Path

    from app import panelbackup, worker
    used_limits = []
    monkeypatch.setattr(
        panelbackup,
        "build",
        lambda include_device_backups=True: Path("scheduled-panel.tar.gz"),
    )
    monkeypatch.setattr(panelbackup, "prune", lambda keep: used_limits.append(keep) or 0)
    monkeypatch.setattr(worker, "_schedule_result", lambda *args: None)
    monkeypatch.setattr(worker, "log_audit", lambda *args: None)

    worker._run_schedule({
        "id": 987654,
        "target": "panel",
        "name": "panel retention compatibility",
        "keep": 5,
    })

    assert used_limits == [5]


def test_old_panel_archive_schedule_defaults_to_including_device_backups():
    """Existing schedules keep the current include-backups behavior after migration."""
    import sqlite3

    from app import database

    old = sqlite3.connect(":memory:")
    old.row_factory = sqlite3.Row
    old.executescript(
        "CREATE TABLE backup_schedules ("
        " id INTEGER PRIMARY KEY, target TEXT NOT NULL DEFAULT 'all');"
        "INSERT INTO backup_schedules (target) VALUES ('panel');"
    )

    for name, definition in database.MIGRATIONS["backup_schedules"]:
        existing = {
            row["name"] for row in old.execute("PRAGMA table_info(backup_schedules)")
        }
        if name not in existing:
            old.execute(f"ALTER TABLE backup_schedules ADD COLUMN {name} {definition}")

    row = old.execute(
        "SELECT include_device_backups FROM backup_schedules"
    ).fetchone()
    assert row["include_device_backups"] == 1


def test_panel_archive_resolve_rejects_paths_outside_archive_directory(
    monkeypatch, tmp_path,
):
    """A generated-looking archive name cannot resolve to a sibling directory."""
    from app import panelbackup

    archive_root = tmp_path / "panel-archives"
    outside = tmp_path / "panel-archives-outside"
    archive_root.mkdir()
    outside.mkdir()
    (outside / "outside.tar.gz").write_bytes(b"outside")
    monkeypatch.setattr(panelbackup, "archive_dir", lambda: archive_root)

    name = "tikpilot-panel-escape/../../panel-archives-outside/outside.tar.gz"
    assert panelbackup.resolve(name) is None


def test_old_backup_schedule_gets_sensitive_export_disabled():
    """Existing scheduled backups must not start exporting passwords after upgrade."""
    import sqlite3

    from app import database

    old = sqlite3.connect(":memory:")
    old.row_factory = sqlite3.Row
    old.executescript(
        "CREATE TABLE backup_schedules ("
        " id INTEGER PRIMARY KEY, name TEXT NOT NULL DEFAULT '',"
        " do_binary INTEGER NOT NULL DEFAULT 1, do_export INTEGER NOT NULL DEFAULT 1);"
        "INSERT INTO backup_schedules (name) VALUES ('старое правило');"
    )

    for name, definition in database.MIGRATIONS["backup_schedules"]:
        existing = {row["name"] for row in old.execute("PRAGMA table_info(backup_schedules)")}
        if name not in existing:
            old.execute(f"ALTER TABLE backup_schedules ADD COLUMN {name} {definition}")

    row = old.execute("SELECT show_sensitive FROM backup_schedules").fetchone()
    assert row["show_sensitive"] == 0
