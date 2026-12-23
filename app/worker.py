"""Background executor for bulk jobs.

The queue is intentionally simple and does not need Redis or Celery:

  * jobs and their items are stored in SQLite (jobs and job_items tables);
  * one dispatcher thread checks for pending jobs every second;
  * job items are distributed across a ThreadPoolExecutor (MAX_WORKERS);
  * progress is stored in the database and polled by the interface through HTMX.

Jobs survive page reloads, are visible to all administrators, and do not depend
on the lifetime of the HTTP request that created them.
"""

from __future__ import annotations

import json
import logging
import threading
import time  # noqa: F401 - used for pauses between batches
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from . import monitor, schedules, sessions
from .actions import get_action
from .backup_retention import prune_backups
from .config import settings
from .database import (
    cleanup_old_jobs,
    execute,
    execute_changes,
    execute_many,
    get_conn,
    log_audit,
    query,
    query_one,
    save_device_info,
    save_device_update,
    utcnow,
    write_lock,
)
from .mikrotik import DeviceError, MikroTik

log = logging.getLogger("tikpilot.worker")


class _PanelArchiveCancelled(Exception):
    """Internal signal used to stop an archive build between stages."""


# Wake the dispatcher as soon as a new job is queued.
_wakeup = threading.Event()
_stop = threading.Event()
_threads: list[threading.Thread] = []


# --------------------------------------------------------------- worker API
def notify() -> None:
    """Wake the dispatcher as soon as a job is queued."""
    _wakeup.set()


def start() -> None:
    """Start background threads during FastAPI startup."""
    if _threads:
        return
    _stop.clear()
    dispatcher = threading.Thread(target=_dispatch_loop, name="job-dispatcher", daemon=True)
    dispatcher.start()
    _threads.append(dispatcher)
    housekeeper = threading.Thread(target=_housekeeping_loop, name="housekeeper", daemon=True)
    housekeeper.start()
    _threads.append(housekeeper)
    planner = threading.Thread(target=_schedule_loop, name="backup-schedules", daemon=True)
    planner.start()
    _threads.append(planner)
    guard = threading.Thread(target=_rollback_loop, name="rollback-guard", daemon=True)
    guard.start()
    _threads.append(guard)
    watcher = threading.Thread(target=_alerts_loop, name="alerts", daemon=True)
    watcher.start()
    _threads.append(watcher)
    log.info("Background worker started (threads: %s)", settings.max_workers)


def stop() -> None:
    """Stop background threads during application shutdown."""
    _stop.set()
    _wakeup.set()
    for thread in _threads:
        thread.join(timeout=3)
    _threads.clear()


