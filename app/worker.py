"""Background executor for bulk jobs.

The queue is intentionally simple and does not need Redis or Celery:

  * jobs and their items are stored in SQLite (jobs and job_items tables);
  * one dispatcher thread starts due jobs in queue order;
  * all job items share a bounded ThreadPoolExecutor (MAX_WORKERS);
  * progress is stored in the database and polled by the interface through HTMX.

Jobs survive page reloads, are visible to all administrators, and do not depend
on the lifetime of the HTTP request that created them.
"""

from __future__ import annotations

import json
import logging
import threading
import time  # noqa: F401 - used for pauses between batches
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Any, Iterator

from . import monitor, schedules, sessions
from .actions import get_action
from .backup_retention import prune_backups
from .config import settings
from .job_admission import JobAdmission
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

log = logging.getLogger("tikpilot2.worker")

FAILURE_LIMIT_STOPPED = "Stopped after reaching the failure limit"


class _PanelArchiveCancelled(Exception):
    """Internal signal used to stop an archive build between stages."""


class _ItemCancelled(Exception):
    """An item was cancelled before its device operation started."""


class _ItemInterrupted(Exception):
    """An item was interrupted before its device operation started."""


class _ItemFailureLimit(Exception):
    """An item waited while the job reached its configured failure limit."""


# Wake the dispatcher as soon as a new job is queued.
_wakeup = threading.Event()
_stop = threading.Event()
_threads: list[threading.Thread] = []
_item_pool: ThreadPoolExecutor | None = None
_admission: JobAdmission | None = None


@dataclass
class _ActiveJob:
    steps: Iterator[float]
    devices: set[int]
    serial: bool
    future: Future | None = None
    resume_at: float = 0


# --------------------------------------------------------------- worker API
def notify() -> None:
    """Wake the dispatcher as soon as a job is queued."""
    _wakeup.set()


def start() -> None:
    """Start background threads during FastAPI startup."""
    global _item_pool, _admission

    _threads[:] = [thread for thread in _threads if thread.is_alive()]
    if _threads:
        return
    _stop.clear()
    limit = max(1, settings.max_workers)
    _admission = JobAdmission(limit)
    _item_pool = ThreadPoolExecutor(max_workers=limit, thread_name_prefix="tikpilot")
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
        # Device operations cannot be interrupted safely in the middle. Wait
        # for the dispatcher to drain them before sessions or the DB are reused.
        thread.join(timeout=None if thread.name == "job-dispatcher" else 3)
    _threads[:] = [thread for thread in _threads if thread.is_alive()]
    if _threads:
        log.warning("Background workers are still stopping; restart is deferred")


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
    notify()


