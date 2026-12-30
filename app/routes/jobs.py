"""Bulk job execution, progress, and history routes."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, RedirectResponse

from .. import i18n, permissions, worker
from ..actions import describe_params, get_action, list_actions
from ..auth import Forbidden, client_ip, current_user, require
from ..config import settings
from ..database import log_audit, query, query_one
from .deps import render, render_partial, resolve_lang, templates

router = APIRouter()


def _require_panel_archive_access(job: Any, user: dict[str, Any]) -> None:
    """Keep panel-archive job metadata behind the archive-specific permission."""
    if job and job["action"] == "panel_archive" and not permissions.has(
        user, "panel.backup"
    ):
        raise Forbidden("You do not have permission to view panel archive jobs")


def _can_retry_job(job: Any, user: dict[str, Any]) -> bool:
    """Avoid reusing another operator's potentially sensitive job parameters."""
    if permissions.has(user, permissions.FULL):
        return True
    if (
        job["schedule_id"] is not None or job["username"] == "scheduler"
        or job["username"] != user["username"]
    ):
        return False
    try:
        stored = json.loads(job["params_json"] or "{}")
    except (ValueError, TypeError):
        return False
    return (
        isinstance(stored, dict)
        and stored.get("_retry_requires_full") is not True
        and not _sensitive_retry_params(job["action"], stored)
        and ("_retry_user_id" not in stored or stored["_retry_user_id"] == user["id"])
    )


def _sensitive_retry_params(action_name: str, params: dict[str, Any]) -> bool:
    """Saved passwords and free-form commands must not be replayed by name alone."""
    try:
        action = get_action(action_name)
    except ValueError:
        return True
    sensitive_names = {
        param.name for param in action.params if param.type in ("password", "textarea")
    }
    return any(
        bool(str(value or "").strip())
        for key, value in params.items()
        if not key.startswith("_") and (key in sensitive_names or "password" in key.lower())
    )


