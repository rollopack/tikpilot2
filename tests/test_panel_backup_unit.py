"""Unit tests for panel backup retention and path validation."""


def _configure_panel_archive_paths(monkeypatch, tmp_path, panelbackup):
    """Keep panel-archive unit tests isolated from application data."""
    import sqlite3

    backup_dir = tmp_path / "backups"
    data_dir = tmp_path / "data"
    code_dir = tmp_path / "code"
    backup_dir.mkdir()
    data_dir.mkdir()
    code_dir.mkdir()

    monkeypatch.setattr(panelbackup.settings, "backup_dir", backup_dir)
    monkeypatch.setattr(panelbackup.settings, "data_dir", data_dir)
    monkeypatch.setattr(panelbackup.settings, "db_path", data_dir / "tikpilot.db")
    monkeypatch.setattr(panelbackup, "BASE_DIR", code_dir)
    monkeypatch.setattr(
        panelbackup,
        "snapshot_database",
        lambda target: sqlite3.connect(target).close(),
    )
    return backup_dir


def test_panel_archive_includes_backup_files_from_device_subfolders(
    monkeypatch, tmp_path,
):
    """Router backup paths are preserved recursively and counted in the manifest."""
    import json
    import tarfile

    from app import panelbackup

    backup_dir = _configure_panel_archive_paths(monkeypatch, tmp_path, panelbackup)
    files = {
        "root.backup": b"root backup",
        "12-office/router.backup": b"device backup",
        "12-office/monthly/router.rsc": b"nested export",
        "13-office/router.backup": b"another device backup",
    }
    for relative, contents in files.items():
        path = backup_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
    panel_archive = backup_dir / panelbackup.ARCHIVE_DIR_NAME / "old.tar.gz"
    panel_archive.parent.mkdir()
    panel_archive.write_bytes(b"not a device backup")

    archive_path = panelbackup.build(include_code=False)

    with tarfile.open(archive_path, "r:gz") as archive:
        names = archive.getnames()
        root = names[0].split("/")[0]
        for relative, expected in files.items():
            name = f"{root}/data/backups/{relative}"
            assert name in names
            assert archive.extractfile(name).read() == expected
        assert f"{root}/data/backups/panel/old.tar.gz" not in names
        manifest = json.load(archive.extractfile(f"{root}/manifest.json"))
    assert manifest["device_backups"] == len(files)


def test_panel_archive_fails_if_backup_directory_cannot_be_scanned(
    monkeypatch, tmp_path,
):
    """An unreadable device directory must not produce an incomplete archive."""
    import os
    import pytest

    from app import panelbackup

    backup_dir = _configure_panel_archive_paths(monkeypatch, tmp_path, panelbackup)
    device_dir = backup_dir / "12-office"
    device_dir.mkdir()
    (device_dir / "router.backup").write_bytes(b"synthetic backup")
    scan = os.scandir

    def fail_device_scan(path):
        if not isinstance(path, int) and os.fspath(path) == os.fspath(device_dir):
            raise PermissionError("cannot scan device backups")
        return scan(path)

    monkeypatch.setattr(os, "scandir", fail_device_scan)
    with pytest.raises(PermissionError, match="cannot scan device backups"):
        panelbackup.build(include_code=False)

    assert list((backup_dir / panelbackup.ARCHIVE_DIR_NAME).iterdir()) == []


def test_panel_archive_verification_rejects_corrupt_gzip_checksum(tmp_path):
    """Verifying all tar members also checks the gzip trailer."""
    import gzip
    import io
    import tarfile
    import pytest

    from app import panelbackup

    path = tmp_path / "corrupt.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        info = tarfile.TarInfo("test")
        info.size = 4
        archive.addfile(info, io.BytesIO(b"test"))
    data = bytearray(path.read_bytes())
    data[-8] ^= 0xff
    path.write_bytes(data)

    with pytest.raises(gzip.BadGzipFile):
        panelbackup._verify_archive(path)