# ------------------------------------------------------------------- loops
def _dispatch_loop() -> None:
    """Start due jobs in order without creating a device pool per job."""
    global _item_pool, _admission

    item_pool = _item_pool
    try:
        with ThreadPoolExecutor(
            max_workers=max(1, settings.max_workers),
            thread_name_prefix="job",
        ) as job_pool:
            active: dict[int, _ActiveJob] = {}
            while not _stop.is_set():
                try:
                    for job_id, entry in list(active.items()):
                        if entry.future is not None and entry.future.done():
                            try:
                                entry.resume_at = time.monotonic() + entry.future.result()
                                entry.future = None
                            except StopIteration:
                                del active[job_id]
                            except Exception:  # noqa: BLE001 - keep dispatching other jobs
                                del active[job_id]
                                log.exception("Job %s failed unexpectedly", job_id)
                                _fail_interrupted_job(job_id)

                    capacity = max(0, max(1, settings.max_workers) - sum(
                        entry.future is not None for entry in active.values()
                    ))
                    for job_id, entry in active.items():
                        if not capacity:
                            break
                        if entry.future is None and (
                            entry.resume_at <= time.monotonic() or _is_cancelled(job_id)
                        ):
                            entry.future = job_pool.submit(next, entry.steps)
                            entry.future.add_done_callback(lambda _future: notify())
                            capacity -= 1
                    blocked_devices = set().union(*(entry.devices for entry in active.values()))
                    blocked_serial = any(entry.serial for entry in active.values())
                    rows = query(
                        "SELECT id, action FROM jobs WHERE status = 'pending' "
                        "AND cancel_flag=0 "
                        "AND (scheduled_at IS NULL OR scheduled_at <= datetime('now')) "
                        "ORDER BY id"
                    )
                    for row in rows:
                        job_id = int(row["id"])
                        if job_id in active:
                            continue
                        devices, serial = _job_resources(job_id, row["action"])
                        if blocked_serial or devices & blocked_devices or (serial and active):
                            if blocked_serial:
                                reason = "Waiting for an earlier serial job"
                            elif devices & blocked_devices:
                                reason = "Waiting for another job on a selected router"
                            else:
                                reason = "Waiting for other jobs to finish"
                            blocked_devices.update(devices)
                            blocked_serial = blocked_serial or serial
                            _mark_job_waiting(job_id, reason)
                            continue
                        if not capacity:
                            blocked_devices.update(devices)
                            blocked_serial = blocked_serial or serial
                            _mark_job_waiting(job_id, "Waiting for an available job slot")
                            continue
                        entry = _ActiveJob(
                            _run_job_steps(job_id, pre_reserve_sessions=True), devices, serial
                        )
                        entry.future = job_pool.submit(next, entry.steps)
                        active[job_id] = entry
                        entry.future.add_done_callback(lambda _future: notify())
                        blocked_devices.update(devices)
                        blocked_serial = blocked_serial or serial
                        capacity -= 1
                    timeout = 2.0
                    if capacity:
                        deadlines = [
                            entry.resume_at for entry in active.values() if entry.future is None
                        ]
                        if deadlines:
                            timeout = min(timeout, max(0.0, min(deadlines) - time.monotonic()))
                    _wakeup.wait(timeout=timeout)
                    _wakeup.clear()
                except Exception:  # noqa: BLE001 - the dispatcher must keep running
                    log.exception("Job dispatcher error")
                    _stop.wait(2)
            # Resume paused jobs on shutdown so their remaining items are
            # recorded as interrupted, just like jobs waiting in admission.
            for job_id, entry in active.items():
                try:
                    if entry.future is not None:
                        entry.future.result()
                    while True:
                        job_pool.submit(next, entry.steps).result()
                except StopIteration:
                    pass
                except Exception:  # noqa: BLE001 - reconcile each interrupted job
                    log.exception("Job %s failed during shutdown", job_id)
                    _fail_interrupted_job(job_id)
    finally:
        if item_pool is not None:
            item_pool.shutdown(wait=True)
        if _item_pool is item_pool:
            _item_pool = None
            _admission = None


def _job_resources(job_id: int, action_name: str) -> tuple[set[int], bool]:
    """Treat overlapping jobs as conflicting until their earlier job finishes."""
    devices = set()
    for row in query(
        "SELECT DISTINCT device_id FROM job_items "
        "WHERE job_id=? AND device_id IS NOT NULL", (job_id,),
    ):
        try:
            devices.add(int(row["device_id"]))
        except (TypeError, ValueError):
            # The runner records malformed references as per-item errors.
            continue
    if action_name == "panel_archive":
        return devices, True
    try:
        return devices, bool(get_action(action_name).serial)
    except ValueError:
        return devices, True


def _mark_job_waiting(job_id: int, reason: str) -> None:
    execute(
        "UPDATE job_items SET result=? WHERE job_id=? AND status='pending' "
        "AND COALESCE(result,'')<>? "
        "AND EXISTS (SELECT 1 FROM jobs WHERE id=? AND status='pending' AND cancel_flag=0)",
        (reason, job_id, reason, job_id),
    )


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

    _schedule_job_result(
        int(rule["id"]), job_id, "Job %d, devices: %d" % (job_id, len(devices)),
        active_only=True,
    )
    log_audit("scheduler", "Backup on schedule", name, f"job {job_id}")


def _schedule_result(schedule_id: int, text: str) -> None:
    """Store the result of the rule's last run for display in the interface."""
    execute("UPDATE backup_schedules SET last_result = ? WHERE id = ?", (text, schedule_id))


def _schedule_job_result(
    schedule_id: int, job_id: int, text: str, *, active_only: bool = False,
) -> None:
    """Do not overwrite a finished or newer run with an older queue message."""
    active_clause = " AND status IN ('pending','running')" if active_only else ""
    execute(
        "UPDATE backup_schedules SET last_result=? WHERE id=? "
        "AND EXISTS (SELECT 1 FROM jobs WHERE id=? AND schedule_id=?" + active_clause + ") "
        "AND NOT EXISTS (SELECT 1 FROM jobs WHERE schedule_id=? AND id>?)",
        (text, schedule_id, job_id, schedule_id, schedule_id, job_id),
    )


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
    _schedule_job_result(schedule_id, job_id, result)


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
    """Run a job synchronously when called outside the dispatcher."""
    for delay in _run_job_steps(job_id):
        for _ in range(int(delay)):
            if _stop.is_set() or _is_cancelled(job_id):
                break
            time.sleep(1)


