"""Conditional one-time-password authentication and delivery."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import smtplib
import urllib.error
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any

from . import notify
from .config import settings
from .database import get_conn, query_one, utcnow, write_lock

OTP_DIGITS = 6
OTP_MAX_ATTEMPTS = 5
SEND_COOLDOWN_SECONDS = 30
CHALLENGE_COOKIE = "tikpilot_otp_challenge"


class OTPError(ValueError):
    """An OTP operation could not be completed safely."""


class OTPRateLimited(OTPError):
    """The caller has exceeded the persistent OTP rate limit."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _digest(purpose: str, value: str) -> str:
    key = settings.secret_key.encode("utf-8")
    return hmac.new(key, f"tikpilot:{purpose}:{value}".encode("utf-8"),
                    hashlib.sha256).hexdigest()


def _code() -> str:
    return f"{secrets.randbelow(10 ** OTP_DIGITS):0{OTP_DIGITS}d}"


def _challenge_id() -> str:
    return secrets.token_urlsafe(32)


def new_login_challenge(user_id: int, address: str) -> str:
    challenge_id = _challenge_id()
    now = _stamp(_now())
    with write_lock:
        conn = get_conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE otp_challenges SET consumed_at=?,code_hash='' "
                "WHERE user_id=? AND purpose='login' AND consumed_at IS NULL",
                (now, user_id),
            )
            conn.execute(
                "UPDATE otp_challenges SET code_hash='' WHERE expires_at<=?",
                (now,),
            )
            conn.execute(
                "DELETE FROM otp_challenges WHERE created_at<?",
                (_stamp(_now() - timedelta(days=1)),),
            )
            conn.execute(
                "INSERT INTO otp_challenges "
                "(id,user_id,purpose,code_hash,attempts,created_at,expires_at,"
                "consumed_at,delivery,last_sent_at,client_ip) "
                "VALUES (?,?, 'login','',0,?,?,NULL,'','',?)",
                (challenge_id, user_id, now, now, address),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return challenge_id


def new_verification_challenge(user_id: int, purpose: str,
                               address: str = "") -> str:
    if purpose not in {"verify_email", "verify_telegram"}:
        raise OTPError("Unsupported verification purpose")
    challenge_id = _challenge_id()
    now = _stamp(_now())
    with write_lock:
        conn = get_conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE otp_challenges SET consumed_at=?,code_hash='' "
                "WHERE user_id=? AND purpose=? AND consumed_at IS NULL",
                (now, user_id, purpose),
            )
            conn.execute(
                "INSERT INTO otp_challenges "
                "(id,user_id,purpose,code_hash,attempts,created_at,expires_at,"
                "consumed_at,delivery,last_sent_at,client_ip) "
                "VALUES (?,?,?,'',0,?,?,NULL,'','',?)",
                (challenge_id, user_id, purpose, now, now, address),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return challenge_id


def user_channels(user_id: int) -> dict[str, Any]:
    row = query_one("SELECT * FROM otp_user_channels WHERE user_id=?", (user_id,))
    return dict(row) if row else {
        "user_id": user_id, "email": "", "email_verified": 0,
        "telegram_chat_id": "", "telegram_verified": 0,
    }


def available_deliveries(user_id: int) -> list[str]:
    channels = user_channels(user_id)
    email = bool(channels["email"] and channels["email_verified"]
                 and settings.otp_smtp_host and settings.otp_smtp_from)
    telegram = bool(channels["telegram_chat_id"] and channels["telegram_verified"]
                    and telegram_provider_ready())
    result = []
    if email:
        result.append("email")
    if telegram:
        result.append("telegram")
    if email and telegram:
        result.append("both")
    return result


def telegram_provider_ready() -> bool:
    """Whether OTP may use the configured notification bot."""
    return bool(settings.otp_telegram_enabled and notify.first_telegram_bot_token())


def invalidate_telegram_verifications() -> None:
    """Require users to verify again when the selected Telegram bot changes."""
    now = utcnow()
    with write_lock:
        conn = get_conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE otp_user_channels SET telegram_verified=0 "
                "WHERE telegram_verified<>0")
            conn.execute(
                "UPDATE otp_challenges SET consumed_at=?,code_hash='' "
                "WHERE purpose='verify_telegram' AND consumed_at IS NULL",
                (now,),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def _send_email(recipient: str, code: str) -> None:
    if not settings.otp_smtp_host or not settings.otp_smtp_from:
        raise OTPError("Email OTP delivery is not configured")
    message = EmailMessage()
    message["Subject"] = "Tikpilot² sign-in code"
    message["From"] = settings.otp_smtp_from
    message["To"] = recipient
    message.set_content(
        f"Your Tikpilot² sign-in code is {code}.\n"
        f"It expires in {settings.otp_code_ttl_seconds} seconds. "
        "If you did not request it, you can ignore this message."
    )

    timeout = settings.otp_delivery_timeout
    if settings.otp_smtp_security == "ssl":
        with smtplib.SMTP_SSL(settings.otp_smtp_host, settings.otp_smtp_port,
                              timeout=timeout) as client:
            if settings.otp_smtp_username:
                client.login(settings.otp_smtp_username, settings.otp_smtp_password)
            client.send_message(message)
        return

    with smtplib.SMTP(settings.otp_smtp_host, settings.otp_smtp_port,
                      timeout=timeout) as client:
        client.ehlo()
        client.starttls()
        client.ehlo()
        if settings.otp_smtp_username:
            client.login(settings.otp_smtp_username, settings.otp_smtp_password)
        client.send_message(message)


def send_email(email: str, code: str) -> None:
    """Send an OTP over the configured SMTP transport."""
    _send_email(email, code)


def send_telegram(chat_id: str, code: str) -> None:
    """Send an OTP through the first configured notification bot."""
    if not settings.otp_telegram_enabled:
        raise OTPError("Telegram OTP delivery is not configured")
    try:
        notify.send_to_chat(
            chat_id,
            f"Tikpilot² sign-in code: {code}\n"
            f"Expires in {settings.otp_code_ttl_seconds} seconds.",
            timeout=settings.otp_delivery_timeout,
        )
    except urllib.error.HTTPError as exc:
        if exc.code in {400, 403}:
            message = (
                "Telegram could not message this chat. Start the bot and confirm the chat ID."
            )
        elif exc.code == 401:
            message = (
                "Telegram rejected the bot token. Check the first configured notification bot."
            )
        else:
            message = "Telegram could not send the code. Retry later."
        raise OTPError(message) from None
    except (OSError, urllib.error.URLError) as exc:
        raise OTPError(
            "Could not reach Telegram from the server. Check outbound network access."
        ) from None
    except ValueError:
        raise OTPError(
            "Telegram rejected the message. Check the chat ID and that the bot can message this chat."
        ) from None


def _send_delivery(delivery: str, channels: dict[str, Any], code: str) -> None:
    methods = {
        "email": (("email", channels["email"], send_email),),
        "telegram": (("telegram", channels["telegram_chat_id"], send_telegram),),
        "both": (
            ("email", channels["email"], send_email),
            ("telegram", channels["telegram_chat_id"], send_telegram),
        ),
    }
    delivered = 0
    errors: list[OTPError] = []
    for _kind, destination, sender in methods[delivery]:
        try:
            sender(str(destination), code)
            delivered += 1
        except OTPError as exc:
            errors.append(exc)
        except Exception:
            errors.append(OTPError("OTP delivery failed"))
    if not delivered:
        if len(errors) == 1:
            raise errors[0]
        raise OTPError("OTP delivery failed")


def issue_code(challenge_id: str, user_id: int, purpose: str,
               delivery: str) -> None:
    if purpose not in {"login", "verify_email", "verify_telegram"}:
        raise OTPError("Unsupported OTP purpose")
    channels = user_channels(user_id)
    allowed = (available_deliveries(user_id) if purpose == "login"
               else [purpose.removeprefix("verify_")])
    if delivery not in allowed or delivery == "both" and purpose != "login":
        raise OTPError("Selected OTP delivery is not available")
    challenge = query_one(
        "SELECT * FROM otp_challenges WHERE id=? AND user_id=? AND purpose=? "
        "AND consumed_at IS NULL",
        (challenge_id, user_id, purpose),
    )
    if challenge is None:
        raise OTPError("OTP challenge is no longer valid")

    _claim_send_slot(user_id, str(challenge["client_ip"] or ""))
    now = _now()
    if challenge["last_sent_at"]:
        try:
            sent_at = datetime.strptime(challenge["last_sent_at"], "%Y-%m-%d %H:%M:%S")
            sent_at = sent_at.replace(tzinfo=timezone.utc)
            if (now - sent_at).total_seconds() < SEND_COOLDOWN_SECONDS:
                raise OTPRateLimited("Wait before requesting another code")
        except ValueError:
            pass

    code = _code()
    expires = _stamp(now + timedelta(seconds=settings.otp_code_ttl_seconds))
    with write_lock:
        changed = get_conn().execute(
            "UPDATE otp_challenges SET code_hash=?,expires_at=?,delivery=?,last_sent_at=? "
            "WHERE id=? AND user_id=? AND purpose=? AND consumed_at IS NULL "
            "AND (last_sent_at='' OR last_sent_at<=?)",
            (_digest(purpose, f"{challenge_id}:{code}"), expires, delivery,
             _stamp(now), challenge_id, user_id, purpose,
             _stamp(now - timedelta(seconds=SEND_COOLDOWN_SECONDS))),
        ).rowcount
    if not changed:
        raise OTPRateLimited("Wait before requesting another code")
    try:
        _send_delivery(delivery, channels, code)
    except Exception:
        with write_lock:
            get_conn().execute(
                "UPDATE otp_challenges SET code_hash='',last_sent_at='' "
                "WHERE id=? AND user_id=? AND consumed_at IS NULL",
                (challenge_id, user_id),
            )
        raise


def _rate_key(scope: str, subject: str) -> str:
    return _digest("rate:" + scope, subject)


def _rate_blocked(scope: str, subject: str, now: datetime) -> bool:
    row = query_one(
        "SELECT blocked_until FROM otp_rate_limits WHERE scope=? AND subject_hash=?",
        (scope, _rate_key(scope, subject)),
    )
    if not row or not row["blocked_until"]:
        return False
    try:
        until = datetime.strptime(row["blocked_until"], "%Y-%m-%d %H:%M:%S")
        return until.replace(tzinfo=timezone.utc) > now
    except ValueError:
        return False


def _record_failure(user_id: int, address: str, now: datetime) -> None:
    now_text = _stamp(now)
    with write_lock:
        conn = get_conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM otp_rate_limits WHERE window_started < ?",
                         (_stamp(now - timedelta(minutes=15)),))
            for scope, subject, limit_count in (
                    ("user", str(user_id), 15), ("ip", address, 30)):
                subject_hash = _rate_key(scope, subject)
                row = conn.execute(
                    "SELECT failures,window_started FROM otp_rate_limits "
                    "WHERE scope=? AND subject_hash=?",
                    (scope, subject_hash),
                ).fetchone()
                if row is None or row["window_started"] < _stamp(now - timedelta(minutes=15)):
                    failures = 1
                    conn.execute(
                        "INSERT OR REPLACE INTO otp_rate_limits "
                        "(scope,subject_hash,failures,window_started,blocked_until) "
                        "VALUES (?,?,1,?,'')",
                        (scope, subject_hash, now_text),
                    )
                else:
                    failures = int(row["failures"]) + 1
                    blocked = _stamp(now + timedelta(minutes=15)) if failures >= limit_count else ""
                    conn.execute(
                        "UPDATE otp_rate_limits SET failures=?,blocked_until=? "
                        "WHERE scope=? AND subject_hash=?",
                        (failures, blocked, scope, subject_hash),
                    )
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def _claim_send_slot(user_id: int, address: str) -> None:
    """Persist bounded per-account and per-IP OTP delivery quotas."""
    now = _now()
    with write_lock:
        conn = get_conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            for scope, subject, limit_count in (
                    ("send_user", str(user_id), 6), ("send_ip", address, 20)):
                subject_hash = _rate_key(scope, subject)
                row = conn.execute(
                    "SELECT failures,window_started,blocked_until FROM otp_rate_limits "
                    "WHERE scope=? AND subject_hash=?",
                    (scope, subject_hash),
                ).fetchone()
                if row is None:
                    conn.execute(
                        "INSERT INTO otp_rate_limits "
                        "(scope,subject_hash,failures,window_started,blocked_until) "
                        "VALUES (?,?,1,?,'')",
                        (scope, subject_hash, _stamp(now)),
                    )
                    continue
                if row["blocked_until"] and row["blocked_until"] > _stamp(now):
                    conn.commit()
                    raise OTPRateLimited("Too many OTP delivery requests")
                window_start = datetime.strptime(
                    row["window_started"], "%Y-%m-%d %H:%M:%S").replace(
                        tzinfo=timezone.utc)
                if window_start < now - timedelta(minutes=10):
                    conn.execute(
                        "UPDATE otp_rate_limits SET failures=1,window_started=?,"
                        "blocked_until='' WHERE scope=? AND subject_hash=?",
                        (_stamp(now), scope, subject_hash),
                    )
                elif int(row["failures"]) >= limit_count:
                    conn.execute(
                        "UPDATE otp_rate_limits SET blocked_until=? "
                        "WHERE scope=? AND subject_hash=?",
                        (_stamp(now + timedelta(minutes=10)), scope, subject_hash),
                    )
                    conn.commit()
                    raise OTPRateLimited("Too many OTP delivery requests")
                else:
                    conn.execute(
                        "UPDATE otp_rate_limits SET failures=failures+1 "
                        "WHERE scope=? AND subject_hash=?",
                        (scope, subject_hash),
                    )
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise


