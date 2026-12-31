"""Sign-in, sign-out, and administrator password changes."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from time import monotonic

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from ..auth import (
    Forbidden,
    authenticate,
    clear_session_cookie,
    client_ip,
    end_sessions,
    current_user,
    is_trusted_client,
    make_session_token,
    read_session,
    require,
    session_epoch,
    set_session_cookie,
)
from .. import otp
from ..config import BASE_DIR, settings
from ..crypto import hash_password
from .. import (demo, i18n, invites, loginguard, model_aliases, notify, operator,
                permissions, prefs, vendors)
from ..database import execute, log_audit, query, query_one, utcnow
from .deps import LANG_COOKIE, form_bool, render, resolve_lang, templates

router = APIRouter()
_PROCESS_STARTED_AT = datetime.now(timezone.utc)
_PROCESS_STARTED_MONOTONIC = monotonic()
_otp_challenge_serializer = URLSafeTimedSerializer(
    settings.secret_key, salt="tikpilot-otp-challenge")


def _otp_challenge(request: Request):
    """Read the signed, short-lived browser reference to an OTP challenge."""
    raw = request.cookies.get(otp.CHALLENGE_COOKIE, "")
    if not raw:
        return None
    try:
        data = _otp_challenge_serializer.loads(
            raw, max_age=max(600, settings.otp_code_ttl_seconds + 300))
    except (BadSignature, SignatureExpired):
        return None
    challenge_id = str(data.get("challenge") or "")
    row = query_one(
        "SELECT id,user_id,purpose,code_hash,attempts,delivery,consumed_at "
        "FROM otp_challenges "
        "WHERE id=? AND purpose='login'",
        (challenge_id,),
    )
    if not row or row["consumed_at"]:
        return None
    user = query_one("SELECT id,username,is_active,session_epoch FROM users WHERE id=?",
                     (row["user_id"],))
    if not user or not user["is_active"]:
        return None
    if int(data.get("epoch", -1)) != int(user["session_epoch"] or 0):
        return None
    return data, dict(row), dict(user)


def _clear_otp_cookie(response) -> None:
    response.delete_cookie(otp.CHALLENGE_COOKIE, path="/")


def _safe_next(value: str) -> str:
    return value if value.startswith("/") and not value.startswith("//") else "/"


@router.get("/login")
async def login_page(request: Request, next: str = "/"):
    """Render the sign-in form, or redirect an existing session to the dashboard."""
    if read_session(request):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(
        request,
        "login.html",
        {
            "next": next,
            "error": None,
            "lang": resolve_lang(request),
            "languages": i18n.available_languages(),
            "js_i18n": i18n.js_catalog(resolve_lang(request)),
            "remember_days": settings.session_remember_age // 86400,
        },
        headers={"Cache-Control": "no-store"},
    )


# Form fields have defaults rather than being required. FastAPI rejects an
# empty required field before the form can show a useful prompt, returning a
# JSON "Field required" response instead. An empty value is an ordinary user
# error, so the form should handle it rather than the protocol layer.
@router.post("/login")
async def login_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    remember: str = Form(""),
    next: str = Form("/"),
):
    """
    Verify credentials and issue a session cookie.

    Check the lockout before verifying the password; otherwise it would save
    no work, because password-hash verification is the expensive part.
    """
    address = client_ip(request)
    if not address:
        return JSONResponse({"error": "Invalid client address"}, status_code=400)

    waiting = loginguard.wait_seconds(address)
    if waiting:
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "next": next,
                "error": "Too many attempts. Wait %d s" % waiting,
                "lang": resolve_lang(request),
                "languages": i18n.available_languages(),
                "js_i18n": i18n.js_catalog(resolve_lang(request)),
                "remember_days": settings.session_remember_age // 86400,
            },
            status_code=429,
        )

    user = authenticate(username, password)
    if user is None:
        delay = loginguard.register_miss(address)
        log_audit(username, "Failed sign-in",
                  "pause %d s" % delay if delay else "", ip=address)
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "next": next,
                "error": "Invalid username or password",
                "lang": resolve_lang(request),
                "languages": i18n.available_languages(),
                "js_i18n": i18n.js_catalog(resolve_lang(request)),
                "remember_days": settings.session_remember_age // 86400,
            },
            status_code=401,
        )
    loginguard.register_success(address)

    if settings.otp_auth_enabled and not is_trusted_client(request):
        challenge_id = otp.new_login_challenge(int(user["id"]), address)
        challenge_token = _otp_challenge_serializer.dumps({
            "challenge": challenge_id,
            "epoch": int(session_epoch(user["id"])),
            "remember": form_bool(remember) == 1,
            "next": _safe_next(next),
        })
        response = RedirectResponse(
            "/login/otp", status_code=303, headers={"Cache-Control": "no-store"})
        response.set_cookie(
            otp.CHALLENGE_COOKIE,
            challenge_token,
            max_age=max(600, settings.otp_code_ttl_seconds + 300),
            httponly=True,
            samesite="lax",
            secure=settings.cookie_secure,
            path="/",
        )
        log_audit(user["username"], "Password accepted; OTP required", ip=address)
        return response

    target = _safe_next(next)
    response = RedirectResponse(target, status_code=303,
                                headers={"Cache-Control": "no-store"})
    long = form_bool(remember) == 1
    set_session_cookie(response, make_session_token(user, long), long)
    log_audit(user["username"], "Signed in",
              "Remember me" if long else "", ip=address)
    return response


@router.get("/login/otp")
async def login_otp_page(request: Request):
    """Choose a verified delivery channel before requesting the OTP."""
    if not settings.otp_auth_enabled:
        response = RedirectResponse("/login", status_code=303)
        _clear_otp_cookie(response)
        return response
    state = _otp_challenge(request)
    if not state:
        response = RedirectResponse("/login", status_code=303)
        _clear_otp_cookie(response)
        return response
    _data, challenge, user = state
    deliveries = otp.available_deliveries(int(user["id"]))
    return templates.TemplateResponse(
        request,
        "login_otp.html",
        {
            "lang": resolve_lang(request),
            "languages": i18n.available_languages(),
            "js_i18n": i18n.js_catalog(resolve_lang(request)),
            "deliveries": deliveries,
            "error": (None if deliveries else
                      "No verified delivery channel is available; use a recovery code"),
            "sent": bool(challenge["code_hash"]),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/login/otp/send")
async def login_otp_send(request: Request, delivery: str = Form("")):
    if not settings.otp_auth_enabled:
        response = RedirectResponse("/login", status_code=303)
        _clear_otp_cookie(response)
        return response
    state = _otp_challenge(request)
    if not state:
        response = RedirectResponse("/login", status_code=303)
        _clear_otp_cookie(response)
        return response
    _data, challenge, user = state
    address = client_ip(request)
    try:
        otp.issue_code(challenge["id"], int(user["id"]), "login", delivery)
    except otp.OTPRateLimited:
        error = "Too many attempts. Wait before requesting another code"
        status_code = 429
    except otp.OTPError:
        error = "Could not send an OTP code. Check the configured delivery channels"
        status_code = 400
    else:
        log_audit(user["username"], "OTP code sent", delivery, ip=address)
        error = None
        status_code = 200
    return templates.TemplateResponse(
        request,
        "login_otp.html",
        {
            "lang": resolve_lang(request),
            "languages": i18n.available_languages(),
            "js_i18n": i18n.js_catalog(resolve_lang(request)),
            "deliveries": otp.available_deliveries(int(user["id"])),
            "error": error,
            "sent": status_code == 200 or bool(challenge["code_hash"]),
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


@router.post("/login/otp")
async def login_otp_verify(
        request: Request, code: str = Form(""), recovery_code: str = Form("")):
    if not settings.otp_auth_enabled:
        response = RedirectResponse("/login", status_code=303)
        _clear_otp_cookie(response)
        return response
    state = _otp_challenge(request)
    if not state:
        response = RedirectResponse("/login", status_code=303)
        _clear_otp_cookie(response)
        return response
    data, challenge, user = state
    address = client_ip(request)
    if not address:
        return JSONResponse({"error": "Invalid client address"}, status_code=400)
    if not challenge["code_hash"] and not recovery_code.strip():
        return templates.TemplateResponse(
            request, "login_otp.html",
            {
                "lang": resolve_lang(request), "languages": i18n.available_languages(),
                "js_i18n": i18n.js_catalog(resolve_lang(request)),
                "deliveries": otp.available_deliveries(int(user["id"])),
                "error": "Request a code before entering it", "sent": False,
            },
            status_code=400, headers={"Cache-Control": "no-store"},
        )

    recovery_used = False
    if recovery_code.strip():
        try:
            recovery_used = otp.verify_recovery_code(
                int(user["id"]), recovery_code[:128], address)
            if recovery_used:
                result = ("ok" if otp.consume_login_challenge(
                    challenge["id"], int(user["id"])) else "expired")
                if result == "ok":
                    otp.clear_rate_failures(int(user["id"]), address)
            else:
                result = otp.record_challenge_failure(
                    challenge["id"], int(user["id"]), address,
                    record_rate_failure=False)
        except otp.OTPRateLimited:
            result = "locked"
    else:
        try:
            result = otp.verify_code(
                challenge["id"], int(user["id"]), code[:128], address)
        except otp.OTPRateLimited:
            result = "locked"

    if result != "ok":
        if result in ("locked", "expired"):
            response = templates.TemplateResponse(
                request, "login_otp.html",
                {
                    "lang": resolve_lang(request), "languages": i18n.available_languages(),
                    "js_i18n": i18n.js_catalog(resolve_lang(request)),
                    "deliveries": otp.available_deliveries(int(user["id"])),
                    "error": "Too many attempts or challenge expired", "sent": False,
                },
                status_code=429, headers={"Cache-Control": "no-store"},
            )
            _clear_otp_cookie(response)
            return response
        status_code = 401
        log_audit(user["username"], "Failed OTP verification", ip=address)
        return templates.TemplateResponse(
            request, "login_otp.html",
            {
                "lang": resolve_lang(request), "languages": i18n.available_languages(),
                "js_i18n": i18n.js_catalog(resolve_lang(request)),
                "deliveries": otp.available_deliveries(int(user["id"])),
                "error": "Invalid code",
                "sent": True,
            },
            status_code=status_code, headers={"Cache-Control": "no-store"},
        )

    if address:
        from ..loginguard import register_success

        register_success(address)
    target = _safe_next(str(data.get("next") or "/"))
    remember = bool(data.get("remember"))
    response = RedirectResponse(target, status_code=303,
                                headers={"Cache-Control": "no-store"})
    set_session_cookie(
        response, make_session_token(user, remember, otp_verified=True), remember)
    _clear_otp_cookie(response)
    log_audit(user["username"], "Signed in with OTP",
              "Recovery code" if recovery_used else challenge["delivery"], ip=address)
    return response


@router.get("/lang/{code}")
async def switch_language(request: Request, code: str, next: str = "/"):
    """
    Switch the interface language.

    Save the preference in the database so it follows the administrator
    between browsers, and in a cookie so the sign-in page uses it too.
    """
    lang = i18n.normalize_lang(code)
    user = read_session(request)
    if user:
        execute("UPDATE users SET lang = ? WHERE id = ?", (lang, user["id"]))

    target = next if next.startswith("/") and not next.startswith("//") else "/"
    response = RedirectResponse(target, status_code=303)
    response.set_cookie(
        LANG_COOKIE,
        lang,
        max_age=60 * 60 * 24 * 365,
        httponly=False,
        samesite="lax",
    )
    return response

@router.get("/logout")
async def logout(request: Request):
    """Sign out by clearing the session cookie."""
    user = read_session(request)
    response = RedirectResponse("/login", status_code=303)
    clear_session_cookie(response)
    _clear_otp_cookie(response)
    if user:
        log_audit(user["username"], "Signed out", ip=client_ip(request))
    return response


def _diagnostics() -> dict[str, object]:
    """
    Information about the running instance.

    These details identify which copy of the application is running. A common
    source of confusion is starting the server from an older project folder.
    """
    import platform
    import sys

    from .. import __version__
    from ..actions import list_actions
    from ..config import BASE_DIR, settings
    from ..mikrotik import MikroTik

    # RouterOS upgrade actions require methods introduced in version 1.1.
    required = ("update_info", "wait_until_back", "routerboard_info")
    missing = [name for name in required if not hasattr(MikroTik, name)]

    from .. import disk, monitor

    space = disk.free_space()
    parts = disk.sizes()
    uptime_seconds = max(0, int(monotonic() - _PROCESS_STARTED_MONOTONIC))
    days, remainder = divmod(uptime_seconds, 86_400)
    hours, remainder = divmod(remainder, 3_600)
    minutes, seconds = divmod(remainder, 60)
    uptime_parts = []
    if days:
        uptime_parts.append(f"{days}d")
    if hours or days:
        uptime_parts.append(f"{hours}h")
    if minutes or hours or days:
        uptime_parts.append(f"{minutes}m")
    if not uptime_parts:
        uptime_parts.append(f"{seconds}s")

    return {
        "version": __version__,
        "process_started_at": _PROCESS_STARTED_AT.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "process_uptime": " ".join(uptime_parts),
        "sqlite_version": sqlite3.sqlite_version,
        # If the panel's disk fills, SQLite writes, syslog reception, and
        # backups all stop working.
        "disk": {
            "free": disk.human(space["free"]),
            "total": disk.human(space["total"]),
            "percent": disk.percent_free(),
            "db": disk.human(parts["db"]),
            "backups": disk.human(parts["backups"]),
            "low": disk.low(),
        },
        "base_dir": str(BASE_DIR),
        "db_path": str(settings.db_path),
        "python": f"{platform.python_version()} ({sys.executable})",
        "actions": [a.label for a in list_actions()],
        "missing_methods": missing,
        "admin_networks": settings.admin_networks_raw,
        "monitor": {
            "enabled": settings.monitor_enabled,
            "method": settings.monitor_probe_method,
            "interval": settings.monitor_interval,
            "full_interval": settings.monitor_full_interval,
            "threshold": settings.monitor_fail_threshold,
            "probe_timeout": settings.monitor_probe_timeout,
            "workers": settings.monitor_workers,
            **monitor.state,
        },
        "latency": {
            "enabled": settings.latency_enabled,
            "targets": settings.latency_targets,
            "ping_gateway": settings.latency_ping_gateway,
            "count": settings.latency_count,
            # Number of devices with custom targets on their detail pages.
            "custom": (
                query("SELECT COUNT(*) AS c FROM devices WHERE latency_targets <> ''")[0]["c"]
            ),
        },
    }


def _users_context(request: Request | None = None) -> dict[str, object]:
    """Build the user-list, permissions, and scope data for Access settings."""
    from .. import permissions
    from ..config import settings

    users = query(
        "SELECT id, username, is_active, created_at, permissions, scope_all "
        "FROM users ORDER BY username"
    )
    rows = []
    for row in users:
        data = dict(row)
        data["perm_set"] = permissions.parse(row["permissions"])
        data["groups"] = {r["group_id"] for r in query(
            "SELECT group_id FROM user_groups WHERE user_id = ?", (row["id"],))}
        data["devices"] = {r["device_id"] for r in query(
            "SELECT device_id FROM user_devices WHERE user_id = ?", (row["id"],))}
        rows.append(data)

    return {
        "users": rows,
        "permission_list": permissions.all_permissions(),
        "permission_full": permissions.FULL,
        "presets": permissions.PRESETS,
        "preset_labels": permissions.PRESET_LABELS,
        "all_groups": query("SELECT id, name FROM groups ORDER BY name COLLATE NOCASE"),
        "all_devices": query(
            "SELECT id, name, host FROM devices ORDER BY name COLLATE NOCASE"),
        "invites": invites.listing(),
        # Invitations use the panel address, not the public status URL.
        # By default, reuse the address currently serving this request.
        "invite_base": settings.panel_base_url or (
            str(request.base_url).rstrip("/") if request is not None else ""),
        "invite_hours": invites.DEFAULT_HOURS,
        "fresh_invite": "",
    }


#: Settings tabs: key, label, subtitle, and required permission.
#:
#: Settings used to be one long page mixing users, polling intervals,
#: reference lists, and diagnostics. These sections serve different needs
#: and are visited at different frequencies.
SETTINGS_TABS: tuple[dict[str, str], ...] = (
    {"key": "access", "name": "Access", "need": "settings.view",
     "sub": "Who signs in to the panel and what they may do"},
    {"key": "collect", "name": "Data collection", "need": "settings.view",
     "sub": "How often the panel polls the sites and what it measures"},
    {"key": "operations", "name": "Backups & updates", "need": "settings.view",
     "sub": "Preferred backup formats and controls for sensitive exports"},
     {"key": "alerts", "name": "Notifications", "need": "alerts.view",
     "sub": "Rules and delivery. What is firing right now is on the monitoring page"},
    {"key": "reference", "name": "Reference lists", "need": "settings.view",
     "sub": "The lists the panel uses to recognise hardware and operators"},
    {"key": "system", "name": "System", "need": "settings.view",
     "sub": "Demo mode, program details and security advice"},
)

#: Which preference groups belong on each tab. The form submits its own
#: group names alongside values, so it does not change unrelated fields.
TAB_PREFS: dict[str, tuple[str, ...]] = {
    "collect": ("Monitoring", "Latency and loss", "Traffic", "Operators",
                "Retention"),
    "alerts": ("Notifications",),
    "system": ("Interface",),
    "operations": ("Backups", "Updates"),
}


def _tab_allowed(user: dict, tab: dict) -> bool:
    return permissions.has(user, tab["need"])


def _render_tab(tab: str, request: Request, user: dict,
                message: str | None = None, error: str | None = None, **extra):
    """
    Render a settings tab, loading only the data it needs.

    Only the Access tab needs the device-scope lists and permission details;
    loading them for every tab would do needless work.

    The route checks permissions. Any signed-in user may change their own
    password, even without permission to view the general settings.
    """
    known = {item["key"]: item for item in SETTINGS_TABS}
    current = known.get(tab) or known["access"]

    context: dict[str, object] = {
        "tab": current["key"],
        "tab_title": current["name"],
        "tab_sub": current["sub"],
        "tabs": [item for item in SETTINGS_TABS if _tab_allowed(user, item)],
        "message": message,
        "error": error,
    }
    if current["key"] == "access" and not permissions.has(user, "settings.view"):
        context["tabs"] = [{"key": "access", "name": "Account security"}]

    groups = TAB_PREFS.get(current["key"])
    if groups:
        context["pref_groups"] = prefs.form(groups)

    if current["key"] == "access":
        channel_state = otp.user_channels(int(user["id"]))
        context.update({
            "otp_channels": channel_state,
            "otp_recovery_remaining": otp.recovery_codes_remaining(int(user["id"])),
            "otp_auth_enabled": settings.otp_auth_enabled,
            "otp_provider_ready": {
                "email": bool(settings.otp_smtp_host and settings.otp_smtp_from),
                "telegram": otp.telegram_provider_ready(),
            },
            "otp_telegram_enabled": settings.otp_telegram_enabled,
            "otp_telegram_bot_available": bool(notify.first_telegram_bot_token()),
            "otp_recovery_codes": [],
        })
        # Only users allowed to view settings may see the account list.
        context.update(_users_context(request) if permissions.has(user, "settings.view")
                       else {"users": [], "permission_list": [],
                             "permission_full": permissions.FULL, "presets": {},
                             "preset_labels": {}, "all_groups": [], "all_devices": [],
                             "invites": [], "fresh_invite": "", "invite_base": "",
                             "invite_hours": invites.DEFAULT_HOURS})
    elif current["key"] == "collect":
        context["diag"] = _diagnostics()
    elif current["key"] == "alerts":
        from .alerts import config_context

        context.update(config_context(resolve_lang(request, user)))
    elif current["key"] == "reference":
        context["vendors"] = vendors.state()
        context["local_operators"] = operator.local_mappings()
        context["unknown_operators"] = operator.unknown_names()
        context["operator_colors"] = operator.COLORS
        context["local_models"] = model_aliases.local_mappings()
        context["unknown_models"] = model_aliases.unknown_models()
    elif current["key"] == "system":
        context["diag"] = _diagnostics()

    context.update(extra)
    response = render(f"settings/{current['key']}.html", request, user,
                      active="settings", **context)
    if current["key"] == "access":
        response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/settings")
async def settings_page(user=Depends(require("settings.view"))):
    """Настройки без вкладки: уводим на первую доступную."""
    for item in SETTINGS_TABS:
        if _tab_allowed(user, item):
            return RedirectResponse(f"/settings/{item['key']}", status_code=303)
    raise Forbidden()


@router.get("/settings/alerts")
async def settings_alerts(request: Request, user=Depends(current_user)):
    """
    Вкладка порогов. Своё право, объявлена раньше общей.

    Пороги закрыты правом `alerts.view`, а не правом видеть настройки:
    так было, когда они жили отдельной страницей, и переезд не повод
    отбирать доступ у того, кому его выдали.
    """
    if not permissions.has(user, "alerts.view"):
        raise Forbidden()
    return _render_tab("alerts", request, user)


@router.get("/settings/access")
async def settings_access(request: Request, user=Depends(current_user)):
    """Show the signed-in user's own password and OTP settings."""
    return _render_tab("access", request, user)