def _run_job_steps(job_id: int, *, pre_reserve_sessions: bool = False) -> Iterator[float]:
    """Run each batch and yield its pause so the dispatcher can serve other jobs."""
    if _stop.is_set():
        return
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
        admission = _admission or JobAdmission(1)
        with admission.reserve(
            [], serial=True, cancelled=lambda: _stop.is_set() or _is_cancelled(job_id)
        ) as acquired:
            if acquired:
                _run_panel_archive_job(dict(job))
            else:
                item = query_one("SELECT id FROM job_items WHERE job_id=?", (job_id,))
                cancelled = _is_cancelled(job_id)
                if item and cancelled:
                    _skip_pending_item(job_id, int(item["id"]), "Job cancelled")
                elif item:
                    _finish_item(
                        job_id, int(item["id"]), "error",
                        "Job interrupted by service shutdown",
                    )
                execute(
                    "UPDATE jobs SET status=?, finished_at=? WHERE id=?",
                    ("cancelled" if cancelled else "done", utcnow(), job_id),
                )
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
    retention_error = False
    keep = 0
    if job["schedule_id"] and job["action"] == "backup":
        try:
            value = params.get("_scheduled_keep")
            if value is None:
                rule = query_one(
                    "SELECT keep FROM backup_schedules WHERE id = ?", (job["schedule_id"],)
                )
                value = rule["keep"] if rule else 0
            keep = _as_int(value, 0)
        except Exception:  # noqa: BLE001 - report retention failure in the schedule
            retention_error = True
            log.exception("Schedule %s backup retention setup failed", job["schedule_id"])

    # Actions can declare batch_size and batch_pause for operations such as
    # upgrades or reboots. Process devices in groups with a pause to allow
    # the operator time to stop the job.
    batch_size = _as_int(params.get("batch_size"), 0)
    batch_pause = _as_int(params.get("batch_pause"), 0)
    failure_limit = (
        max(0, _as_int(params.get("failure_limit"), 0))
        if job["action"] == "upgrade_ros" else 0
    )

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

    pool = _item_pool
    own_pool = pool is None
    if pool is None:
        pool = ThreadPoolExecutor(max_workers=max(1, settings.max_workers))
    admission = _admission or JobAdmission(max(1, settings.max_workers))
    try:
        for index, batch in enumerate(batches):
            futures = []
            error = False
            try:
                pending = list(batch)
                while pending:
                    waiting = []
                    for item in pending:
                        try:
                            device_id = int(item["device_id"])
                        except (TypeError, ValueError):
                            reason = _job_wait_reason(job_id, failure_limit)
                            if reason:
                                _stop_waiting_item(job_id, int(item["id"]), reason)
                            else:
                                _finish_item(
                                    job_id, int(item["id"]), "error",
                                    "The device was removed from the database",
                                )
                            continue
                        with ExitStack() as reservation:
                            if pre_reserve_sessions:
                                reason = _job_wait_reason(job_id, failure_limit)
                                if reason:
                                    _stop_waiting_item(job_id, int(item["id"]), reason)
                                    continue
                                lock = sessions.pool.try_reserve(device_id)
                                if lock is None:
                                    execute(
                                        "UPDATE job_items SET result=? WHERE id=? "
                                        "AND status='pending' AND COALESCE(result,'')<>?",
                                        ("Waiting for the monitoring session", item["id"],
                                         "Waiting for the monitoring session"),
                                    )
                                    waiting.append(item)
                                    continue
                                reservation.callback(lock.release)
                            execute(
                                "UPDATE job_items SET result=? WHERE id=? AND status='pending'",
                                ("Waiting for a router or an available job slot", item["id"]),
                            )
                            acquired = reservation.enter_context(admission.reserve(
                                [device_id],
                                serial=getattr(action, "serial", False),
                                cancelled=lambda: _job_wait_reason(job_id, failure_limit) is not None,
                            ))
                            if not acquired:
                                _stop_waiting_item(
                                    job_id, int(item["id"]),
                                    _job_wait_reason(job_id, failure_limit) or "Job cancelled",
                                )
                                continue
                            held = reservation.pop_all()
                            try:
                                future = pool.submit(
                                    _run_reserved_item, held, job_id, action, dict(item), params,
                                    keep, job["schedule_id"], failure_limit, pre_reserve_sessions,
                                )
                            except BaseException:
                                held.close()
                                raise
                            futures.append(future)
                    pending = waiting
                    if pending:
                        yield 0.1
            finally:
                # No recovery may touch an item until every submitted operation
                # has finished, including when one future raises unexpectedly.
                for future in futures:
                    try:
                        retention_error = bool(future.result()) or retention_error
                    except Exception:
                        log.exception("Job %s item failed unexpectedly", job_id)
                        error = True
            if error:
                raise RuntimeError("An item failed unexpectedly")

            # Pause before the next batch, unless the job has been cancelled.
            is_last = index == len(batches) - 1
            if batch_pause > 0 and not is_last and not _job_wait_reason(job_id, failure_limit):
                log.info("Job %s: batch %s/%s complete, pausing for %s s",
                         job_id, index + 1, len(batches), batch_pause)
                yield float(batch_pause)
    finally:
        if own_pool:
            pool.shutdown(wait=True)

    cancelled = query_one("SELECT cancel_flag FROM jobs WHERE id = ?", (job_id,))
    final_status = "cancelled" if cancelled and cancelled["cancel_flag"] else "done"
    totals = query_one(
        "SELECT ok_count, fail_count FROM jobs WHERE id = ?", (job_id,)) or {}
    log.info("Job %s “%s”: %s, %s succeeded, %s failed",
             job_id, job["action_label"],
             "cancelled" if final_status == "cancelled" else "completed",
             totals["ok_count"], totals["fail_count"])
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

