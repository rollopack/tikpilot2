"""Regression tests for conditional browser OTP authentication."""

from __future__ import annotations

from datetime import timedelta
import re
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.database import execute, query, query_one
from app.main import app
from app.netguard import parse_networks
from tests.support import hash_test_password

_TEST_NOTIFICATION_CHANNEL_IDS: list[int] = []


@pytest.fixture()
def otp_client():
    try:
        with patch("app.routes.auth_routes.hash_password", hash_test_password):
            with TestClient(app) as client:
                yield client
    finally:
        from app import notify

        for channel_id in _TEST_NOTIFICATION_CHANNEL_IDS:
            notify.delete_channel(channel_id)
        _TEST_NOTIFICATION_CHANNEL_IDS.clear()


def _client_at(address: str) -> TestClient:
    async def asgi(scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            scope = {**scope, "client": (address, 1000)}
        await app(scope, receive, send)

    return TestClient(asgi)


def _create_otp_user(username: str) -> int:
    execute(
        "INSERT INTO users (username,password_hash,created_at,permissions) "
        "VALUES (?,?,datetime('now'),'full')",
        (username, hash_test_password("correct horse")),
    )
    user = query_one("SELECT id FROM users WHERE username=?", (username,))
    user_id = int(user["id"])
    execute(
        "INSERT INTO otp_user_channels "
        "(user_id,email,email_verified,telegram_chat_id,telegram_verified) "
        "VALUES (?,?,1,?,1)",
        (user_id, f"{username}@example.test", f"chat-{username}"),
    )
    return user_id


def _add_notification_bot(token: str, address: str = "alerts-chat") -> int:
    from app import notify

    channel_id = notify.save_channel({"address": address, "secret": token})
    _TEST_NOTIFICATION_CHANNEL_IDS.append(channel_id)
    return channel_id


@pytest.fixture()
def isolated_notification_channels():
    rows = [dict(row) for row in query(
        "SELECT id,kind,address,secret_enc,enabled,created_at,updated_at "
        "FROM notify_channels ORDER BY id")]
    execute("DELETE FROM notify_channels")
    try:
        yield
    finally:
        execute("DELETE FROM notify_channels")
        for row in rows:
            execute(
                "INSERT INTO notify_channels "
                "(id,kind,address,secret_enc,enabled,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?)",
                tuple(row[key] for key in (
                    "id", "kind", "address", "secret_enc", "enabled",
                    "created_at", "updated_at")),
            )


def test_otp_mode_keeps_login_reachable_but_does_not_trust_old_sessions(
        otp_client, monkeypatch):
    monkeypatch.setattr(settings, "otp_auth_enabled", True)
    monkeypatch.setattr(settings, "admin_networks", parse_networks("10.0.0.0/8"))
    outside = _client_at("203.0.113.8")
    trusted = _client_at("10.2.3.4")

    assert outside.get("/login").status_code == 200
    assert trusted.post(
        "/login", data={"username": "admin", "password": "admin"},
        follow_redirects=False,
    ).status_code == 303
    outside.cookies.set(settings.session_cookie,
                        trusted.cookies.get(settings.session_cookie))
    assert outside.get("/", follow_redirects=False).status_code == 303


def test_external_login_requires_one_time_otp_and_stores_only_verifier(
        otp_client, monkeypatch):
    from app import otp

    username = "otp-flow-user"
    user_id = _create_otp_user(username)
    monkeypatch.setattr(settings, "otp_auth_enabled", True)
    monkeypatch.setattr(settings, "otp_code_ttl_seconds", 300)
    monkeypatch.setattr(settings, "otp_telegram_enabled", True)
    _add_notification_bot("test-token")
    monkeypatch.setattr(settings, "admin_networks", parse_networks("10.0.0.0/8"))
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(otp, "send_telegram",
                        lambda chat_id, code: sent.append((chat_id, code)))
    outside = _client_at("203.0.113.9")

    password_response = outside.post(
        "/login",
        data={"username": username, "password": "correct horse"},
        follow_redirects=False,
    )
    assert password_response.status_code == 303
    assert password_response.headers["location"] == "/login/otp"
    assert not outside.cookies.get(settings.session_cookie)

    send_response = outside.post("/login/otp/send", data={"delivery": "telegram"})
    assert send_response.status_code == 200
    assert len(sent) == 1
    chat_id, code = sent[0]
    assert chat_id == f"chat-{username}"
    assert len(code) == 6 and code.isdigit()

    challenge = query_one(
        "SELECT code_hash, attempts FROM otp_challenges WHERE user_id=?",
        (user_id,),
    )
    assert challenge["code_hash"] != code
    assert code not in challenge["code_hash"]
    assert challenge["attempts"] == 0

    response = outside.post("/login/otp", data={"code": code}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert outside.cookies.get(settings.session_cookie)
    assert outside.get("/").status_code == 200

    replay = outside.post("/login/otp", data={"code": code}, follow_redirects=False)
    assert replay.status_code in (303, 400, 401)
    assert query_one(
        "SELECT consumed_at FROM otp_challenges WHERE user_id=?", (user_id,)
    )["consumed_at"]


def test_otp_challenge_locks_after_five_wrong_codes(otp_client, monkeypatch):
    from app import otp

    username = "otp-locked-user"
    _create_otp_user(username)
    monkeypatch.setattr(settings, "otp_auth_enabled", True)
    monkeypatch.setattr(settings, "otp_telegram_enabled", True)
    _add_notification_bot("test-token")
    monkeypatch.setattr(settings, "admin_networks", parse_networks("10.0.0.0/8"))
    monkeypatch.setattr(otp, "send_telegram", lambda *_args: None)
    outside = _client_at("203.0.113.10")
    outside.post("/login", data={"username": username, "password": "correct horse"})
    outside.post("/login/otp/send", data={"delivery": "telegram"})

    for _ in range(5):
        response = outside.post("/login/otp", data={"code": "000000"})
    assert response.status_code == 429
    challenge = query_one(
        "SELECT attempts, consumed_at FROM otp_challenges WHERE user_id=?",
        (query_one("SELECT id FROM users WHERE username=?", (username,))["id"],),
    )
    assert challenge["attempts"] == 5
    assert challenge["consumed_at"]


def test_wireguard_machine_api_remains_outside_browser_otp_policy(
        otp_client, monkeypatch):
    monkeypatch.setattr(settings, "otp_auth_enabled", True)
    monkeypatch.setattr(settings, "admin_networks", parse_networks("10.0.0.0/8"))
    outside = _client_at("203.0.113.11")

    # Its existing network boundary remains in force; the OTP switch must not
    # turn a browser challenge into an exception for machine credentials.
    assert outside.get("/src/public-api.php").status_code == 403


def test_resending_invalidates_previous_code_and_recovery_codes_are_one_time(
        otp_client, monkeypatch):
    from app import otp

    username = "otp-resend-user"
    user_id = _create_otp_user(username)
    sent: list[str] = []
    monkeypatch.setattr(settings, "otp_telegram_enabled", True)
    _add_notification_bot("test-token")
    monkeypatch.setattr(otp, "send_telegram", lambda _chat, code: sent.append(code))
    challenge_id = otp.new_login_challenge(user_id, "203.0.113.12")
    otp.issue_code(challenge_id, user_id, "login", "telegram")
    now = otp._now()
    monkeypatch.setattr(otp, "_now", lambda: now + timedelta(seconds=31))
    otp.issue_code(challenge_id, user_id, "login", "telegram")

    assert len(sent) == 2 and sent[0] != sent[1]
    assert otp.verify_code(challenge_id, user_id, sent[0], "203.0.113.12") == "invalid"
    assert otp.verify_code(challenge_id, user_id, sent[1], "203.0.113.12") == "ok"

    codes = otp.generate_recovery_codes(user_id)
    stored = query_one(
        "SELECT code_hash FROM otp_recovery_codes WHERE user_id=? AND consumed_at IS NULL",
        (user_id,),
    )
    assert codes[0] not in stored["code_hash"]
    assert otp.verify_recovery_code(user_id, codes[0], "203.0.113.12")
    assert not otp.verify_recovery_code(user_id, codes[0], "203.0.113.12")


def test_recovery_codes_are_created_only_after_explicit_request(
        otp_client, monkeypatch):
    from app import otp

    monkeypatch.setattr(settings, "admin_networks", parse_networks("10.0.0.0/8"))
    monkeypatch.setattr(settings, "otp_smtp_host", "smtp.example.test")
    monkeypatch.setattr(settings, "otp_smtp_from", "panel@example.test")
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(otp, "send_email",
                        lambda address, code: sent.append((address, code)))
    trusted = _client_at("10.0.0.20")
    assert trusted.post(
        "/login", data={"username": "admin", "password": "admin"},
        follow_redirects=False,
    ).status_code == 303

    saved = trusted.post(
        "/settings/otp/channels",
        data={"email": "admin@example.test", "telegram_chat_id": "",
              "current_password": "admin"},
    )
    assert saved.status_code == 200
    sent_response = trusted.post("/settings/otp/channels/email/send")
    assert sent_response.status_code == 200
    assert len(sent) == 1 and sent[0][0] == "admin@example.test"
    code = sent[0][1]
    verified = trusted.post("/settings/otp/channels/email/verify", data={"code": code})
    assert verified.status_code == 200
    admin_id = int(query_one("SELECT id FROM users WHERE username='admin'")["id"])
    assert otp.user_channels(admin_id)["email_verified"] == 1

    assert otp.recovery_codes_remaining(admin_id) == 0
    assert not re.findall(r"<li><code>([A-F0-9]+)</code></li>", verified.text)

    generated = trusted.post(
        "/settings/otp/recovery/regenerate",
        data={"current_password": "admin"},
    )
    assert generated.status_code == 200
    recovery_codes = re.findall(r"<li><code>([A-F0-9]+)</code></li>", generated.text)
    assert len(recovery_codes) == 10
    assert otp.recovery_codes_remaining(admin_id) == 10
    assert recovery_codes[0] not in str(query_one(
        "SELECT code_hash FROM otp_recovery_codes WHERE user_id=?", (admin_id,)))


def test_user_can_choose_both_verified_delivery_channels(otp_client, monkeypatch):
    from app import otp

    user_id = _create_otp_user("otp-both-user")
    monkeypatch.setattr(settings, "otp_smtp_host", "smtp.example.test")
    monkeypatch.setattr(settings, "otp_smtp_from", "panel@example.test")
    monkeypatch.setattr(settings, "otp_telegram_enabled", True)
    _add_notification_bot("test-token")
    sent_email: list[tuple[str, str]] = []
    sent_telegram: list[tuple[str, str]] = []
    monkeypatch.setattr(otp, "send_email",
                        lambda destination, code: sent_email.append((destination, code)))
    monkeypatch.setattr(otp, "send_telegram",
                        lambda destination, code: sent_telegram.append((destination, code)))

    challenge_id = otp.new_login_challenge(user_id, "203.0.113.13")
    otp.issue_code(challenge_id, user_id, "login", "both")

    assert len(sent_email) == len(sent_telegram) == 1
    assert sent_email[0][1] == sent_telegram[0][1]


def test_telegram_otp_requires_opt_in_and_an_existing_notification_bot(
        otp_client, isolated_notification_channels, monkeypatch):
    from app import otp

    user_id = _create_otp_user("otp-provider-gate-user")
    monkeypatch.setattr(settings, "otp_telegram_enabled", False, raising=False)
    assert "telegram" not in otp.available_deliveries(user_id)

    monkeypatch.setattr(settings, "otp_telegram_enabled", True, raising=False)
    assert "telegram" not in otp.available_deliveries(user_id)

    _add_notification_bot("notification-bot-token")
    assert "telegram" in otp.available_deliveries(user_id)


def test_telegram_otp_uses_first_saved_notification_bot(
        otp_client, isolated_notification_channels, monkeypatch):
    import json

    from app import otp, notify

    monkeypatch.setattr(settings, "otp_telegram_enabled", True, raising=False)
    _add_notification_bot("first-notification-bot-token", "first-alert-chat")
    _add_notification_bot("second-notification-bot-token", "second-alert-chat")
    sent: list[tuple[str, dict[str, str]]] = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return b'{"ok":true}'

    def fake_urlopen(request, timeout):
        sent.append((request.full_url, json.loads(request.data.decode("utf-8"))))
        return Response()

    monkeypatch.setattr(notify.urllib.request, "urlopen", fake_urlopen)
    otp.send_telegram("user-private-chat", "123456")

    assert len(sent) == 1
    assert "first-notification-bot-token" in sent[0][0]
    assert "second-notification-bot-token" not in sent[0][0]
    assert sent[0][1]["chat_id"] == "user-private-chat"
    assert "123456" in sent[0][1]["text"]


def test_telegram_otp_rejects_a_bot_api_failure(otp_client, monkeypatch):
    from app import otp, notify

    monkeypatch.setattr(settings, "otp_telegram_enabled", True)
    _add_notification_bot("notification-bot-token")

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return b'{"ok":false}'

    monkeypatch.setattr(notify.urllib.request, "urlopen",
                        lambda *_args, **_kwargs: Response())
    with pytest.raises(otp.OTPError):
        otp.send_telegram("user-private-chat", "123456")


def test_telegram_verification_explains_when_bot_cannot_message_chat(
        otp_client, isolated_notification_channels, monkeypatch):
    import io
    import urllib.error

    from app import notify, otp

    monkeypatch.setattr(settings, "otp_telegram_enabled", True)
    _add_notification_bot("notification-bot-token")
    admin_id = int(query_one("SELECT id FROM users WHERE username='admin'")["id"])
    otp.save_channels(admin_id, "", "user-private-chat")

    def forbidden(*_args, **_kwargs):
        raise urllib.error.HTTPError(
            "https://api.telegram.org/", 403, "Forbidden", {}, io.BytesIO(b"private"))

    monkeypatch.setattr(notify.urllib.request, "urlopen", forbidden)
    trusted = _client_at("127.0.0.1")
    assert trusted.post(
        "/login", data={"username": "admin", "password": "admin"},
        follow_redirects=False,
    ).status_code == 303

    response = trusted.post("/settings/otp/channels/telegram/send")

    assert response.status_code == 200
    assert "Start the bot and confirm the chat ID" in response.text
    assert "notification-bot-token" not in response.text


def test_changing_notification_bot_invalidates_telegram_verification(
        otp_client, isolated_notification_channels, monkeypatch):
    from app import otp

    username = "otp-bot-rotation-user"
    user_id = _create_otp_user(username)
    channel_id = _add_notification_bot("first-notification-bot-token")
    monkeypatch.setattr(settings, "otp_telegram_enabled", True, raising=False)
    assert "telegram" in otp.available_deliveries(user_id)

    trusted = _client_at("127.0.0.1")
    assert trusted.post(
        "/login", data={"username": "admin", "password": "admin"},
        follow_redirects=False,
    ).status_code == 303
    response = trusted.post(
        "/api/notify/channels",
        json={"id": channel_id, "address": "alerts-chat",
              "secret": "rotated-notification-bot-token"},
    )

    assert response.status_code == 200
    assert otp.user_channels(user_id)["telegram_verified"] == 0
    assert "telegram" not in otp.available_deliveries(user_id)


def test_empty_admin_networks_requires_otp_and_recovery_code_works_without_send(
        otp_client, monkeypatch):
    from app import otp

    username = "otp-recovery-user"
    user_id = _create_otp_user(username)
    recovery_code = otp.generate_recovery_codes(user_id)[0]
    monkeypatch.setattr(settings, "otp_auth_enabled", True)
    monkeypatch.setattr(settings, "admin_networks", [])
    outside = _client_at("192.0.2.44")

    password_response = outside.post(
        "/login", data={"username": username, "password": "correct horse"},
        follow_redirects=False,
    )
    assert password_response.status_code == 303
    assert password_response.headers["location"] == "/login/otp"
    response = outside.post(
        "/login/otp", data={"recovery_code": recovery_code}, follow_redirects=False)
    assert response.status_code == 303
    assert outside.cookies.get(settings.session_cookie)

    outside.get("/logout", follow_redirects=False)
    outside.post("/login", data={"username": username, "password": "correct horse"})
    replay = outside.post(
        "/login/otp", data={"recovery_code": recovery_code}, follow_redirects=False)
    assert replay.status_code == 401


def test_users_without_settings_permission_can_manage_own_otp_channels(
        otp_client, monkeypatch):
    execute(
        "INSERT INTO users (username,password_hash,created_at,permissions) "
        "VALUES (?,?,datetime('now'),'')",
        ("otp-limited-user", hash_test_password("correct horse")),
    )
    monkeypatch.setattr(settings, "admin_networks", parse_networks("10.0.0.0/8"))
    trusted = _client_at("10.0.0.21")
    assert trusted.post(
        "/login", data={"username": "otp-limited-user", "password": "correct horse"},
        follow_redirects=False,
    ).status_code == 303

    response = trusted.get("/settings/access")
    assert response.status_code == 200
    assert "OTP delivery channels" in response.text
    assert "href=\"/settings/access\"" in response.text
    assert "permissions are granted one capability at a time" not in response.text