@router.get("/settings/{tab}")
async def settings_tab(request: Request, tab: str,
                       user=Depends(require("settings.view"))):
    """Вкладка настроек. Каждая со своим адресом, на неё можно дать ссылку."""
    known = {item["key"]: item for item in SETTINGS_TABS}
    if tab not in known:
        return RedirectResponse("/settings", status_code=303)
    if not _tab_allowed(user, known[tab]):
        raise Forbidden()
    return _render_tab(tab, request, user)


@router.post("/settings/otp/channels")
async def save_otp_channels(
        request: Request,
        email: str = Form(""),
        telegram_chat_id: str = Form(""),
        current_password: str = Form(""),
        user=Depends(current_user)):
    """Set this account's OTP destinations; changed addresses need reverification."""
    if authenticate(user["username"], current_password) is None:
        return _render_tab("access", request, user,
                           error="The current password is wrong")
    try:
        otp.save_channels(int(user["id"]), email, telegram_chat_id)
    except otp.OTPError as exc:
        return _render_tab("access", request, user, error=str(exc))
    log_audit(user["username"], "OTP delivery destinations updated",
              ip=client_ip(request))
    return _render_tab("access", request, user,
                       message="OTP delivery destinations saved; verify each channel")


@router.post("/settings/otp/channels/{channel}/send")
async def send_otp_channel_verification(
        request: Request, channel: str, user=Depends(current_user)):
    if channel not in {"email", "telegram"}:
        raise Forbidden("Unknown OTP channel")
    channels = otp.user_channels(int(user["id"]))
    destination = (channels["email"] if channel == "email"
                   else channels["telegram_chat_id"])
    verified = channels[f"{channel}_verified"]
    provider_ready = (
        bool(settings.otp_smtp_host and settings.otp_smtp_from)
        if channel == "email" else otp.telegram_provider_ready()
    )
    if not destination or verified or not provider_ready:
        return _render_tab("access", request, user,
                           error="Set a destination and configure its delivery provider first")
    purpose = f"verify_{channel}"
    challenge_id = otp.new_verification_challenge(
        int(user["id"]), purpose, client_ip(request))
    try:
        otp.issue_code(challenge_id, int(user["id"]), purpose, channel)
    except otp.OTPRateLimited:
        return _render_tab("access", request, user,
                           error="Too many attempts. Wait before requesting another code")
    except otp.OTPError as exc:
        return _render_tab("access", request, user,
                           error=(str(exc) if channel == "telegram"
                                  else "Could not send the verification code"))
    log_audit(user["username"], "OTP channel verification sent", channel,
              ip=client_ip(request))
    return _render_tab("access", request, user,
                       message=f"Verification code sent to the {channel} destination")