# ------------------------------------------------------------ job creation
def create_job(
    action_name: str,
    device_ids: list[int],
    params: dict[str, Any],
    username: str,
    scheduled_at: str | None = None,
    schedule_id: int | None = None,
) -> int:
    """
    Queue a bulk job.

    Return the job ID. Execution starts in the background.
    """
    action = get_action(action_name)
    if not device_ids:
        raise ValueError("No device was selected")

    placeholders = ",".join("?" * len(device_ids))
    devices = query(
        f"SELECT id, name, host FROM devices WHERE id IN ({placeholders}) AND enabled = 1 "
        "ORDER BY name COLLATE NOCASE",
        device_ids,
    )
    if not devices:
        raise ValueError("The selected devices were not found or are disabled")

    conn = get_conn()
    with write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            job_id = execute(
                "INSERT INTO jobs (action, action_label, params_json, username, status, total, "
                "scheduled_at, schedule_id, created_at) VALUES (?,?,?,?,'pending',?,?,?,?)",
                (
                    action.name,
                    action.label,
                    json.dumps(params, ensure_ascii=False),
                    username,
                    len(devices),
                    scheduled_at,
                    schedule_id,
                    utcnow(),
                ),
            )
            # Keep the job invisible until every device item has been inserted.
            execute_many(
                "INSERT INTO job_items (job_id, device_id, device_name, device_host, status) "
                "VALUES (?,?,?,?, 'pending')",
                [(job_id, d["id"], d["name"], d["host"]) for d in devices],
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    notify()
    return job_id


def create_panel_archive_job(include_device_backups: bool, username: str) -> int:
    """Queue one panel-archive task for the background dispatcher."""
    conn = get_conn()
    with write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            active = conn.execute(
                "SELECT id FROM jobs WHERE action = 'panel_archive' "
                "AND status IN ('pending', 'running') LIMIT 1"
            ).fetchone()
            if active:
                raise ValueError("A panel archive is already being built")

            job_id = execute(
                "INSERT INTO jobs (action, action_label, params_json, username, "
                "status, total, created_at) VALUES (?, ?, ?, ?, 'pending', 1, ?)",
                (
                    "panel_archive",
                    "Build panel archive",
                    json.dumps(
                        {"include_device_backups": include_device_backups},
                        ensure_ascii=False,
                    ),
                    username,
                    utcnow(),
                ),
            )
            execute(
                "INSERT INTO job_items (job_id, device_name, status, result) "
                "VALUES (?, ?, 'pending', ?)",
                (job_id, "Panel archive", "Queued"),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    notify()
    return job_id


def cancel_job(job_id: int) -> None:
    """
    Cancel a job.

    A running job is marked for cancellation. Devices already being processed
    finish their current operation; interrupting them mid-operation is riskier.
    Remaining devices are skipped.

    A job that has not started is closed immediately. Previously it was only
    marked for cancellation and stayed queued until its scheduled time.

    The `status='pending'` condition is part of the update to avoid a race:
    the dispatcher may start the job between a separate check and update.
    The database handles that atomically.
    """
    execute(
        "UPDATE jobs SET cancel_flag = 1 WHERE id = ? AND status IN ('pending','running')",
        (job_id,),
    )

    closed = execute_changes(
        "UPDATE jobs SET status='cancelled', finished_at=? WHERE id=? AND status='pending'",
        (utcnow(), job_id),
    )
    if closed:
        # No devices in this job have been processed.
        execute(
            "UPDATE job_items SET status='skipped', result='Job cancelled', "
            "finished_at=? WHERE job_id=? AND status='pending'",
            (utcnow(), job_id),
        )
        execute("UPDATE jobs SET done = total WHERE id = ?", (job_id,))
        job = query_one(
            "SELECT schedule_id, action FROM jobs WHERE id = ?", (job_id,)
        )
        if job and job["schedule_id"] and job["action"] == "backup":
            _update_scheduled_backup_result(
                job_id, int(job["schedule_id"]), "cancelled"
            )


# ------------------------------------------------------------------- loops
def _dispatch_loop() -> None:
    """Find queued jobs and run them one at a time."""
    while not _stop.is_set():
        try:
            # Scheduled jobs wait until their start time. Maintenance is often
            # scheduled overnight, when sites have fewer active users.
            row = query_one(
                "SELECT id FROM jobs WHERE status = 'pending' "
                "AND (scheduled_at IS NULL OR scheduled_at <= datetime('now')) "
                "ORDER BY id LIMIT 1"
            )
            if row is None:
                _wakeup.wait(timeout=2.0)
                _wakeup.clear()
                continue
            _run_job(int(row["id"]))
        except Exception:  # noqa: BLE001 - the dispatcher must keep running
            log.exception("Job dispatcher error")
            time.sleep(2)


def _housekeeping_loop() -> None:
    """Prune old history and refresh the vendor database once an hour."""
    from . import vendors

    while not _stop.is_set():
        try:
            cleanup_old_jobs()
        except Exception:  # noqa: BLE001
            log.exception("History cleanup error")
        try:
            # IEEE registries change slowly, so this check is inexpensive.
            # Download only when the local database is more than a month old.
            vendors.refresh_if_stale()
        except Exception:  # noqa: BLE001
            log.exception("Vendor database refresh error")
        _stop.wait(timeout=3600)


def _alerts_loop() -> None:
    """
    Recalculate alert thresholds once a minute.

    Run this separately from device polling: a poll can spend time on dozens of
    devices, while alert duration is measured in minutes and should not drift
    because of a long queue. This calculation uses the database only.
    """
    # Import with an alias because this module has its own notify() function
    # for waking the job dispatcher.
    from . import alerts
    from . import notify as notifier

    while not _stop.is_set():
        try:
            alerts.evaluate()
        except Exception:  # noqa: BLE001
            log.exception("Alert threshold check failed")
        try:
            # Check panel disk space here too. If the disk fills, the whole
            # application can fail, so detect it early.
            alerts.check_panel_disk()
        except Exception:  # noqa: BLE001
            log.exception("Disk space check failed")
        try:
            # Send notifications in this thread after calculating thresholds;
            # keeping that order avoids unnecessary cross-thread coordination.
            notifier.dispatch()
        except Exception:  # noqa: BLE001
            log.exception("Notification delivery failed")
        try:
            # The heartbeat describes the panel itself, not the router fleet.
            notifier.heartbeat()
        except Exception:  # noqa: BLE001
            log.exception("Panel heartbeat failed")
        _stop.wait(timeout=60)


def _rollback_loop() -> None:
    """
    Close expired rollback safeguards once a minute.

    The panel cannot see the router perform a rollback because the connection
    is down at that moment. It does know the deadline, so it can record that no
    confirmation arrived instead of showing the safeguard as armed forever.
    """
    from . import rollback

    while not _stop.is_set():
        try:
            rollback.sweep()
        except Exception:  # noqa: BLE001
            log.exception("Rollback safeguard check failed")
        _stop.wait(timeout=60)


def _schedule_loop() -> None:
    """
    Check every thirty seconds whether a scheduled rule is due.

    Use a separate thread rather than the job dispatcher. A bulk fleet update
    can keep the dispatcher busy for hours and cause scheduled jobs to be
    missed.
    """
    while not _stop.is_set():
        try:
            run_due_schedules()
        except Exception:  # noqa: BLE001 - a schedule must not stop the thread
            log.exception("Backup scheduler error")
        _stop.wait(timeout=30)


def run_due_schedules(now: Any = None) -> list[int]:
    """
    Run all due rules and return their IDs.

    Calculate the next run time before starting work. If the panel restarts
    during a backup, the rule will not run twice.
    """
    started = []
    for row in query("SELECT * FROM backup_schedules WHERE enabled = 1"):
        if row["next_run_at"] is None:
            # No next-run time exists yet, for example after manual creation or
            # an application update. Calculate it and wait for the next run.
            execute(
                "UPDATE backup_schedules SET next_run_at = ? WHERE id = ?",
                (schedules.next_run(row["at_time"], schedules.parse_days(row["days"])), row["id"]),
            )
            continue

        if not schedules.is_due(row["next_run_at"], now):
            continue

        execute(
            "UPDATE backup_schedules SET next_run_at = ?, last_run_at = ? WHERE id = ?",
            (
                schedules.next_run(row["at_time"], schedules.parse_days(row["days"])),
                utcnow(),
                row["id"],
            ),
        )
        _run_schedule(dict(row))
        started.append(int(row["id"]))
    return started


def _run_schedule(rule: dict[str, Any]) -> None:
    """Run one rule: create a panel archive or queue a device backup job."""
    from . import panelbackup

    name = rule.get("name") or f"rule {rule['id']}"

    if rule["target"] == schedules.TARGET_PANEL:
        try:
            path = panelbackup.build(
                include_device_backups=bool(rule.get("include_device_backups", 1))
            )
            removed = panelbackup.prune(int(rule["keep"] or 0))
            result = "Panel archive %s; removed old copies: %d" % (path.name, removed)
        except Exception as exc:  # noqa: BLE001 - show the cause in the interface
            result = f"Error: {exc}"
        _schedule_result(rule["id"], result)
        log_audit("scheduler", "Panel archive on schedule", name, result)
        return

    where, params = "", []
    if rule["target"] == schedules.TARGET_GROUP and rule["group_id"]:
        where, params = " AND group_id = ?", [rule["group_id"]]

    devices = query(f"SELECT id FROM devices WHERE enabled = 1{where}", tuple(params))
    if not devices:
        _schedule_result(rule["id"], "no devices")
        return

    try:
        job_id = create_job(
            "backup",
            [int(d["id"]) for d in devices],
            {
                "do_binary": "1" if rule["do_binary"] else "",
                "do_export": "1" if rule["do_export"] else "",
                "show_sensitive": "1" if rule["do_export"] and rule["show_sensitive"] else "",
                "_scheduled_keep": int(rule["keep"] or 0),
            },
            "scheduler",
            schedule_id=int(rule["id"]),
        )
    except ValueError as exc:
        _schedule_result(rule["id"], f"Error: {exc}")
        return

    _schedule_result(rule["id"], "Job %d, devices: %d" % (job_id, len(devices)))
    log_audit("scheduler", "Backup on schedule", name, f"job {job_id}")


def _schedule_result(schedule_id: int, text: str) -> None:
    """Store the result of the rule's last run for display in the interface."""
    execute("UPDATE backup_schedules SET last_result = ? WHERE id = ?", (text, schedule_id))


def _update_scheduled_backup_result(
    job_id: int, schedule_id: int, status: str, retention_error: bool = False,
) -> None:
    """Replace the queued schedule message with its final job outcome."""
    counts = query_one(
        "SELECT "
        "SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok_count, "
        "SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS fail_count, "
        "SUM(CASE WHEN status = 'skipped' THEN 1 ELSE 0 END) AS skipped_count "
        "FROM job_items WHERE job_id = ?",
        (job_id,),
    )
    ok_count = int(counts["ok_count"] or 0) if counts else 0
    fail_count = int(counts["fail_count"] or 0) if counts else 0
    skipped_count = int(counts["skipped_count"] or 0) if counts else 0

    if status == "cancelled":
        outcome = "cancelled"
    elif fail_count and not ok_count:
        outcome = "failed"
    elif fail_count or skipped_count or retention_error:
        outcome = "partial"
    else:
        outcome = "completed"

    result = (
        f"Job {job_id}: {outcome}; {ok_count} succeeded, "
        f"{fail_count} failed, {skipped_count} skipped"
    )
    if retention_error:
        result += "; retention cleanup failed"
    _schedule_result(schedule_id, result)


def _run_panel_archive_job(job: dict[str, Any]) -> None:
    """Build a queued panel archive and persist its progress and outcome."""
    from . import panelbackup

    job_id = int(job["id"])
    item = query_one(
        "SELECT id FROM job_items WHERE job_id = ? ORDER BY id LIMIT 1",
        (job_id,),
    )
    if item is None:
        execute(
            "UPDATE jobs SET status='done', fail_count=1, done=1, finished_at=? "
            "WHERE id = ?",
            (utcnow(), job_id),
        )
        return

    item_id = int(item["id"])
    execute(
        "UPDATE job_items SET status='running', started_at=?, result=? WHERE id=?",
        (utcnow(), "Preparing archive", item_id),
    )

    def report_progress(message: str) -> None:
        if _is_cancelled(job_id):
            raise _PanelArchiveCancelled
        execute("UPDATE job_items SET result=? WHERE id=?", (message, item_id))

    job_status = "done"
    try:
        params = json.loads(job["params_json"] or "{}")
        path = panelbackup.build(
            include_device_backups=bool(params.get("include_device_backups", True)),
            progress_callback=report_progress,
        )
        result = path.name
        item_status = "ok"
        ok_count, fail_count = 1, 0
        audit_action = "Panel archive job completed"
    except _PanelArchiveCancelled:
        result = "Job cancelled"
        item_status = "skipped"
        ok_count, fail_count = 0, 0
        job_status = "cancelled"
        audit_action = "Panel archive job cancelled"
    except Exception as exc:  # noqa: BLE001 - expose archive failures to authorized users
        log.exception("Panel archive job %s failed", job_id)
        result = f"Error: {exc}"
        item_status = "error"
        ok_count, fail_count = 0, 1
        audit_action = "Panel archive job failed"

    finished = utcnow()
    execute(
        "UPDATE job_items SET status=?, result=?, finished_at=? WHERE id=?",
        (item_status, result, finished, item_id),
    )
    execute(
        "UPDATE jobs SET status=?, done=1, ok_count=?, fail_count=?, finished_at=? "
        "WHERE id=?",
        (job_status, ok_count, fail_count, finished, job_id),
    )
    log_audit(job["username"] or "", audit_action, str(job_id), result)


def _run_job(job_id: int) -> None:
    """Run a whole job by distributing its devices across the worker pool."""
    claimed = execute_changes(
        "UPDATE jobs SET status='running', started_at=? "
        "WHERE id=? AND status='pending' AND cancel_flag=0",
        (utcnow(), job_id),
    )
    if not claimed:
        return

    job = query_one("SELECT * FROM jobs WHERE id = ?", (job_id,))
    if job is None:
        return

    if job["action"] == "panel_archive":
        _run_panel_archive_job(dict(job))
        return

    log.info("Job %s “%s”: started, %s devices (started by %s)",
             job_id, job["action_label"], job["total"], job["username"])

    try:
        action = get_action(job["action"])
    except ValueError as exc:
        execute(
            "UPDATE jobs SET status='done', finished_at=? WHERE id=?",
            (utcnow(), job_id),
        )
        execute(
            "UPDATE job_items SET status='error', result=? WHERE job_id=?",
            (str(exc), job_id),
        )
        if job["schedule_id"] and job["action"] == "backup":
            _update_scheduled_backup_result(
                job_id, int(job["schedule_id"]), "done"
            )
        return

    params = json.loads(job["params_json"] or "{}")
    params["_job_id"] = job_id
    # Some actions write audit entries on behalf of the user who started the job.
    params["_username"] = job["username"] or ""

    items = query("SELECT * FROM job_items WHERE job_id = ? ORDER BY id", (job_id,))

    # Actions can declare batch_size and batch_pause for operations such as
    # upgrades or reboots. Process devices in groups with a pause to allow
    # the operator time to stop the job.
    batch_size = _as_int(params.get("batch_size"), 0)
    batch_pause = _as_int(params.get("batch_pause"), 0)

    # Some actions must not run on multiple devices at once, even when all are
    # available. For example, simultaneous bandwidth tests to the same target
    # compete for its link and produce misleadingly low measurements. Such
    # actions declare serial and run one device at a time.
    if getattr(action, "serial", False):
        batch_size = 1
    batches = (
        [items[i:i + batch_size] for i in range(0, len(items), batch_size)]
        if batch_size > 0 else [items]
    )

    for index, batch in enumerate(batches):
        workers = max(1, min(settings.max_workers, len(batch)))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="tikpilot") as pool:
            list(pool.map(lambda item: _run_item(job_id, action, dict(item), params), batch))

        # Pause before the next batch, unless the job has been cancelled.
        is_last = index == len(batches) - 1
        if batch_pause > 0 and not is_last and not _is_cancelled(job_id):
            log.info("Job %s: batch %s/%s complete, pausing for %s s",
                     job_id, index + 1, len(batches), batch_pause)
            for _ in range(batch_pause):
                if _stop.is_set() or _is_cancelled(job_id):
                    break
                time.sleep(1)

    cancelled = query_one("SELECT cancel_flag FROM jobs WHERE id = ?", (job_id,))
    final_status = "cancelled" if cancelled and cancelled["cancel_flag"] else "done"
    totals = query_one(
        "SELECT ok_count, fail_count FROM jobs WHERE id = ?", (job_id,)) or {}
    log.info("Job %s “%s”: %s, %s succeeded, %s failed",
             job_id, job["action_label"],
             "cancelled" if final_status == "cancelled" else "completed",
             totals["ok_count"], totals["fail_count"])
    retention_error = False
    if job["schedule_id"] and job["action"] == "backup":
        try:
            keep = params.get("_scheduled_keep")
            if keep is None:
                rule = query_one(
                    "SELECT keep FROM backup_schedules WHERE id = ?",
                    (job["schedule_id"],),
                )
                keep = rule["keep"] if rule else 0
            keep = _as_int(keep, 0)
            # A partial file from a failed device must not replace its last
            # complete backup set.
            backup_devices = query(
                "SELECT DISTINCT b.device_id FROM backups AS b "
                "JOIN job_items AS i "
                "ON i.job_id = b.job_id AND i.device_id = b.device_id "
                "WHERE b.job_id = ? AND b.device_id IS NOT NULL "
                "AND i.status = 'ok'",
                (job_id,),
            )
            removed_total = 0
            if keep > 0:
                for row in backup_devices:
                    removed_total += prune_backups([int(row["device_id"])], keep)
            log.info(
                "Schedule %s retention complete: keep %d sets per device, "
                "pruned %d files across %d devices",
                job["schedule_id"], keep, removed_total, len(backup_devices),
            )
        except Exception:  # noqa: BLE001 - keep the job status visible; log cleanup failure
            retention_error = True
            log.exception("Schedule %s backup retention failed", job["schedule_id"])

    # The job page must not report completion until scheduled retention has
    # finished; cleanup may take longer when backups are on a network mount.
    execute(
        "UPDATE jobs SET status=?, finished_at=? WHERE id=?",
        (final_status, utcnow(), job_id),
    )
    if job["schedule_id"] and job["action"] == "backup":
        _update_scheduled_backup_result(
            job_id,
            int(job["schedule_id"]),
            final_status,
            retention_error=retention_error,
        )

def _is_cancelled(job_id: int) -> bool:
    """Return whether cancellation has been requested for a job."""
    row = query_one("SELECT cancel_flag FROM jobs WHERE id = ?", (job_id,))
    return bool(row and row["cancel_flag"])


def _as_int(value: Any, default: int) -> int:
    """Convert a job parameter to an integer, falling back on invalid input."""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _run_item(job_id: int, action, item: dict[str, Any], params: dict[str, Any]) -> None:
    """Run one device item within a job."""
    item_id = item["id"]

    # Check for cancellation before starting work.
    if _is_cancelled(job_id):
        _skip_pending_item(job_id, item_id, "Job cancelled")
        return

    device = query_one("SELECT * FROM devices WHERE id = ?", (item["device_id"],))
    if device is None:
        _finish_item(job_id, item_id, "error", "The device was removed from the database")
        return

    device = dict(device)
    if not device["enabled"]:
        _skip_pending_item(job_id, item_id, "Device is disabled")
        return

    group = query_one("SELECT name FROM groups WHERE id = ?", (device.get("group_id"),))
    device["group_name"] = group["name"] if group else ""

    claimed = execute_changes(
        "UPDATE job_items SET status='running', started_at=? "
        "WHERE id=? AND status='pending' "
        "AND EXISTS (SELECT 1 FROM jobs WHERE id=? AND status='running' AND cancel_flag=0)",
        (utcnow(), item_id, job_id),
    )
    if not claimed:
        if _is_cancelled(job_id):
            _skip_pending_item(job_id, item_id, "Job cancelled")
        return

    status_text = "ok"
    connected = False
    try:
        # Reuse the pool's persistent session if the monitor already has one
        # open for this device.
        with sessions.pool.borrow(device) as mt:
            connected = True
            # Refresh cached state after a successful connection and pass it
            # through `device` so handlers do not need to poll again.
            device["_info"] = _refresh_device_cache(device["id"], mt)
            result = action.handler(mt, device, params)
    except DeviceError as exc:
        status_text = "error"
        result = str(exc)
        # Mark the device offline only if connecting failed. An operation
        # failure does not mean the device itself is unreachable.
        if not connected:
            _mark_offline(device["id"], result)
    except AttributeError as exc:
        # This usually means the server is running an old or mixed code version.
        log.error("Inconsistent application code while working with %s: %s", device["host"], exc)
        status_text = "error"
        result = (
            f"The application is running with inconsistent module versions ({exc}). "
            "Stop the server and restart it from the current installation. "
            "The path is shown in Settings > About."
        )
    except Exception as exc:  # noqa: BLE001 - one unexpected error must not stop the job
        log.exception("Unhandled error on device %s", device["host"])
        status_text = "error"
        result = f"Internal error: {exc}"
        if not connected:
            _mark_offline(device["id"], result)

    # Do not reuse a connection after an action that reboots the device.
    if getattr(action, "disrupts_connection", False):
        sessions.pool.drop(device["id"])

    # Save any new device information returned by the action, such as an
    # available RouterOS version.
    if device.get("_update"):
        _save_update_info(device["id"], device["_update"])
    if connected and device.get("_info"):
        _save_system_info(device["id"], device["_info"])

    _finish_item(job_id, item_id, status_text, result)


def _skip_pending_item(job_id: int, item_id: int, reason: str) -> None:
    """Skip a pending item once, without advancing progress more than once."""
    changed = execute_changes(
        "UPDATE job_items SET status='skipped', result=?, finished_at=? "
        "WHERE id=? AND status='pending'",
        (reason, utcnow(), item_id),
    )
    if changed:
        _bump(job_id, ok=False, skipped=True)


def _finish_item(job_id: int, item_id: int, status_text: str, result: str) -> None:
    """Store the device result and advance the job counters."""
    # The live console shows one line per device. Make errors more prominent
    # than successes because they are the lines operators need to find.
    item = query_one("SELECT device_name FROM job_items WHERE id = ?", (item_id,))
    name = item["device_name"] if item else "?"
    if status_text == "ok":
        log.info("%s: complete%s", name, f": {result}" if result else "")
    else:
        log.warning("%s: error, %s", name, result or "no details")

    execute(
        "UPDATE job_items SET status=?, result=?, finished_at=? WHERE id=?",
        (status_text, (result or "")[:8000], utcnow(), item_id),
    )
    _bump(job_id, ok=(status_text == "ok"))


def _bump(job_id: int, ok: bool, skipped: bool = False) -> None:
    """Increment the job progress counters."""
    if skipped:
        execute("UPDATE jobs SET done = done + 1 WHERE id = ?", (job_id,))
    elif ok:
        execute("UPDATE jobs SET done = done + 1, ok_count = ok_count + 1 WHERE id = ?", (job_id,))
    else:
        execute("UPDATE jobs SET done = done + 1, fail_count = fail_count + 1 WHERE id = ?", (job_id,))


def recover_interrupted_jobs() -> None:
    """Mark unfinished items and reconcile counters for jobs interrupted at startup."""
    conn = get_conn()
    now = utcnow()
    with write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE job_items SET status='error', "
                "result='Job interrupted by service restart', finished_at=? "
                "WHERE status IN ('pending','running') "
                "AND job_id IN (SELECT id FROM jobs WHERE status='running')",
                (now,),
            )
            conn.execute(
                "UPDATE jobs SET "
                "status=CASE WHEN cancel_flag THEN 'cancelled' ELSE 'done' END, "
                "finished_at=?, done=total, "
                "ok_count=MIN(total, (SELECT COUNT(*) FROM job_items "
                "WHERE job_id=jobs.id AND status='ok')), "
                "fail_count=MAX(0, total - "
                "(SELECT COUNT(*) FROM job_items WHERE job_id=jobs.id "
                "AND status IN ('ok','skipped'))) "
                "WHERE status='running'",
                (now,),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise


# --------------------------------------------------------- state cache
def _refresh_device_cache(device_id: int, mt: MikroTik) -> dict[str, Any]:
    """Refresh the stored version, uptime, and model after a successful connection."""
    try:
        info = mt.system_info()
    except DeviceError:
        info = {}
    _save_system_info(device_id, info)
    return info


def _save_system_info(device_id: int, info: dict[str, Any]) -> None:
    """Store device information and mark the device as reachable."""
    save_device_info(device_id, info)
    _set_status(device_id, alive=True)


def _save_update_info(device_id: int, update: dict[str, str]) -> None:
    """Store the RouterOS update-check result."""
    save_device_update(device_id, update)


def _mark_offline(device_id: int, error: str) -> None:
    """
    Mark a device as unreachable.

    A job makes a full connection attempt, so a failure is sufficient evidence
    to mark the device unreachable. Do not apply the usual consecutive-miss
    threshold here.
    """
    _set_status(device_id, alive=False, error=error, threshold=1)


def _set_status(device_id: int, alive: bool, error: str = "", threshold: int | None = None) -> None:
    """Update status through the shared monitor logic and record the event."""
    row = query_one(
        "SELECT id, name, host, status, fail_streak, status_changed_at "
        "FROM devices WHERE id = ?",
        (device_id,),
    )
    if row is not None:
        monitor.apply_result(dict(row), alive=alive, error=error, threshold=threshold)
