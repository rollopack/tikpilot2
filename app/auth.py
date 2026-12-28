"""Administrator authentication and session handling.

A session is a signed cookie (itsdangerous) containing the user's ID and
name. No session table is needed: the signature cannot be forged without
SECRET_KEY, and the lifetime is checked against its timestamp.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException, Request, status
from fastapi.responses import RedirectResponse
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from .config import settings
from .crypto import verify_password
from .database import execute_changes, query_one

_serializer = URLSafeTimedSerializer(settings.secret_key, salt="tikpilot-session")


# ------------------------------------------------------------------- checks
def authenticate(username: str, password: str) -> dict[str, Any] | None:
    """Verify a username/password pair and return the user, or None."""
    row = query_one(
        "SELECT id, username, password_hash, is_active FROM users WHERE username = ?",
        (username.strip(),),
    )
    if row is None or not row["is_active"]:
        return None
    if not verify_password(password, row["password_hash"]):
        return None
    return {"id": row["id"], "username": row["username"]}


def session_epoch(user_id: int) -> int:
    """Return the user's current session generation."""
    row = query_one("SELECT session_epoch FROM users WHERE id = ?", (user_id,))
    return int(row["session_epoch"] or 0) if row else 0


def end_sessions(user_id: int) -> None:
    """
    End all existing user sessions but allow future sessions.

    Sessions are signed cookies: the server does not store them and cannot
    revoke them individually. Each user therefore has a generation number
    stored in the cookie and checked on every request. Incrementing it
    invalidates all previously issued cookies at once.

    Called when a password changes. A password change that leaves another
    person's session active offers no protection.
    """
    execute_changes(
        "UPDATE users SET session_epoch = COALESCE(session_epoch, 0) + 1 WHERE id = ?",
        (user_id,))


def make_session_token(user: dict[str, Any], remember: bool = False,
                       otp_verified: bool = False) -> str:
    """
    Create the session-cookie value.

    The remember flag is inside the signed value rather than a separate
    cookie; otherwise deleting it in the browser could change the session
    lifetime, while the signed value itself cannot be forged.
    """
    return _serializer.dumps({
        "uid": user["id"],
        "username": user["username"],
        "epoch": session_epoch(user["id"]),
        "remember": bool(remember),
        "otp": bool(otp_verified),
    })


def read_session(request: Request) -> dict[str, Any] | None:
    """Read and validate the session in the request cookie."""
    raw = request.cookies.get(settings.session_cookie)
    if not raw:
        return None
    try:
        # Load using the longer lifetime, then apply the one recorded in the
        # cookie: regular sessions last hours, remembered sessions last weeks.
        data, issued = _serializer.loads(
            raw, max_age=settings.session_remember_age, return_timestamp=True)
    except (BadSignature, SignatureExpired):
        return None

    limit = (settings.session_remember_age if data.get("remember")
             else settings.session_max_age)
    if (datetime.now(timezone.utc) - issued).total_seconds() > limit:
        return None
    # Confirm the user still exists and is active.
    row = query_one(
        "SELECT id, username, is_active, session_epoch FROM users WHERE id = ?",
        (data.get("uid"),))
    if row is None or not row["is_active"]:
        return None

    # Reject cookies issued before the user's password change.
    if int(data.get("epoch", 0)) != int(row["session_epoch"] or 0):
        return None

    # A password-only cookie remains valid on a trusted network, but cannot
    # be carried to an untrusted network after conditional OTP is enabled.
    if settings.otp_auth_enabled and not is_trusted_client(request):
        if not data.get("otp"):
            return None

    # Load permissions on every request. Storing them in the cookie would
    # leave revoked permissions active until that session expired.
    from .permissions import load

    return {"id": row["id"], "username": row["username"], **load(row["id"])}


def set_session_cookie(response, token: str, remember: bool = False) -> None:
    """Set the session cookie on a response."""
    response.set_cookie(
        settings.session_cookie,
        token,
        max_age=(settings.session_remember_age if remember
                 else settings.session_max_age),
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )


def clear_session_cookie(response) -> None:
    """Delete the session cookie (sign out)."""
    response.delete_cookie(settings.session_cookie, path="/")


# --------------------------------------------------------------- dependencies
def current_user(request: Request) -> dict[str, Any]:
    """
    FastAPI dependency that requires authentication.

    Regular requests are redirected to /login; HTMX/API requests get 401.
    """
    user = read_session(request)
    if user is None:
        if request.headers.get("HX-Request") or request.url.path.startswith("/api/"):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Sign-in required",
            )
        raise RedirectException(f"/login?next={request.url.path}")
    return user


class RedirectException(Exception):
    """Internal exception handled by main.py."""

    def __init__(self, url: str) -> None:
        self.url = url
        super().__init__(url)


async def redirect_exception_handler(_request: Request, exc: RedirectException):
    """Convert RedirectException into an HTTP redirect."""
    return RedirectResponse(exc.url, status_code=status.HTTP_303_SEE_OTHER)


def client_ip(request: Request) -> str:
    """Client identity, derived only from the transport peer and trusted proxies."""
    from .netguard import request_client_ip

    return request_client_ip(request, settings.trusted_proxies)


def is_trusted_client(request: Request) -> bool:
    """Return whether the resolved client IP belongs to a configured network."""
    if not settings.admin_networks:
        return False
    from .netguard import allowed

    peer = request.client.host if request.client else ""
    return allowed(peer, request.headers.getlist("x-forwarded-for"),
                   settings.admin_networks, settings.trusted_proxies)


class Forbidden(Exception):
    """The caller lacks permission; handled by main.py."""

    def __init__(self, detail: str = "Not enough rights") -> None:
        self.detail = detail
        super().__init__(detail)


def require(permission: str):
    """
    FastAPI dependency that allows access only with the named permission.

    Usage: user=Depends(require("backups.download"))

    Enforce permission on the server. Hiding a template button is only a
    convenience, not protection: a caller can type the URL or send a request
    with curl.
    """
    from .permissions import has

    def dependency(request: Request) -> dict[str, Any]:
        user = current_user(request)
        if not has(user, permission):
            raise Forbidden()
        return user

    return dependency