@router.post("/settings/otp/channels/{channel}/verify")
async def verify_otp_channel(
        request: Request, channel: str, code: str = Form(""),
        user=Depends(current_user)):
    if channel not in {"email", "telegram"}:
        raise Forbidden("Unknown OTP channel")
    purpose = f"verify_{channel}"
    challenge = query_one(
        "SELECT id FROM otp_challenges WHERE user_id=? AND purpose=? "
        "AND consumed_at IS NULL ORDER BY created_at DESC LIMIT 1",
        (user["id"], purpose),
    )
    try:
        result = ("expired" if not challenge else otp.verify_code(
            challenge["id"], int(user["id"]), code[:128], client_ip(request), purpose))
    except otp.OTPRateLimited:
        result = "locked"
    if result != "ok":
        return _render_tab(
            "access", request, user,
            error=("Too many attempts or verification expired"
                   if result in ("locked", "expired") else "Invalid verification code"),
        )
    column = "email_verified" if channel == "email" else "telegram_verified"
    execute(f"UPDATE otp_user_channels SET {column}=1 WHERE user_id=?", (user["id"],))
    log_audit(user["username"], "OTP delivery channel verified", channel,
              ip=client_ip(request))
    return _render_tab("access", request, user,
                       message="OTP delivery channel verified")