def _run_reserved_item(
    reservation: ExitStack, job_id: int, action: Any, item: dict[str, Any],
    params: dict[str, Any], keep: int, schedule_id: int | None, failure_limit: int,
    session_reserved: bool = False,
) -> bool:
    """Release router admission even if an item raises unexpectedly."""
    with reservation:
        reason = _job_wait_reason(job_id, failure_limit)
        if reason:
            _stop_waiting_item(job_id, int(item["id"]), reason)
            return False
        target_id = (
            _as_int(params.get("target_id"), 0)
            if getattr(action, "name", "") == "speedtest" else 0
        )
        if target_id and target_id != int(item["device_id"]):
            with sessions.pool.reserve_external(
                target_id, cancelled=lambda: _job_wait_reason(job_id, failure_limit) is not None,
            ) as acquired:
                if not acquired:
                    _stop_waiting_item(
                        job_id, int(item["id"]),
                        _job_wait_reason(job_id, failure_limit) or "Job cancelled",
                    )
                    return False
                _invoke_item(job_id, action, item, params, session_reserved)
        else:
            _invoke_item(job_id, action, item, params, session_reserved)
        if keep <= 0:
            return False
        try:
            successful_backup = query_one(
                "SELECT 1 FROM job_items i WHERE i.id=? AND i.status='ok' "
                "AND EXISTS (SELECT 1 FROM backups b WHERE b.job_id=? AND b.device_id=?)",
                (item["id"], job_id, item["device_id"]),
            )
            if successful_backup:
                removed = prune_backups([int(item["device_id"])], keep)
                log.info(
                    "Schedule %s: pruned %s backup files for device %s",
                    schedule_id, removed, item["device_id"],
                )
            return False
        except Exception:  # noqa: BLE001 - keep the job outcome and report retention failure
            log.exception("Schedule %s backup retention failed", schedule_id)
            return True


def _invoke_item(
    job_id: int, action: Any, item: dict[str, Any], params: dict[str, Any],
    session_reserved: bool = False,
) -> None:
    """Record unexpected failures before releasing the device reservation."""
    try:
        if session_reserved:
            _run_item(job_id, action, item, params, session_reserved=True)
        else:
            _run_item(job_id, action, item, params)
    except Exception:
        changed = execute_changes(
            "UPDATE job_items SET status='error', result=?, finished_at=? "
            "WHERE id=? AND status IN ('pending','running')",
            ("Job interrupted by an internal error", utcnow(), item["id"]),
        )
        if changed:
            _bump(job_id, ok=False)
        raise


