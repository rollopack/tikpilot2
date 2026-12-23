"""Backup file, schedule, and panel archive routes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, JSONResponse

from .. import configdiff, i18n, panelbackup, permissions, schedules, worker
from ..auth import Forbidden, client_ip, current_user, require
from ..config import settings
from ..database import execute, log_audit, query, query_one, utcnow
from .deps import form_bool, pager, render, resolve_lang

router = APIRouter()


@router.get("/backups")
async def backups_page(
    request: Request,
    q: str = "",
    device_id: str = "",
    kind: str = "",
    page: int = 1,
    user=Depends(require("backups.view")),
):
    """
    List backup files with search and filters.

    Search runs on the server rather than only on visible rows: backups can
    eventually number in the thousands, so filtering only the current page
    would give misleading results.
    """
    where: list[str] = ["1=1"]
    params: list[Any] = []

    # A backup contains a device configuration, so users should not see other
    # devices' files. Hide entries without a device_id from scoped users too,
    # since their owner can no longer be determined.
    scope_where, scope_params = permissions.scope_sql(user)
    if scope_where:
        where.append(
            "b.device_id IN (SELECT d.id FROM devices d WHERE 1=1%s)" % scope_where
        )
        params += scope_params

    if q:
        where.append("(b.device_name LIKE ? OR b.filename LIKE ?)")
        like = f"%{q.strip()}%"
        params += [like, like]
    if device_id:
        where.append("b.device_id = ?")
        params.append(device_id)
    if kind in ("binary", "export"):
        where.append("b.kind = ?")
        params.append(kind)

    condition = " AND ".join(where)
    found = query_one(
        f"SELECT COUNT(*) AS c, COALESCE(SUM(b.size),0) AS s FROM backups b WHERE {condition}",
        params,
    )
    # Count first, then fetch rows: clamp the requested page before querying
    # the database for its contents.
    pages = pager(request, found["c"] if found else 0, page)
    rows = query(
        f"SELECT b.* FROM backups b WHERE {condition} ORDER BY b.id DESC LIMIT ? OFFSET ?",
        params + [pages["per_page"], pages["offset"]],
    )
    total_where = "1=1"
    total_params: list[Any] = []
    if scope_where:
        total_where = "b.device_id IN (SELECT d.id FROM devices d WHERE 1=1%s)" % scope_where
        total_params = list(scope_params)
    total = query_one(
        f"SELECT COUNT(*) AS c, COALESCE(SUM(b.size),0) AS s FROM backups b WHERE {total_where}",
        total_params,
    )
    devices = query(
        "SELECT DISTINCT b.device_id AS id, b.device_name AS name FROM backups b "
        f"WHERE b.device_id IS NOT NULL AND {total_where} "
        "ORDER BY b.device_name COLLATE NOCASE",
        total_params,
    )

    return render(
        "backups.html",
        request,
        user,
        active="backups",
        backups=rows,
        pager=pages,
        devices=devices,
        found_count=found["c"] if found else 0,
        found_size=found["s"] if found else 0,
        total_count=total["c"] if total else 0,
        total_size=total["s"] if total else 0,
        filtered=bool(q or device_id or kind),
        f_q=q,
        f_device=device_id,
        f_kind=kind,
        rules=_rules(resolve_lang(request, user)),
        groups=query("SELECT id, name FROM groups ORDER BY name COLLATE NOCASE"),
        archives=panelbackup.listing() if permissions.has(user, "panel.backup") else [],
        panel_archive_jobs=(
            query(
                "SELECT j.id, j.status, i.result FROM jobs j "
                "LEFT JOIN job_items i ON i.job_id = j.id "
                "WHERE j.action = 'panel_archive' "
                "AND j.status IN ('pending', 'running') ORDER BY j.id"
            )
            if permissions.has(user, "panel.backup")
            else []
        ),
        weekdays=sorted(schedules.DAY_NAMES.items()),
        default_binary=settings.backup_default_binary,
        default_export=settings.backup_default_export,
        allow_sensitive=settings.backup_allow_sensitive,
    )


def _rules(lang: str = "en") -> list[dict[str, Any]]:
    """
    Return schedule rules with labels for the table.

    The language is needed here rather than in the template because a label
    combines several days (for example, "Mon, Wed, Fri"), and the full string
    cannot be stored in the translation catalog.
    """
    rows = query(
        "SELECT s.*, g.name AS group_name FROM backup_schedules s "
        "LEFT JOIN groups g ON g.id = s.group_id ORDER BY s.at_time, s.id"
    )
    result = []
    for row in rows:
        item = dict(row)
        item["days_label"] = schedules.describe_days(schedules.parse_days(row["days"]), lang)
        item["target_label"] = (
            row["group_name"] or "group deleted"
            if row["target"] == schedules.TARGET_GROUP
            else schedules.TARGET_LABELS.get(row["target"], row["target"])
        )
        result.append(item)
    return result


# ------------------------------------------------ configuration comparison
@router.get("/backups/{backup_id}/diff")
async def diff_page(request: Request, backup_id: int, other: int = 0,
                    view: str = "", user=Depends(require("backups.download"))):
    """
    Show configuration changes between two backups of a device.

    This requires the same permission as downloading: displaying a file's
    contents line by line has the same security impact as serving it whole.

    By default, compare against the previous backup for the same device; this
    answers the common question of what changed since the last run.
    """
    row = query_one("SELECT * FROM backups WHERE id = ?", (backup_id,))
    if row is None:
        return JSONResponse({"error": "File not found"}, status_code=404)
    if row["device_id"] and not permissions.can_touch(user, [row["device_id"]]):
        raise Forbidden()
    if row["kind"] != "export":
        return JSONResponse(
            {"error": "Only text exports can be compared"}, status_code=400)

    history = query(
        "SELECT id, filename, created_at FROM backups "
        "WHERE device_id = ? AND kind = 'export' ORDER BY id DESC",
        (row["device_id"],),
    )

    previous = None
    if other:
        previous = query_one(
            "SELECT * FROM backups WHERE id = ? AND device_id = ? AND kind = 'export'",
            (other, row["device_id"]),
        )
    if previous is None:
        previous = query_one(
            "SELECT * FROM backups WHERE device_id = ? AND kind = 'export' AND id < ? "
            "ORDER BY id DESC LIMIT 1",
            (row["device_id"], backup_id),
        )

    old_lines = configdiff.read_lines(previous["filename"]) if previous else []
    new_lines = configdiff.read_lines(row["filename"])

    # Use side-by-side columns by default, as in Winbox and GitHub. Keep the
    # unified view available for narrow screens and easier copying.
    side_by_side = view != "unified"
    result = (configdiff.compare_sides(old_lines, new_lines) if side_by_side
              else configdiff.compare(old_lines, new_lines))

    return render(
        "backup_diff.html",
        request,
        user,
        active="backups",
        current=row,
        previous=previous,
        history=history,
        result=result,
        side_by_side=side_by_side,
    )


# ---------------------------------------------------- content search
@router.get("/backups/search")
async def search_page(request: Request, q: str = "", device_id: str = "",
                      user=Depends(require("backups.download"))):
    """
    Search for a string within text exports.

    Search the latest export for each device rather than every historical
    version: users usually want to know where a setting exists now, while
    searching all history would return repeated results for each site.
    """
    scope_where, scope_params = permissions.scope_sql(user)

    latest = query(
        "SELECT b.device_id, b.device_name, b.filename, b.created_at "
        "FROM backups b "
        "JOIN (SELECT device_id, MAX(id) AS top FROM backups "
        "      WHERE kind = 'export' GROUP BY device_id) last "
        "  ON last.top = b.id "
        f"WHERE b.device_id IN (SELECT d.id FROM devices d WHERE 1=1{scope_where})"
        + (" AND b.device_id = ?" if device_id.isdigit() else ""),
        tuple(scope_params) + ((int(device_id),) if device_id.isdigit() else ()),
    )

    found = configdiff.search(q, [dict(r) for r in latest]) if q else []

    return render(
        "backup_search.html",
        request,
        user,
        active="backups",
        q=q,
        found=found,
        scanned=len(latest),
        total_matches=sum(item["count"] for item in found),
        devices=query(
            "SELECT DISTINCT b.device_id AS id, b.device_name AS name FROM backups b "
            "WHERE b.device_id IS NOT NULL AND b.kind = 'export' "
            "ORDER BY b.device_name COLLATE NOCASE"
        ),
        f_device=device_id,
    )


# -------------------------------------------------------------- scheduling
@router.post("/api/backup-schedules")
async def create_schedule(request: Request,
                          user=Depends(require("backups.schedule"))):
    """Create a backup schedule.

    Calculate its next run immediately so a rule without a scheduled time
    cannot remain silently idle.
    """
    payload = await request.json()

    target = str(payload.get("target") or schedules.TARGET_ALL)
    if target not in schedules.TARGET_LABELS:
        return JSONResponse({"error": "Unknown backup schedule target"}, status_code=400)
    if target == schedules.TARGET_PANEL and not permissions.has(user, "panel.backup"):
        raise Forbidden("You do not have permission to create panel archives")
    show_sensitive = str(payload.get("show_sensitive") or "").strip().lower() in {
        "1", "true", "yes", "on",
    }
    if (
        show_sensitive
        and target != schedules.TARGET_PANEL
        and not settings.backup_allow_sensitive
    ):
        return JSONResponse(
            {"error": i18n.translate_text(
                "Sensitive exports are disabled in panel settings",
                resolve_lang(request, user),
            )},
            status_code=400,
        )

    at_time = str(payload.get("at_time") or "").strip()
    if schedules.parse_time(at_time) is None:
        return JSONResponse({"error": "Enter a time in HH:MM format"}, status_code=400)

    do_binary = form_bool(payload.get("do_binary", True))
    do_export = form_bool(payload.get("do_export", True))
    if target != schedules.TARGET_PANEL and not do_binary and not do_export:
        return JSONResponse(
            {"error": i18n.translate_text(
                "Select at least one backup format",
                resolve_lang(request, user),
            )},
            status_code=400,
        )

    group_id = int(payload.get("group_id") or 0) or None
    if target == schedules.TARGET_GROUP and not group_id:
        return JSONResponse({"error": "Select a group"}, status_code=400)

    days = schedules.parse_days(payload.get("days"))
    include_device_backups = form_bool(payload.get("include_device_backups", True))
    raw_keep = payload.get("keep", 3)
    try:
        keep = int(raw_keep) if raw_keep is not None and str(raw_keep).strip() else 3
    except (TypeError, ValueError):
        return JSONResponse({"error": "Enter a valid copies-to-keep value"}, status_code=400)
    keep = max(1, min(999, keep))

    execute(
        "INSERT INTO backup_schedules (name, target, group_id, at_time, days, keep, "
        "do_binary, do_export, show_sensitive, include_device_backups, enabled, "
        "next_run_at, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,1,?,?)",
        (
            str(payload.get("name") or "").strip()[:100],
            target,
            group_id if target == schedules.TARGET_GROUP else None,
            at_time,
            schedules.dump_days(days),
            keep,
            do_binary,
            do_export,
            1 if show_sensitive else 0,
            include_device_backups,
            schedules.next_run(at_time, days),
            utcnow(),
        ),
    )
    log_audit(user["username"], "Backup rule created",
              schedules.TARGET_LABELS.get(target, target), at_time, client_ip(request))
    return {"ok": True}


@router.post("/api/backup-schedules/{rule_id}/toggle")
async def toggle_schedule(request: Request, rule_id: int,
                          user=Depends(require("backups.schedule"))):
    """Enable or disable a rule without deleting it."""
    row = query_one("SELECT * FROM backup_schedules WHERE id = ?", (rule_id,))
    if row is None:
        return JSONResponse({"error": "Rule not found"}, status_code=404)

    enabled = 0 if row["enabled"] else 1
    execute(
        "UPDATE backup_schedules SET enabled = ?, next_run_at = ? WHERE id = ?",
        (
            enabled,
            schedules.next_run(row["at_time"], schedules.parse_days(row["days"]))
            if enabled else None,
            rule_id,
        ),
    )
    log_audit(user["username"],
              "Backup rule enabled" if enabled else "Backup rule disabled",
              row["at_time"], ip=client_ip(request))
    return {"ok": True, "enabled": bool(enabled)}


@router.post("/api/backup-schedules/{rule_id}/run")
async def run_schedule_now(request: Request, rule_id: int,
                           user=Depends(require("backups.schedule"))):
    """
    Run a rule immediately.

    This lets an operator verify its behavior without waiting for its
    scheduled run.
    """
    row = query_one("SELECT * FROM backup_schedules WHERE id = ?", (rule_id,))
    if row is None:
        return JSONResponse({"error": "Rule not found"}, status_code=404)
    if row["target"] == schedules.TARGET_PANEL and not permissions.has(user, "panel.backup"):
        raise Forbidden("You do not have permission to create panel archives")

    worker._run_schedule(dict(row))
    log_audit(user["username"], "Backup rule run by hand",
              row["at_time"], ip=client_ip(request))
    result = query_one("SELECT last_result FROM backup_schedules WHERE id = ?", (rule_id,))
    return {"ok": True, "result": result["last_result"] if result else ""}


@router.post("/api/backup-schedules/{rule_id}/delete")
async def delete_schedule(request: Request, rule_id: int,
                          user=Depends(require("backups.schedule"))):
    """Delete a rule; backups it created remain on disk."""
    execute("DELETE FROM backup_schedules WHERE id = ?", (rule_id,))
    log_audit(user["username"], "Backup rule removed", str(rule_id), ip=client_ip(request))
    return {"ok": True}


# ----------------------------------------------------------- panel archive
@router.post("/api/panel-backup")
async def create_panel_backup(request: Request,
                              user=Depends(require("panel.backup"))):
    """
    Queue a panel archive build.

    Audit this action because the archive contains the encryption key and,
    therefore, recoverable router passwords. The log must show who created it
    and when.
    """
    payload = await request.json() if await request.body() else {}
    include = form_bool(payload.get("include_backups", True))
    try:
        job_id = worker.create_panel_archive_job(include, user["username"])
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    log_audit(
        user["username"],
        "Panel archive queued",
        str(job_id),
        "with device backups" if include else "without device backups",
        client_ip(request),
    )
    return JSONResponse({"ok": True, "job_id": job_id}, status_code=202)


@router.get("/api/panel-backup/jobs/{job_id}")
async def panel_backup_job(job_id: int, user=Depends(require("panel.backup"))):
    """Return progress for a panel-archive job to users with archive access."""
    job = query_one(
        "SELECT id, status, done, total FROM jobs "
        "WHERE id = ? AND action = 'panel_archive'",
        (job_id,),
    )
    item = query_one(
        "SELECT status, result FROM job_items WHERE job_id = ? ORDER BY id LIMIT 1",
        (job_id,),
    )
    if job is None or item is None:
        return JSONResponse({"error": "Panel archive job not found"}, status_code=404)

    result = item["result"] or ""
    response = {
        "job_id": job_id,
        "status": job["status"],
        "done": job["done"],
        "total": job["total"],
        "item_status": item["status"],
        "progress": result if job["status"] in ("pending", "running") else "",
        "result": result,
    }
    if item["status"] == "ok":
        response["archive_name"] = result
        path = panelbackup.resolve(result)
        response["size"] = path.stat().st_size if path else None
    return response


@router.get("/panel-backup/{name}")
async def download_panel_backup(request: Request, name: str,
                                user=Depends(require("panel.backup"))):
    """Serve a panel archive for download."""
    path = panelbackup.resolve(name)
    if path is None:
        return JSONResponse({"error": "Panel archive not found"}, status_code=404)

    log_audit(user["username"], "Panel archive downloaded", name, ip=client_ip(request))
    return FileResponse(path, filename=name, media_type="application/gzip")


@router.post("/api/panel-backup/{name}/delete")
async def delete_panel_backup(request: Request, name: str,
                              user=Depends(require("panel.backup"))):
    """Delete a panel archive from disk."""
    path = panelbackup.resolve(name)
    if path is None:
        return JSONResponse({"error": "Panel archive not found"}, status_code=404)

    path.unlink(missing_ok=True)
    log_audit(user["username"], "Panel archive deleted", name, ip=client_ip(request))
    return {"ok": True}


@router.get("/backups/{backup_id}/download")
async def download_backup(backup_id: int, user=Depends(require("backups.download"))):
    """Serve a backup file for download."""
    row = query_one("SELECT * FROM backups WHERE id = ?", (backup_id,))
    if row is None:
        return JSONResponse({"error": "File not found"}, status_code=404)

    if row["device_id"] and not permissions.can_touch(user, [row["device_id"]]):
        raise Forbidden()

    path = (settings.backup_dir / row["filename"]).resolve()
    # Prevent paths from escaping the backup directory.
    if not str(path).startswith(str(settings.backup_dir.resolve())) or not path.exists():
        return JSONResponse({"error": "The file is missing from disk"}, status_code=404)

    return FileResponse(path, filename=Path(row["filename"]).name, media_type="application/octet-stream")


@router.post("/api/backups/{backup_id}/delete")
async def delete_backup(request: Request, backup_id: int,
                        user=Depends(require("backups.delete"))):
    """Delete a backup file from the server."""
    row = query_one("SELECT * FROM backups WHERE id = ?", (backup_id,))
    if row is None:
        return JSONResponse({"error": "File not found"}, status_code=404)

    if row["device_id"] and not permissions.can_touch(user, [row["device_id"]]):
        raise Forbidden()

    path = (settings.backup_dir / row["filename"]).resolve()
    if str(path).startswith(str(settings.backup_dir.resolve())) and path.exists():
        path.unlink(missing_ok=True)
    execute("DELETE FROM backups WHERE id = ?", (backup_id,))
    log_audit(user["username"], "Backup deleted", row["filename"], ip=client_ip(request))
    return {"ok": True}


@router.post("/api/backups/bulk-delete")
async def bulk_delete_backups(request: Request,
                              user=Depends(require("backups.delete"))):
    """Delete the selected backup files from the server."""
    lang = resolve_lang(request, user)
    payload = await request.json()
    raw_ids = payload.get("backup_ids") if isinstance(payload, dict) else None
    if not isinstance(raw_ids, list) or not raw_ids:
        return JSONResponse(
            {"error": i18n.translate("No files selected", lang)},
            status_code=400,
        )
    if any(isinstance(value, bool) or not isinstance(value, int) or value <= 0
           for value in raw_ids):
        return JSONResponse(
            {"error": i18n.translate("Invalid file selection", lang)},
            status_code=400,
        )

    backup_ids = list(dict.fromkeys(raw_ids))
    placeholders = ",".join("?" for _ in backup_ids)
    rows = query(
        f"SELECT * FROM backups WHERE id IN ({placeholders})",
        backup_ids,
    )
    if len(rows) != len(backup_ids):
        return JSONResponse(
            {"error": i18n.translate("One or more files were not found", lang)},
            status_code=404,
        )

    # Check access to every selected item before deleting any of them, so a
    # foreign ID cannot cause a partial deletion of otherwise permitted files.
    if not permissions.sees_everything(user):
        if any(row["device_id"] is None for row in rows):
            raise Forbidden()
        device_ids = [row["device_id"] for row in rows]
        if not permissions.can_touch(user, device_ids):
            raise Forbidden()

    backup_root = settings.backup_dir.resolve()
    for row in rows:
        path = settings.backup_dir / row["filename"]
        try:
            path.resolve().relative_to(backup_root)
        except ValueError:
            # A corrupt record must not allow deleting a file outside the
            # backup directory.
            pass
        else:
            if path.is_file() or path.is_symlink():
                path.unlink(missing_ok=True)
        execute("DELETE FROM backups WHERE id = ?", (row["id"],))

    log_audit(
        user["username"],
        "Bulk backup deletion",
        f"{len(rows)} file" if len(rows) == 1 else f"{len(rows)} files",
        ip=client_ip(request),
    )
    return {"ok": True, "deleted": len(rows)}