@router.post("/settings/otp/recovery/regenerate")
async def regenerate_otp_recovery_codes(
        request: Request, current_password: str = Form(""),
        user=Depends(current_user)):
    if authenticate(user["username"], current_password) is None:
        return _render_tab("access", request, user,
                           error="The current password is wrong")
    channels = otp.user_channels(int(user["id"]))
    if not (channels["email_verified"] or channels["telegram_verified"]):
        return _render_tab("access", request, user,
                           error="Verify an OTP delivery channel first")
    codes = otp.generate_recovery_codes(int(user["id"]))
    log_audit(user["username"], "OTP recovery codes regenerated",
              ip=client_ip(request))
    return _render_tab("access", request, user,
                       message="Save these recovery codes now; they will not be shown again",
                       otp_recovery_codes=codes)


@router.post("/settings/password")
async def change_password(
    request: Request,
    old_password: str = Form(""),
    new_password: str = Form(""),
    new_password2: str = Form(""),
    user=Depends(current_user),
):
    """Смена собственного пароля."""
    error = message = None

    if authenticate(user["username"], old_password) is None:
        error = "The current password is wrong"
    elif len(new_password) < 6:
        error = "The new password must be at least 6 characters"
    elif new_password != new_password2:
        error = "The new passwords do not match"
    else:
        execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(new_password), user["id"]))
        # Прочие входы завершаются: сменить пароль обычно и означает
        # «выгнать того, кто мог его знать»
        end_sessions(user["id"])
        log_audit(user["username"], "Password changed", ip=client_ip(request))
        message = "Password changed, existing sessions on other devices have been ended"

    # Пароль меняет себе кто угодно, а список учётных записей на этой странице
    # видит только тот, кому положено видеть настройки: иначе ответ на смену
    # пароля показал бы чужие учётки тому, кто их не видит на самой странице.
    extra: dict[str, object] = {}
    if permissions.has(user, "settings.view"):
        extra = _users_context(request)
    else:
        extra = {"users": [], "permission_list": [], "permission_full": permissions.FULL,
                 "presets": {}, "preset_labels": {}, "all_groups": [], "all_devices": []}

    return _render_tab("access", request, user, message, error)