def _clear_failures(user_id: int, address: str) -> None:
    with write_lock:
        get_conn().execute(
            "DELETE FROM otp_rate_limits WHERE "
            "(scope='user' AND subject_hash=?) OR (scope='ip' AND subject_hash=?)",
            (_rate_key("user", str(user_id)), _rate_key("ip", address)),
        )


def clear_rate_failures(user_id: int, address: str) -> None:
    """Clear OTP verification failures after a successful recovery-code login."""
    _clear_failures(user_id, address)


def verify_code(challenge_id: str, user_id: int, code: str,
                address: str, purpose: str = "login") -> str:
    """Return ``ok``, ``invalid``, ``locked`` or ``expired``."""
    now = _now()
    if (_rate_blocked("user", str(user_id), now)
            or _rate_blocked("ip", address, now)):
        raise OTPRateLimited("Too many OTP attempts")

    with write_lock:
        conn = get_conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM otp_challenges WHERE id=? AND user_id=? AND purpose=?",
                (challenge_id, user_id, purpose),
            ).fetchone()
            if row is None or row["consumed_at"]:
                conn.rollback()
                return "expired"
            try:
                expires = datetime.strptime(row["expires_at"], "%Y-%m-%d %H:%M:%S")
                expires = expires.replace(tzinfo=timezone.utc)
            except ValueError:
                expires = now - timedelta(seconds=1)
            if expires <= now or not row["code_hash"]:
                conn.execute(
                    "UPDATE otp_challenges SET consumed_at=?,code_hash='' WHERE id=?",
                    (_stamp(now), challenge_id),
                )
                conn.commit()
                return "expired"

            valid_code = (len(code) == OTP_DIGITS and code.isascii()
                          and code.isdigit())
            expected = (_digest(purpose, f"{challenge_id}:{code}")
                        if valid_code else "")
            if hmac.compare_digest(expected, row["code_hash"]):
                conn.execute(
                    "UPDATE otp_challenges SET consumed_at=?,code_hash='' "
                    "WHERE id=? AND consumed_at IS NULL",
                    (_stamp(now), challenge_id),
                )
                conn.commit()
                _clear_failures(user_id, address)
                return "ok"

            attempts = int(row["attempts"]) + 1
            consumed = _stamp(now) if attempts >= OTP_MAX_ATTEMPTS else None
            conn.execute(
                "UPDATE otp_challenges SET attempts=?,consumed_at=?,"
                "code_hash=CASE WHEN ? IS NULL THEN code_hash ELSE '' END "
                "WHERE id=? AND consumed_at IS NULL",
                (attempts, consumed, consumed, challenge_id),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    _record_failure(user_id, address, now)
    return "locked" if attempts >= OTP_MAX_ATTEMPTS else "invalid"


def save_channels(user_id: int, email: str, telegram_chat_id: str) -> None:
    email = email.strip()
    telegram_chat_id = telegram_chat_id.strip()
    if email and (len(email) > 254 or "@" not in email or any(c.isspace() for c in email)):
        raise OTPError("Enter a valid email address")
    if len(telegram_chat_id) > 128:
        raise OTPError("Telegram chat ID is too long")
    previous = user_channels(user_id)
    email_verified = int(bool(email and email == previous["email"]
                              and previous["email_verified"]))
    telegram_verified = int(bool(telegram_chat_id == previous["telegram_chat_id"]
                                 and previous["telegram_verified"]))
    with write_lock:
        get_conn().execute(
            "INSERT INTO otp_user_channels "
            "(user_id,email,email_verified,telegram_chat_id,telegram_verified) "
            "VALUES (?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
            "email=excluded.email,email_verified=excluded.email_verified,"
            "telegram_chat_id=excluded.telegram_chat_id,"
            "telegram_verified=excluded.telegram_verified",
            (user_id, email, email_verified, telegram_chat_id, telegram_verified),
        )
    if ((email != previous["email"] or telegram_chat_id != previous["telegram_chat_id"])
            and previous.get("user_id")):
        invalidate_user_challenges(user_id)


def invalidate_user_challenges(user_id: int) -> None:
    now = utcnow()
    with write_lock:
        get_conn().execute(
            "UPDATE otp_challenges SET consumed_at=?,code_hash='' "
            "WHERE user_id=? AND consumed_at IS NULL",
            (now, user_id),
        )


def verify_recovery_code(user_id: int, code: str, address: str) -> bool:
    code = code.strip().replace("-", "").upper()
    if not code:
        return False
    now_dt = _now()
    if (_rate_blocked("user", str(user_id), now_dt)
            or _rate_blocked("ip", address, now_dt)):
        raise OTPRateLimited("Too many recovery-code attempts")
    digest = _digest("recovery", code)
    now = utcnow()
    with write_lock:
        conn = get_conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            changed = conn.execute(
                "UPDATE otp_recovery_codes SET consumed_at=? "
                "WHERE user_id=? AND code_hash=? AND consumed_at IS NULL",
                (now, user_id, digest),
            ).rowcount
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    if not changed:
        _record_failure(user_id, address, now_dt)
    else:
        _clear_failures(user_id, address)
    return bool(changed)


def record_challenge_failure(challenge_id: str, user_id: int, address: str,
                             record_rate_failure: bool = True) -> str:
    """Count a failed recovery-code check against the same five-try challenge cap."""
    now = _now()
    with write_lock:
        conn = get_conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT attempts,consumed_at FROM otp_challenges "
                "WHERE id=? AND user_id=? AND purpose='login'",
                (challenge_id, user_id),
            ).fetchone()
            if row is None or row["consumed_at"]:
                conn.rollback()
                return "expired"
            attempts = int(row["attempts"]) + 1
            consumed = _stamp(now) if attempts >= OTP_MAX_ATTEMPTS else None
            conn.execute(
                "UPDATE otp_challenges SET attempts=?,consumed_at=? "
                "WHERE id=? AND consumed_at IS NULL",
                (attempts, consumed, challenge_id),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    if record_rate_failure:
        _record_failure(user_id, address, now)
    return "locked" if attempts >= OTP_MAX_ATTEMPTS else "invalid"


def generate_recovery_codes(user_id: int, count: int = 10) -> list[str]:
    codes = [secrets.token_hex(8).upper() for _ in range(count)]
    now = utcnow()
    with write_lock:
        conn = get_conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM otp_recovery_codes WHERE user_id=?", (user_id,))
            conn.executemany(
                "INSERT INTO otp_recovery_codes (user_id,code_hash,created_at,consumed_at) "
                "VALUES (?,?,?,NULL)",
                [(user_id, _digest("recovery", code), now) for code in codes],
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return codes


def recovery_codes_remaining(user_id: int) -> int:
    row = query_one(
        "SELECT COUNT(*) AS count FROM otp_recovery_codes "
        "WHERE user_id=? AND consumed_at IS NULL",
        (user_id,),
    )
    return int(row["count"]) if row else 0


def consume_login_challenge(challenge_id: str, user_id: int) -> bool:
    """Consume the outstanding browser challenge after recovery-code use."""
    now = utcnow()
    with write_lock:
        changed = get_conn().execute(
            "UPDATE otp_challenges SET consumed_at=?,code_hash='' "
            "WHERE id=? AND user_id=? AND purpose='login' AND consumed_at IS NULL",
            (now, challenge_id, user_id),
        ).rowcount
    return bool(changed)