def _fail_interrupted_job(job_id: int) -> None:
    """Reconcile one job after all of its submitted operations have stopped."""
    conn = get_conn()
    now = utcnow()
    with write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            job = conn.execute(
                "SELECT status, cancel_flag, schedule_id, action FROM jobs WHERE id=?",
                (job_id,),
            ).fetchone()
            if job is None or job["status"] != "running":
                conn.rollback()
                return
            conn.execute(
                "UPDATE job_items SET status='error', result=?, finished_at=? "
                "WHERE job_id=? AND status IN ('pending','running')",
                ("Job interrupted by an internal error", now, job_id),
            )
            conn.execute(
                "UPDATE jobs SET status=?, finished_at=?, "
                "done=(SELECT COUNT(*) FROM job_items WHERE job_id=? "
                "AND status IN ('ok','error','skipped')), "
                "ok_count=(SELECT COUNT(*) FROM job_items WHERE job_id=? AND status='ok'), "
                "fail_count=(SELECT COUNT(*) FROM job_items WHERE job_id=? AND status='error') "
                "WHERE id=?",
                ("cancelled" if job["cancel_flag"] else "done",
                 now, job_id, job_id, job_id, job_id),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    if job["schedule_id"] and job["action"] == "backup":
        _update_scheduled_backup_result(
            job_id, int(job["schedule_id"]),
            "cancelled" if job["cancel_flag"] else "done",
        )


def _is_cancelled(job_id: int) -> bool:
    """Return whether cancellation has been requested for a job."""
    row = query_one("SELECT cancel_flag FROM jobs WHERE id = ?", (job_id,))
    return bool(row and row["cancel_flag"])


def _job_wait_reason(job_id: int, failure_limit: int) -> str | None:
    """Explain why an item must not begin a new device operation."""
    if _is_cancelled(job_id):
        return "Job cancelled"
    if _stop.is_set():
        return "Job interrupted by service shutdown"
    if failure_limit > 0:
        row = query_one(
            "SELECT COUNT(*) AS count FROM job_items WHERE job_id=? AND status='error'",
            (job_id,),
        )
        if row and row["count"] >= failure_limit:
            return FAILURE_LIMIT_STOPPED
    return None


def _stop_waiting_item(job_id: int, item_id: int, reason: str) -> None:
    if reason == "Job interrupted by service shutdown":
        _finish_item(job_id, item_id, "error", reason)
    else:
        _skip_pending_item(job_id, item_id, reason)


def _as_int(value: Any, default: int) -> int:
    """Convert a job parameter to an integer, falling back on invalid input."""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _run_item(
    job_id: int, action, item: dict[str, Any], params: dict[str, Any],
    *, session_reserved: bool = False,
) -> None:
    """Run one device item within a job."""
    item_id = item["id"]

    # Check for cancellation before starting work.
    if _is_cancelled(job_id):
        _skip_pending_item(job_id, item_id, "Job cancelled")
        return

    retry_check = None
    failure_limit = (
        max(0, _as_int(params.get("failure_limit"), 0))
        if getattr(action, "name", "") == "upgrade_ros" else 0
    )
    if "_retry_user_id" in params:
        from . import retry_guard

        def retry_check() -> bool:
            return retry_guard.allowed(
                params["_retry_user_id"], str(params.get("_username") or ""), action.name,
                int(item["device_id"]), params,
            )

        if not retry_check():
            _finish_item(
                job_id, item_id, "error",
                "Retry permission or device access is no longer available",
            )
            return

    def preflight() -> bool:
        reason = _job_wait_reason(job_id, failure_limit)
        if reason == "Job cancelled":
            raise _ItemCancelled
        if reason == "Job interrupted by service shutdown":
            raise _ItemInterrupted
        if reason == FAILURE_LIMIT_STOPPED:
            raise _ItemFailureLimit
        return retry_check() if retry_check else True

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
        "UPDATE job_items SET status='running', started_at=?, result='' "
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
        lease_options = {}
        if retry_check or failure_limit or session_reserved:
            lease_options["before_connect"] = preflight
        if session_reserved:
            lease_options["reserved"] = True
        lease = sessions.pool.borrow(device, **lease_options)
        with lease as mt:
            connected = True
            # Refresh cached state after a successful connection and pass it
            # through `device` so handlers do not need to poll again.
            device["_info"] = _refresh_device_cache(device["id"], mt)
            if (retry_check or failure_limit) and not preflight():
                raise sessions.SessionPermissionDenied
            result = action.handler(mt, device, params)
    except _ItemCancelled:
        _skip_running_item(job_id, item_id, "Job cancelled")
        return
    except _ItemFailureLimit:
        _skip_running_item(job_id, item_id, FAILURE_LIMIT_STOPPED)
        return
    except _ItemInterrupted:
        status_text = "error"
        result = "Job interrupted by service shutdown"
    except sessions.SessionPermissionDenied:
        status_text = "error"
        result = "Retry permission or device access is no longer available"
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


def _skip_running_item(job_id: int, item_id: int, reason: str) -> None:
    """Skip an item that was waiting for a session before starting its action."""
    changed = execute_changes(
        "UPDATE job_items SET status='skipped', result=?, finished_at=? "
        "WHERE id=? AND status='running'",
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