@router.post("/settings/users")
async def add_user(
    request: Request,
    new_username: str = Form(""),
    password: str = Form(""),
    user=Depends(require("users.manage")),
):
    """Добавить ещё одного администратора."""
    error = message = None
    new_username = new_username.strip()
    if not new_username:
        error = "Enter a user name"
    elif len(password) < 6:
        error = "The password must be at least 6 characters"
    else:
        try:
            execute(
                # Права по умолчанию пустые: новый человек ничего не может,
                # пока ему явно не выдали. Обратное было бы опасным сюрпризом.
                "INSERT INTO users (username, password_hash, created_at, permissions)"
                " VALUES (?,?,?,'')",
                (new_username, hash_password(password), utcnow()),
            )
            log_audit(user["username"], "Administrator added", new_username, ip=client_ip(request))
            message = i18n.translate(
                "User %(p0)s added", resolve_lang(request, user), p0=new_username)
        except Exception:  # noqa: BLE001 — почти всегда это дубликат имени
            error = "A user with this name already exists"

    return _render_tab("access", request, user, message, error)


@router.post("/settings/invites")
async def create_invite(request: Request, note: str = Form(""),
                        hours: int = Form(invites.DEFAULT_HOURS),
                        user=Depends(require("users.manage"))):
    """Выписать приглашение по ссылке."""
    token = invites.create(note, hours, user["username"])
    # В журнале только пометка, для кого. Сам токен это пароль от входа
    # в систему, и в истории действий ему не место
    log_audit(user["username"], "Invitation created", note.strip() or "no note",
              f"expires in {hours} h", client_ip(request))

    return _render_tab("access", request, user,
                       "Invitation created, copy the link", fresh_invite=token)