# ------------------------------------------------------------------- launch
@router.post("/api/jobs")
async def start_job(request: Request, user=Depends(current_user)):
    """Queue a bulk job.

    Request body (JSON):
        {
          "action": "reboot",
          "device_ids": [1,2,3],      # or
          "group_id": 4,              # every device in the group
          "all": true,                # all devices in scope
          "params": {...}
        }
    """
    payload: dict[str, Any] = await request.json()
    action_name = payload.get("action", "")

    # Check permission for the action first; do not parse the parameters of an
    # operation the user cannot run.
    if not permissions.can_run(user, action_name):
        raise Forbidden("You do not have permission to run this action")

    try:
        action = get_action(action_name)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    device_ids = _resolve_targets(payload, user)
    if not device_ids:
        return JSONResponse({"error": "No devices selected"}, status_code=400)

    # Explicit device IDs come from the browser and can be forged. Verify that
    # every selected device is actually available to this user.
    if not permissions.can_touch(user, device_ids):
        raise Forbidden("Some selected devices are unavailable")

    params = payload.get("params") or {}
    validation_error = _validate_action_params(action_name, action, params, request, user)
    if validation_error is not None:
        return validation_error

    # Scheduling is a separate permission. Enforce it here, not only by hiding
    # the form field: browser requests can be forged easily.
    try:
        scheduled_at = _parse_schedule(payload.get("scheduled_at"))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    if scheduled_at and not permissions.has(user, "jobs.schedule"):
        raise Forbidden("You do not have permission to schedule jobs")

    try:
        job_id = worker.create_job(
            action_name, device_ids, params, user["username"], scheduled_at=scheduled_at
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    log_audit(
        user["username"],
        f"Started: {action.label}",
        # Choose the singular or plural form now; the audit entry is stored as-is.
        f"{len(device_ids)} {'device' if len(device_ids) == 1 else 'devices'}",
        describe_params(action, params)[:1000],
        client_ip(request),
    )
    return {"ok": True, "job_id": job_id}


def _param_enabled(value: Any) -> bool:
    """Interpret action checkbox values the same way as the browser form."""
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes", "on", "да")


def _validate_action_params(
    action_name: str, action: Any, params: dict[str, Any],
    request: Request, user: dict[str, Any],
) -> JSONResponse | None:
    """Apply current action and sensitive-export settings to a job request."""
    if _param_enabled(params.get("show_sensitive")):
        allowed = {
            "backup": settings.backup_allow_sensitive,
            "upgrade_ros": settings.update_allow_sensitive,
        }.get(action_name, True)
        if not allowed:
            return JSONResponse(
                {"error": i18n.translate_text(
                    "Sensitive exports are disabled in panel settings",
                    resolve_lang(request, user),
                )},
                status_code=400,
            )
    for param in action.params:
        if param.required and not str(params.get(param.name, "")).strip():
            return JSONResponse({"error": f"Required field: {param.label}"}, status_code=400)
    if action_name == "upgrade_ros" and "failure_limit" in params:
        value = str(params["failure_limit"]).strip()
        if value and (
            not value.isascii() or not value.isdecimal() or len(value) > 16
            or int(value) > 1000000
        ):
            return JSONResponse(
                {"error": i18n.translate_text(
                    "Enter a failure limit from 0 to 1000000", resolve_lang(request, user),
                )},
                status_code=400,
            )
    if (
        action_name == "upgrade_ros"
        and _param_enabled(params.get("make_backup", True))
        and not any(_param_enabled(params.get(name, True)) for name in ("do_binary", "do_export"))
    ):
        return JSONResponse(
            {"error": i18n.translate_text(
                "No backup type was selected", resolve_lang(request, user),
            )},
            status_code=400,
        )
    return None


def _parse_schedule(value: Any) -> str | None:
    """
    Convert a scheduled time to a UTC database value.

    An empty value means immediate execution. Any non-empty value must use a
    supported datetime-local format and represent a valid calendar date.
    Explicit offsets identify the browser's intended instant; legacy naive
    values retain their previous server-local interpretation.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    formats = (
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M%z",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S.%f%z",
    )
    for fmt in formats:
        try:
            scheduled = datetime.strptime(text, fmt)
        except ValueError:
            continue
        if scheduled.tzinfo is None:
            scheduled = scheduled.astimezone()
        return scheduled.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    raise ValueError("Enter a valid scheduled date and time")


def _resolve_targets(payload: dict[str, Any], user: dict[str, Any]) -> list[int]:
    """
    Resolve target devices from an explicit list, a group, or all devices.

    "All" and "the whole group" mean everything visible to this user. Otherwise,
    an operator with access to one group could reboot the entire fleet at once.
    """
    where, params = permissions.scope_sql(user)

    if payload.get("all"):
        return [r["id"] for r in query(
            f"SELECT d.id FROM devices d WHERE enabled = 1{where}", tuple(params))]
    if payload.get("group_id"):
        return [r["id"] for r in query(
            f"SELECT d.id FROM devices d WHERE group_id = ? AND enabled = 1{where}",
            (payload["group_id"], *params))]
    return [int(i) for i in payload.get("device_ids", [])]


def _job_items(job_id: int, user: dict[str, Any]) -> list[Any]:
    """
    Return job result rows available to this user.

    A job may cover the whole fleet while the user can see only one group.
    There is no reason to show them names and errors from other sites.
    """
    where, params = permissions.scope_sql(user)
    if not where:
        return query(
            "SELECT * FROM job_items WHERE job_id = ? ORDER BY device_name COLLATE NOCASE",
            (job_id,),
        )
    return query(
        "SELECT * FROM job_items WHERE job_id = ? AND device_id IN "
        f"(SELECT d.id FROM devices d WHERE 1=1{where}) "
        "ORDER BY device_name COLLATE NOCASE",
        (job_id, *params),
    )


@router.post("/api/jobs/{job_id}/cancel")
async def cancel(request: Request, job_id: int, user=Depends(require("jobs.cancel"))):
    """
    Cancel a job; devices that have not started will be skipped.

    Return the final state. A pending job closes immediately, while a running
    job finishes devices that are already in progress. The UI needs to report
    which outcome occurred.
    """
    job = query_one("SELECT action FROM jobs WHERE id = ?", (job_id,))
    _require_panel_archive_access(job, user)
    worker.cancel_job(job_id)
    row = query_one("SELECT status FROM jobs WHERE id = ?", (job_id,))
    log_audit(user["username"], "Job cancelled", str(job_id), ip=client_ip(request))
    return {"ok": True, "status": row["status"] if row else "", "job_id": job_id}


@router.post("/api/jobs/{job_id}/retry-failed")
async def retry_failed(request: Request, job_id: int, user=Depends(current_user)):
    """Queue the visible failed devices after rechecking current permissions."""
    def invalid(message: str, status: int = 400) -> JSONResponse:
        return JSONResponse(
            {"error": i18n.translate_text(message, resolve_lang(request, user))},
            status_code=status,
        )

    job = query_one("SELECT * FROM jobs WHERE id=?", (job_id,))
    if job is None:
        return invalid("Job not found", 404)
    _require_panel_archive_access(job, user)
    if job["action"] == "panel_archive":
        return invalid("This job cannot be retried")
    if not _can_retry_job(job, user) or not permissions.can_run(user, job["action"]):
        raise Forbidden("You do not have permission to run this action")
    if job["status"] not in ("done", "cancelled"):
        return invalid("Wait for the job to finish", 409)
    try:
        action = get_action(job["action"])
        stored = json.loads(job["params_json"] or "{}")
        if not isinstance(stored, dict):
            raise ValueError("Invalid job parameters")
    except (ValueError, TypeError):
        return invalid("This job cannot be retried")
    params = {key: value for key, value in stored.items() if not key.startswith("_")}
    validation_error = _validate_action_params(job["action"], action, params, request, user)
    if validation_error is not None:
        return validation_error

    device_ids = [
        int(item["device_id"]) for item in _job_items(job_id, user)
        if item["status"] == "error" and item["device_id"] is not None
    ]
    if not device_ids:
        return invalid("No failed devices are available")
    if not permissions.can_touch(user, device_ids):
        raise Forbidden("Some selected devices are unavailable")
    marks = ",".join("?" for _ in device_ids)
    available = query(
        f"SELECT id FROM devices WHERE enabled=1 AND id IN ({marks})", device_ids
    )
    if len(available) != len(set(device_ids)):
        return invalid("Some failed devices are unavailable or disabled")

    for param in action.params:
        if param.type != "device" or not params.get(param.name):
            continue
        try:
            target_id = int(str(params[param.name]))
        except (TypeError, ValueError):
            return invalid("The target device is unavailable")
        if not permissions.can_touch(user, [target_id]):
            raise Forbidden("Some selected devices are unavailable")
        if not query_one("SELECT id FROM devices WHERE id=? AND enabled=1", (target_id,)):
            return invalid("The target device is unavailable")
        if target_id in device_ids:
            return invalid("A site cannot run a speed test against itself")

    params["_retry_user_id"] = int(user["id"])
    params["_retry_requires_full"] = (
        job["schedule_id"] is not None or job["username"] == "scheduler"
        or job["username"] != user["username"]
        or stored.get("_retry_requires_full") is True
        or _sensitive_retry_params(job["action"], stored)
    )
    try:
        new_job = worker.create_job(job["action"], device_ids, params, user["username"])
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    log_audit(user["username"], "Retried failed devices", str(job_id), ip=client_ip(request))
    return {"ok": True, "job_id": new_job}


# ------------------------------------------------------------------- pages
@router.get("/jobs")
async def jobs_page(request: Request, user=Depends(current_user)):
    """History of bulk jobs."""
    rows = query("SELECT * FROM jobs ORDER BY id DESC LIMIT 200")
    if not permissions.has(user, "panel.backup"):
        rows = [row for row in rows if row["action"] != "panel_archive"]
    return render("jobs.html", request, user, active="jobs", jobs=rows)


@router.get("/jobs/{job_id}")
async def job_detail(request: Request, job_id: int, user=Depends(current_user)):
    """Job details with a per-device result."""
    job = query_one("SELECT * FROM jobs WHERE id = ?", (job_id,))
    if job is None:
        return RedirectResponse("/jobs", status_code=303)
    _require_panel_archive_access(job, user)
    items = _job_items(job_id, user)
    raw = json.loads(job["params_json"] or "{}")
    raw.pop("_job_id", None)
    raw.pop("_retry_user_id", None)
    raw.pop("_retry_requires_full", None)
    try:
        action = get_action(job["action"])
    except ValueError:
        action = None
    can_retry_action = (
        action is not None and _can_retry_job(job, user)
        and permissions.can_run(user, job["action"])
    )
    can_retry = (
        can_retry_action and job["status"] in ("done", "cancelled")
        and any(item["status"] == "error" and item["device_id"] is not None for item in items)
    )
    stopped_on_limit = any(
        item["status"] == "skipped" and item["result"] == worker.FAILURE_LIMIT_STOPPED
        for item in items
    )
    return render("job_detail.html", request, user, active="jobs", job=job, items=items,
                  params=_named_params(job["action"], raw), can_retry=can_retry,
                  can_retry_action=can_retry_action,
                  retry_dangerous=bool(action and action.dangerous),
                  stopped_on_limit=stopped_on_limit,
                  server_time=datetime.now(timezone.utc).isoformat())


def _named_params(action_name: str, raw: dict) -> list[dict]:
    """
    Return job parameters with readable labels.

    Form keys such as `script_name` and `kind` make sense to the action's
    author, but not necessarily to someone reviewing the job later. Use labels
    and option values from the action description. If an action was renamed or
    removed, show the key unchanged so its job page remains accessible.
    """
    try:
        action = get_action(str(action_name))
    except ValueError:
        return [{"label": key, "value": value} for key, value in raw.items()]

    from ..actions import _device_name

    known = {p.name: p for p in action.params}
    result = []
    for key, value in raw.items():
        param = known.get(key)
        text = str(value)
        label = param.label if param else key
        # Option labels are application-authored and should be translated.
        # Other values were entered by the user and must remain unchanged.
        translate = False
        if param is not None and param.options:
            text = dict(param.options).get(text, text)
            translate = True
        elif param is not None and param.type == "device":
            # The parameter contains a device ID; resolve it to a name so the
            # value is meaningful even to the person who started the job.
            text = _device_name(text) or text
        if key == "_scheduled_keep":
            label = "Copies to keep per device"
        result.append({"label": label, "value": text,
                       "translate": translate, "secret": "password" in key})
    return result


@router.get("/api/jobs/{job_id}")
async def job_status(job_id: int, user=Depends(current_user)):
    """Return compact job progress JSON polled by the job page."""
    job = query_one("SELECT * FROM jobs WHERE id = ?", (job_id,))
    if job is None:
        return JSONResponse({"error": "Job not found"}, status_code=404)
    _require_panel_archive_access(job, user)
    data = dict(job)
    data.pop("params_json", None)
    return data


@router.get("/jobs/{job_id}/items")
async def job_items_fragment(request: Request, job_id: int, user=Depends(current_user)):
    """Return the HTML result fragment loaded by the progress poller."""
    job = query_one("SELECT action FROM jobs WHERE id = ?", (job_id,))
    _require_panel_archive_access(job, user)
    items = _job_items(job_id, user)
    return render_partial("partials/job_items.html", request, user, items=items)


@router.get("/api/actions")
async def actions_list(request: Request, user=Depends(current_user)):
    """
    Describe all available bulk actions for rendering their forms.

    The browser renders the dialog, so translate action names and field labels
    here; they do not pass through the templates.
    """
    from .. import i18n
    from ..actions import action_to_dict
    from .deps import resolve_lang

    lang = resolve_lang(request, user)

    def localize(item: dict) -> dict:
        item = dict(item)
        for key in ("label", "description"):
            if item.get(key):
                item[key] = i18n.translate_text(item[key], lang)
        params = []
        for param in item.get("params") or []:
            param = dict(param)
            for key in ("label", "help", "placeholder"):
                if param.get(key):
                    param[key] = i18n.translate_text(param[key], lang)
            if param.get("options"):
                param["options"] = [
                    [value, i18n.translate_text(title, lang)]
                    for value, title in param["options"]
                ]
            params.append(param)
        if params:
            item["params"] = params
        return item

    # Show only actions the user is permitted to run.
    return [localize(action_to_dict(a)) for a in permissions.allowed_actions(user)]