def test_panel_archive_stays_private_and_hidden_until_verification(
    monkeypatch, tmp_path,
):
    """Only a verified archive is listed, and its temporary file is private."""
    import stat

    from app import panelbackup

    backup_dir = _configure_panel_archive_paths(monkeypatch, tmp_path, panelbackup)
    (backup_dir / "router.backup").write_bytes(b"synthetic backup")
    verify_archive = panelbackup._verify_archive

    def verify_before_publish(path):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert panelbackup.listing() == []
        verify_archive(path)

    monkeypatch.setattr(panelbackup, "_verify_archive", verify_before_publish)
    result = panelbackup.build(include_code=False)

    assert stat.S_IMODE(result.stat().st_mode) == 0o600
    assert [entry["name"] for entry in panelbackup.listing()] == [result.name]


def test_panel_archive_documents_environment_fernet_key_restore(
    monkeypatch, tmp_path,
):
    """The archive documents that environment secrets must be restored separately."""
    import tarfile

    from app import panelbackup

    _configure_panel_archive_paths(monkeypatch, tmp_path, panelbackup)
    key = panelbackup.settings.data_dir / "fernet.key"
    key.write_text("synthetic persisted key", encoding="utf-8")
    monkeypatch.setattr(panelbackup.settings, "fernet_key", "synthetic env key")

    archive_path = panelbackup.build(include_code=False)

    with tarfile.open(archive_path, "r:gz") as archive:
        root = archive.getnames()[0].split("/")[0]
        archived_key = archive.extractfile(f"{root}/data/fernet.key")
        archived_key_bytes = archived_key.read() if archived_key is not None else None
        readme = archive.extractfile(f"{root}/README.txt").read().decode("utf-8")

    assert archived_key_bytes == b"synthetic persisted key"
    assert "FERNET_KEY" in readme
    assert ".env" in readme
    assert "not included" in readme.lower()


def test_panel_archive_excludes_all_device_backup_files_when_disabled(
    monkeypatch, tmp_path,
):
    import json
    import tarfile

    from app import panelbackup

    backup_dir = _configure_panel_archive_paths(monkeypatch, tmp_path, panelbackup)
    device_dir = backup_dir / "12-office"
    device_dir.mkdir()
    (device_dir / "router.backup").write_bytes(b"synthetic backup")
    (backup_dir / "root.backup").write_bytes(b"synthetic backup")

    path = panelbackup.build(include_device_backups=False, include_code=False)

    with tarfile.open(path, "r:gz") as archive:
        names = archive.getnames()
        root = names[0].split("/")[0]
        assert not any("/data/backups/" in name for name in names)
        manifest = json.load(archive.extractfile(f"{root}/manifest.json"))
    assert manifest["device_backups"] == 0
    assert manifest["with_device_backups"] is False


def test_panel_archive_write_failure_does_not_publish_partial_archive(
    monkeypatch, tmp_path,
):
    """An interrupted archive write leaves neither a published file nor temp file."""
    import pytest

    from app import panelbackup

    backup_dir = _configure_panel_archive_paths(monkeypatch, tmp_path, panelbackup)
    (backup_dir / "router.backup").write_bytes(b"synthetic backup")
    original_add = panelbackup.tarfile.TarFile.add

    def fail_during_write(self, name, arcname=None, recursive=True, *, filter=None):
        if arcname and arcname.endswith("/README.txt"):
            raise OSError("simulated archive write failure")
        return original_add(
            self, name, arcname=arcname, recursive=recursive, filter=filter
        )

    monkeypatch.setattr(panelbackup.tarfile.TarFile, "add", fail_during_write)

    with pytest.raises(OSError, match="simulated archive write failure"):
        panelbackup.build(include_code=False)

    archive_root = backup_dir / panelbackup.ARCHIVE_DIR_NAME
    assert list(archive_root.glob("tikpilot-panel-*.tar.gz")) == []
    assert list(archive_root.iterdir()) == []


def test_panel_archive_verification_failure_does_not_publish_archive(
    monkeypatch, tmp_path,
):
    """A completed but unverifiable temporary archive is never published."""
    import pytest

    from app import panelbackup

    backup_dir = _configure_panel_archive_paths(monkeypatch, tmp_path, panelbackup)

    def fail_verification(path):
        raise OSError("simulated verification failure")

    monkeypatch.setattr(panelbackup, "_verify_archive", fail_verification)

    with pytest.raises(OSError, match="simulated verification failure"):
        panelbackup.build(include_code=False)

    archive_root = backup_dir / panelbackup.ARCHIVE_DIR_NAME
    assert list(archive_root.iterdir()) == []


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