@router.post("/settings/invites/{invite_id}/revoke")
async def revoke_invite(request: Request, invite_id: int,
                        user=Depends(require("users.manage"))):
    """Отозвать неиспользованное приглашение."""
    row = invites.revoke(invite_id)
    message = error = None
    if row:
        log_audit(user["username"], "Invitation revoked",
                  str(row["note"]) or "no note", ip=client_ip(request))
        message = "Invitation revoked"
    else:
        error = "Invitation not found"

    return _render_tab("access", request, user, message, error)


def _invite_page(request: Request, token: str, error: str | None = None,
                 status_code: int = 200):
    """Страница регистрации по приглашению. Общая для GET и неудачного POST."""
    lang = resolve_lang(request)
    invite = invites.find(token)
    return templates.TemplateResponse(
        request,
        "invite.html",
        {
            "lang": lang,
            "languages": i18n.available_languages(),
            "js_i18n": i18n.js_catalog(lang),
            "invite": invite,
            "token": token,
            "error": error,
        },
        status_code=status_code if invite else 404,
    )


@router.get("/invite/{token}")
async def invite_page(request: Request, token: str):
    """
    Регистрация по приглашению.

    Страница живёт внутри панели, а не в открытой части: ограничение по
    сетям на неё распространяется. Ссылка, улетевшая не туда, бесполезна
    тому, кто не попал в доверенную сеть, и это ровно тот запас прочности,
    которого не даёт один только секретный адрес.
    """
    if read_session(request):
        # Уже вошедшему регистрироваться незачем, а второй аккаунт себе
        # он бы завёл случайно
        return RedirectResponse("/", status_code=303)
    return _invite_page(request, token)


@router.post("/invite/{token}")
async def invite_submit(request: Request, token: str,
                        username: str = Form(""), password: str = Form(""),
                        password2: str = Form("")):
    """
    Создать учётную запись по приглашению и сразу впустить.

    Прав у неё нет ни одного. Регистрация это «человек завёл вход»,
    а не «человек получил доступ»: галочки выдаются руками, после.
    """
    invite = invites.find(token)
    if invite is None:
        return _invite_page(request, token, status_code=404)

    username = username.strip()
    if not username:
        return _invite_page(request, token, "Enter a user name", 400)
    if len(password) < 6:
        return _invite_page(request, token, "The password must be at least 6 characters", 400)
    if password != password2:
        return _invite_page(request, token, "The passwords do not match", 400)
    if query_one("SELECT id FROM users WHERE username = ?", (username,)):
        return _invite_page(request, token, "That name is already taken", 400)

    address = client_ip(request)
    execute(
        "INSERT INTO users (username, password_hash, created_at, permissions)"
        " VALUES (?,?,?,'')",
        (username, hash_password(password), utcnow()),
    )
    invites.consume(token, username, address)
    log_audit(username, "Signed up by invitation",
              str(invite["note"]) or "no note",
              i18n.translate("Invited by: %(p0)s", resolve_lang(request),
                             p0=invite["created_by"]), address)

    user = query_one("SELECT * FROM users WHERE username = ?", (username,))
    response = RedirectResponse("/", status_code=303)
    set_session_cookie(response, make_session_token(dict(user)))
    log_audit(username, "Signed in", ip=address)
    return response


@router.post("/settings/users/{user_id}/permissions")
async def save_permissions(request: Request, user_id: int,
                           user=Depends(require("users.manage"))):
    """
    Сохранить права и область видимости пользователя.

    Себе права урезать нельзя. Иначе первым же неверным нажатием можно
    запереть себя снаружи, и чинить придётся правкой базы на сервере.
    """
    from .. import permissions

    form = await request.form()
    error = message = None

    if user_id == user["id"]:
        error = "You cannot change your own rights"
    else:
        target = query_one("SELECT username FROM users WHERE id = ?", (user_id,))
        if target is None:
            error = "User not found"
        else:
            keys = form.getlist("perm")
            scope_all = form.get("scope_all") == "1"
            permissions.save(
                user_id,
                keys,
                scope_all,
                [int(g) for g in form.getlist("group")],
                [int(d) for d in form.getlist("device")],
            )
            log_audit(user["username"], "Rights changed", target["username"],
                      ", ".join(sorted(keys)) or "no rights", ip=client_ip(request))
            message = i18n.translate(
                "Rights saved for user %(p0)s", resolve_lang(request, user),
                p0=target["username"])

    return _render_tab("access", request, user, message, error)


@router.post("/settings/users/{user_id}/password")
async def reset_user_password(request: Request, user_id: int,
                              password: str = Form(""),
                              user=Depends(require("users.manage"))):
    """
    Задать другому администратору новый пароль.

    Старый при этом не спрашивается: смысл сброса в том, что человек
    свой пароль как раз и не помнит. Право `users.manage` и так позволяет
    завести нового администратора с полными правами, так что ничего
    сверх этого сброс не даёт.

    Себе пароль так менять нельзя, для этого есть форма выше, и она
    спрашивает текущий. Разница не формальная: перехваченная сессия
    не должна давать возможность сменить пароль и закрепиться в панели,
    не зная прежнего.

    Все прежние входы этого человека завершаются. Сброшенный пароль,
    после которого чужая вкладка продолжает работать, бесполезен.
    """
    error = message = None
    target = query_one("SELECT id, username FROM users WHERE id = ?", (user_id,))

    if user_id == user["id"]:
        error = "Change your own password in the form above: it asks for the current one"
    elif target is None:
        error = "User not found"
    elif len(password) < 6:
        error = "The password must be at least 6 characters"
    else:
        execute("UPDATE users SET password_hash = ? WHERE id = ?",
                (hash_password(password), user_id))
        end_sessions(user_id)
        log_audit(user["username"], "Administrator password reset",
                  str(target["username"]), "existing sessions ended", client_ip(request))
        message = i18n.translate(
            "Password for user %(p0)s was changed; existing sessions were ended",
            resolve_lang(request, user), p0=target["username"])

    return _render_tab("access", request, user, message, error)


@router.post("/settings/users/{user_id}/delete")
async def delete_user(request: Request, user_id: int,
                      user=Depends(require("users.manage"))):
    """Удалить администратора (себя удалить нельзя, последнего — тоже)."""
    error = message = None
    total = query("SELECT id FROM users")
    if user_id == user["id"]:
        error = "You cannot delete your own account"
    elif len(total) <= 1:
        error = "You cannot delete the only administrator"
    else:
        execute("DELETE FROM users WHERE id = ?", (user_id,))
        log_audit(user["username"], "Administrator removed", str(user_id), ip=client_ip(request))
        message = "User deleted"

    return _render_tab("access", request, user, message, error)


@router.post("/settings/operators")
async def name_operator(request: Request,
                        needle: str = Form(""),
                        name: str = Form(""),
                        color: str = Form("slate"),
                        user=Depends(require("devices.edit"))):
    """
    Назвать оператора по-человечески.

    Реестр отдаёт `RU-DANCER-20120101`, и в таблице это ничего не
    говорит. Правило запоминается в данных, поэтому обновление панели
    его не затрёт, и сразу применяется ко всем точкам этого провайдера.
    """
    operator.save_local(needle, name, color)
    touched = operator.rename_known()
    if name.strip():
        log_audit(user["username"], "Operator named", needle.strip(),
                  f"{name.strip()}, devices: {touched}", ip=client_ip(request))
        message = i18n.translate(
            "Operator %(p0)s is now named %(p1)s", resolve_lang(request, user),
            p0=needle.strip(), p1=name.strip())
    else:
        log_audit(user["username"], "Operator name removed", needle.strip(),
                  "", ip=client_ip(request))
        message = i18n.translate(
            "Local name for %(p0)s removed", resolve_lang(request, user),
            p0=needle.strip())

    return _render_tab("reference", request, user, message)


@router.post("/settings/models")
async def name_model(request: Request,
                     model: str = Form(""),
                     alias: str = Form(""),
                     remove: str = Form(""),
                     user=Depends(require("devices.edit"))):
    """Store a local exact board-name alias without changing device data."""
    model = model.strip()
    alias = alias.strip()
    if not model:
        return _render_tab(
            "reference", request, user,
            error="Enter the original model name.",
        )

    removing = remove == "1"
    if removing:
        alias = ""
    model_aliases.save_local(model, alias)
    if alias:
        log_audit(user["username"], "Model alias set", model,
                  alias, client_ip(request))
        message = i18n.translate(
            "Model %(p0)s is now displayed as %(p1)s", resolve_lang(request, user),
            p0=model, p1=alias)
    else:
        log_audit(user["username"], "Model alias removed", model,
                  "", client_ip(request))
        message = i18n.translate(
            "Local model name removed for %(p0)s", resolve_lang(request, user),
            p0=model)
    return _render_tab("reference", request, user, message)


def _back(request: Request, target: str) -> RedirectResponse:
    """Вернуться на ту же страницу, а не на общую. Свои страницы, чужие нет."""
    if not target.startswith("/") or target.startswith("//"):
        target = "/settings"
    return RedirectResponse(target, status_code=303)


@router.post("/demo/on")
async def demo_on(request: Request, next: str = Form("/settings"),
                  user=Depends(require("users.manage"))):
    """
    Включить режим витрины для этого браузера.

    Именно для браузера, а не для панели: остальные в это время работают
    с настоящими данными и ничего не замечают. Режим нужен тому, кто
    снимает экран, и мешать всем ради этого незачем.
    """
    response = _back(request, next)
    response.set_cookie(demo.COOKIE, "1", max_age=demo.HOURS * 3600,
                        httponly=True, samesite="lax")
    log_audit(user["username"], "Demo mode turned on", "",
              f"for {demo.HOURS} h", ip=client_ip(request))
    return response


@router.post("/demo/off")
async def demo_off(request: Request, next: str = Form("/settings"),
                   user=Depends(current_user)):
    """
    Выключить режим витрины.

    Право здесь не нужно: выключение возвращает настоящие данные тому,
    кто их и так видит, а запертый в витрине человек это просто
    неудобство на ровном месте.
    """
    response = _back(request, next)
    response.delete_cookie(demo.COOKIE)
    return response


@router.post("/settings/prefs")
async def save_prefs(request: Request, user=Depends(require("users.manage"))):
    """
    Сохранить ходовые настройки, заданные в панели.

    Применяются сразу: и монитор, и ночная уборка читают значения каждый
    раз, а не запоминают их при старте. Перезапуск нужен только тому,
    что живёт в `.env`.
    """
    form = await request.form()

    # Форма стоит на нескольких вкладках и присылает названия своих
    # разделов. Без них выключенный флажок с чужой вкладки выглядел бы
    # как снятый: браузер невыбранный флажок не отправляет вовсе.
    sent = set(form.getlist("pref_group"))
    tab = str(form.get("tab") or "collect")

    values = {}
    for field in prefs.FIELDS:
        if sent and field.group not in sent:
            continue
        if field.kind == "bool":
            values[field.key] = "1" if form.get(field.key) else "0"
        elif field.key in form:
            values[field.key] = form.get(field.key)

    touched = prefs.save(values, user["username"])
    message = (
        i18n.translate("Settings saved and are already in effect: %(p0)s",
                       resolve_lang(request, user), p0=", ".join(touched))
        if touched else "Nothing to change"
    )
    return _render_tab(tab, request, user, message)


@router.post("/settings/prefs/reset")
async def reset_prefs(request: Request, user=Depends(require("users.manage"))):
    """Вернуться к тому, что написано в `.env`."""
    removed = prefs.reset(user["username"])
    return _render_tab("system", request, user,
                       i18n.translate(
                           "Settings are read from .env again; cleared: %(p0)s",
                           resolve_lang(request, user), p0=removed))


@router.post("/settings/vendors")
async def update_vendors(request: Request, user=Depends(require("users.manage"))):
    """
    Скачать реестры IEEE, чтобы клиенты определялись по MAC.

    Встроенного списка хватает на частое железо, но у мелких
    производителей блоки короче и в него они не попадают. Скачанное
    ложится рядом с базой и переживает обновление панели.
    """
    try:
        count = vendors.update()
    except Exception as exc:  # noqa: BLE001 - причину показываем человеку
        lang = resolve_lang(request, user)
        reason = str(exc)
        if reason == "No IEEE registry responded":
            reason = i18n.translate(reason, lang)
        return _render_tab("reference", request, user, None,
                           i18n.translate(
                                "Vendor database did not update: %(p0)s",
                                lang, p0=reason))

    log_audit(user["username"], "Vendor database updated", "",
              f"records: {count}", ip=client_ip(request))
    return _render_tab("reference", request, user,
                       i18n.translate(
                           "Vendor database updated, records: %(p0)s",
                           resolve_lang(request, user), p0=count))
