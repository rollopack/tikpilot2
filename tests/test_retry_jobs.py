"""Retry only failed job items without bypassing current authorization."""

import json

from tests.fake_router import FakeRouter
from tests.test_app import _add_device, _as, _make_user, client  # noqa: F401


def _finished_job(
    action, devices, statuses, params=None, username="retry-original", schedule_id=None,
):
    from app import worker
    from app.database import execute

    job_id = worker.create_job(
        action, devices, params or {}, username,
        scheduled_at="2099-01-01 00:00:00", schedule_id=schedule_id,
    )
    for device, status in zip(devices, statuses):
        execute(
            "UPDATE job_items SET status=? WHERE job_id=? AND device_id=?",
            (status, job_id, device),
        )
    execute("UPDATE jobs SET status='done', done=total WHERE id=?", (job_id,))
    return job_id


def test_retry_creates_new_job_for_failed_items_only(client):
    from app.database import query, query_one

    with FakeRouter(username="tikpilot", password="s3cret") as router:
        devices = [_add_device(client, router, f"retry-selection-{i}") for i in range(3)]
        original = _finished_job(
            "check", devices, ["ok", "error", "skipped"],
            {"marker": "synthetic", "_scheduled_keep": 3},
        )

        page = client.get(f"/jobs/{original}")
        assert 'id="job-retry-failed"' in page.text
        assert 'id="job-retry-error" role="alert"' in page.text
        response = client.post(f"/api/jobs/{original}/retry-failed")
        assert response.status_code == 200, response.text
        retry = response.json()["job_id"]
        assert retry != original
        assert [row["device_id"] for row in query(
            "SELECT device_id FROM job_items WHERE job_id=?", (retry,)
        )] == [devices[1]]
        job = query_one("SELECT * FROM jobs WHERE id=?", (retry,))
        assert job["username"] == "admin"
        assert job["schedule_id"] is None and job["scheduled_at"] is None
        params = json.loads(job["params_json"])
        assert params["marker"] == "synthetic"
        assert "_scheduled_keep" not in params
        assert "_retry_user_id" in params


def test_retry_checks_current_action_permission_and_device_scope(client, monkeypatch):
    from app import worker
    from app.database import query

    create = worker.create_job

    def deferred(*args, **kwargs):
        kwargs.setdefault("scheduled_at", "2099-01-01 00:00:00")
        return create(*args, **kwargs)

    monkeypatch.setattr(worker, "create_job", deferred)

    with FakeRouter(username="tikpilot", password="s3cret") as router:
        mine = _add_device(client, router, "retry-visible")
        other = _add_device(client, router, "retry-hidden")
        original = _finished_job(
            "check", [mine, other], ["error", "error"], username="retry-authorized",
        )
        _make_user(client, "retry-authorized", ["action.check"], scope_all=False, devices=[mine])
        _make_user(client, "retry-denied", [], scope_all=False, devices=[mine])

        with _as("retry-denied") as denied:
            assert denied.post(f"/api/jobs/{original}/retry-failed").status_code == 403
            assert 'id="job-retry-failed"' not in denied.get(f"/jobs/{original}").text
        with _as("retry-authorized") as authorized:
            response = authorized.post(f"/api/jobs/{original}/retry-failed")
            assert response.status_code == 200, response.text
            retry = response.json()["job_id"]
            assert [row["device_id"] for row in query(
                "SELECT device_id FROM job_items WHERE job_id=?", (retry,)
            )] == [mine]


def test_retry_rejects_nonterminal_disabled_and_missing_failures(client):
    from app.database import execute

    with FakeRouter(username="tikpilot", password="s3cret") as router:
        device = _add_device(client, router, "retry-validation")
        original = _finished_job("check", [device], ["error"])
        execute("UPDATE jobs SET status='running' WHERE id=?", (original,))
        assert client.post(f"/api/jobs/{original}/retry-failed").status_code == 409
        execute("UPDATE jobs SET status='done' WHERE id=?", (original,))
        execute("UPDATE devices SET enabled=0 WHERE id=?", (device,))
        assert client.post(f"/api/jobs/{original}/retry-failed").status_code == 400
        execute("UPDATE devices SET enabled=1 WHERE id=?", (device,))
        execute("UPDATE job_items SET status='ok' WHERE job_id=?", (original,))
        assert client.post(f"/api/jobs/{original}/retry-failed").status_code == 400
        assert client.post("/api/jobs/999999999/retry-failed").status_code == 404


def test_retry_revalidates_secondary_speedtest_target(client):
    with FakeRouter(username="tikpilot", password="s3cret") as router:
        source = _add_device(client, router, "retry-speed-source")
        target = _add_device(client, router, "retry-speed-target")
        original = _finished_job(
            "speedtest", [source], ["error"], {"target_id": target},
            username="retry-speed-scoped",
        )
        _make_user(
            client, "retry-speed-scoped", ["action.speedtest"],
            scope_all=False, devices=[source],
        )
        with _as("retry-speed-scoped") as limited:
            assert limited.post(f"/api/jobs/{original}/retry-failed").status_code == 403


def test_retry_obeys_current_sensitive_export_setting(client, monkeypatch):
    from app.config import settings

    with FakeRouter(username="tikpilot", password="s3cret") as router:
        device = _add_device(client, router, "retry-sensitive")
        original = _finished_job("backup", [device], ["error"], {"show_sensitive": "1"})
        monkeypatch.setattr(settings, "backup_allow_sensitive", False)
        assert client.post(f"/api/jobs/{original}/retry-failed").status_code == 400


def test_retry_rechecks_revoked_permission_before_connecting(client, monkeypatch):
    from unittest.mock import Mock

    from app import permissions, worker
    from app.database import query_one

    with FakeRouter(username="tikpilot", password="s3cret") as router:
        device = _add_device(client, router, "retry-revoked")
        original = _finished_job(
            "check", [device], ["error"], username="retry-revoked-user",
        )
        user_id = _make_user(
            client, "retry-revoked-user", ["action.check"],
            scope_all=False, devices=[device],
        )
        create = worker.create_job

        def deferred(*args, **kwargs):
            return create(*args, **kwargs, scheduled_at="2099-01-01 00:00:00")

        monkeypatch.setattr(worker, "create_job", deferred)
        with _as("retry-revoked-user") as authorized:
            response = authorized.post(f"/api/jobs/{original}/retry-failed")
            assert response.status_code == 200, response.text
        retry = response.json()["job_id"]
        permissions.save(user_id, [], False, (), [device])
        borrow = Mock(side_effect=AssertionError("revoked retry must not connect"))
        monkeypatch.setattr(worker.sessions.pool, "borrow", borrow)
        worker._run_job(retry)
        borrow.assert_not_called()
        item = query_one("SELECT status FROM job_items WHERE job_id=?", (retry,))
        assert item["status"] == "error"


def test_retry_rechecks_permission_after_waiting_for_session(client, monkeypatch):
    from threading import Thread
    from time import monotonic, sleep
    from unittest.mock import Mock

    from app import permissions, worker
    from app.database import query_one

    with FakeRouter(username="tikpilot", password="s3cret") as router:
        device = _add_device(client, router, "retry-revoked-session")
        original = _finished_job(
            "check", [device], ["error"], username="retry-session-user",
        )
        user_id = _make_user(
            client, "retry-session-user", ["action.check"],
            scope_all=False, devices=[device],
        )
        create = worker.create_job

        def deferred(*args, **kwargs):
            return create(*args, **kwargs, scheduled_at="2099-01-01 00:00:00")

        monkeypatch.setattr(worker, "create_job", deferred)
        with _as("retry-session-user") as authorized:
            response = authorized.post(f"/api/jobs/{original}/retry-failed")
            assert response.status_code == 200
        retry = response.json()["job_id"]
        connect = Mock(side_effect=AssertionError("revoked retry must not connect"))
        monkeypatch.setattr(worker.sessions.pool, "_connect", connect)
        lock = worker.sessions.pool._lock_for(device)
        lock.acquire()
        thread = Thread(target=worker._run_job, args=(retry,))
        try:
            thread.start()
            deadline = monotonic() + 5
            while monotonic() < deadline:
                if query_one("SELECT status FROM job_items WHERE job_id=?", (retry,))["status"] == "running":
                    break
                sleep(0.02)
            assert query_one("SELECT status FROM job_items WHERE job_id=?", (retry,))["status"] == "running"
            permissions.save(user_id, [], False, (), [device])
        finally:
            lock.release()
            thread.join(timeout=5)
        assert not thread.is_alive()
        connect.assert_not_called()
        assert query_one("SELECT status FROM job_items WHERE job_id=?", (retry,))["status"] == "error"
        assert query_one("SELECT status FROM devices WHERE id=?", (device,))["status"] == "unknown"


def test_result_fragment_marks_only_retryable_errors(client):
    from app.database import execute

    with FakeRouter(username="tikpilot", password="s3cret") as router:
        first = _add_device(client, router, "retry-fragment-first")
        second = _add_device(client, router, "retry-fragment-second")
        original = _finished_job("check", [first, second], ["error", "error"])
        execute(
            "UPDATE job_items SET device_id=NULL WHERE job_id=? AND device_id=?",
            (original, second),
        )
        fragment = client.get(f"/jobs/{original}/items").text
        assert fragment.count('data-retryable="true"') == 1


def test_retry_cancelled_while_waiting_for_session_does_not_connect(client, monkeypatch):
    from threading import Thread
    from time import monotonic, sleep
    from unittest.mock import Mock

    from app import worker
    from app.database import query_one
    from app.mikrotik import DeviceError

    with FakeRouter(username="tikpilot", password="s3cret") as router:
        device = _add_device(client, router, "retry-cancel-session")
        original = _finished_job("check", [device], ["error"])
        create = worker.create_job

        def deferred(*args, **kwargs):
            return create(*args, **kwargs, scheduled_at="2099-01-01 00:00:00")

        monkeypatch.setattr(worker, "create_job", deferred)
        response = client.post(f"/api/jobs/{original}/retry-failed")
        assert response.status_code == 200
        retry = response.json()["job_id"]
        connect = Mock(side_effect=DeviceError("Connection intercepted by test"))
        monkeypatch.setattr(worker.sessions.pool, "_connect", connect)
        lock = worker.sessions.pool._lock_for(device)
        lock.acquire()
        thread = Thread(target=worker._run_job, args=(retry,))
        try:
            thread.start()
            deadline = monotonic() + 5
            while monotonic() < deadline:
                if query_one("SELECT status FROM job_items WHERE job_id=?", (retry,))["status"] == "running":
                    break
                sleep(0.02)
            assert query_one("SELECT status FROM job_items WHERE job_id=?", (retry,))["status"] == "running"
            worker.cancel_job(retry)
        finally:
            lock.release()
            thread.join(timeout=5)
        assert not thread.is_alive()
        assert not any(call.args[0]["id"] == device for call in connect.call_args_list)
        assert query_one("SELECT status FROM job_items WHERE job_id=?", (retry,))["status"] == "skipped"
        assert query_one("SELECT status FROM jobs WHERE id=?", (retry,))["status"] == "cancelled"


def test_scoped_user_cannot_reuse_another_users_job_parameters(client):
    with FakeRouter(username="tikpilot", password="s3cret") as router:
        device = _add_device(client, router, "retry-foreign-owner")
        original = _finished_job("check", [device], ["error"], {"marker": "synthetic"})
        _make_user(
            client, "retry-other-user", ["action.check"],
            scope_all=False, devices=[device],
        )
        with _as("retry-other-user") as limited:
            assert limited.post(f"/api/jobs/{original}/retry-failed").status_code == 403
            assert 'id="job-retry-failed"' not in limited.get(f"/jobs/{original}").text


def test_retry_rechecks_secondary_target_scope_before_connecting(client, monkeypatch):
    from unittest.mock import Mock

    from app import permissions, worker
    from app.database import query_one

    with FakeRouter(username="tikpilot", password="s3cret") as router:
        source = _add_device(client, router, "retry-lost-target-source")
        target = _add_device(client, router, "retry-lost-target-destination")
        original = _finished_job(
            "speedtest", [source], ["error"], {"target_id": target},
            username="retry-lost-target-user",
        )
        user_id = _make_user(
            client, "retry-lost-target-user", ["action.speedtest"],
            scope_all=False, devices=[source, target],
        )
        create = worker.create_job

        def deferred(*args, **kwargs):
            return create(*args, **kwargs, scheduled_at="2099-01-01 00:00:00")

        monkeypatch.setattr(worker, "create_job", deferred)
        with _as("retry-lost-target-user") as authorized:
            response = authorized.post(f"/api/jobs/{original}/retry-failed")
            assert response.status_code == 200
        retry = response.json()["job_id"]
        permissions.save(user_id, ["action.speedtest"], False, (), [source])
        borrow = Mock(side_effect=AssertionError("unauthorized target must not connect"))
        monkeypatch.setattr(worker.sessions.pool, "borrow", borrow)
        worker._run_job(retry)
        borrow.assert_not_called()
        assert query_one("SELECT status FROM job_items WHERE job_id=?", (retry,))["status"] == "error"


def test_scheduled_job_cannot_be_retried_by_user_named_scheduler(client):
    from app.database import query_one

    with FakeRouter(username="tikpilot", password="s3cret") as router:
        device = _add_device(client, router, "retry-scheduled-owner")
        response = client.post("/api/backup-schedules", json={
            "target": "all", "at_time": "03:00",
        })
        assert response.status_code == 200
        rule = query_one("SELECT id FROM backup_schedules ORDER BY id DESC LIMIT 1")
        original = _finished_job(
            "backup", [device], ["error"], username="scheduler", schedule_id=rule["id"],
        )
        _make_user(
            client, "scheduler", ["action.backup"], scope_all=False, devices=[device],
        )
        with _as("scheduler") as limited:
            assert limited.post(f"/api/jobs/{original}/retry-failed").status_code == 403
            assert 'id="job-retry-failed"' not in limited.get(f"/jobs/{original}").text


def test_retry_of_another_users_job_requires_full_access_at_execution(client, monkeypatch):
    from unittest.mock import Mock

    from app import permissions, worker
    from app.database import query_one

    with FakeRouter(username="tikpilot", password="s3cret") as router:
        device = _add_device(client, router, "retry-full-revoked")
        original = _finished_job("check", [device], ["error"])
        user_id = _make_user(client, "retry-full-user", ["full"])
        create = worker.create_job

        def deferred(*args, **kwargs):
            return create(*args, **kwargs, scheduled_at="2099-01-01 00:00:00")

        monkeypatch.setattr(worker, "create_job", deferred)
        with _as("retry-full-user") as admin:
            response = admin.post(f"/api/jobs/{original}/retry-failed")
            assert response.status_code == 200
        retry = response.json()["job_id"]
        permissions.save(user_id, ["action.check"], False, (), [device])
        borrow = Mock(side_effect=AssertionError("revoked full access must not connect"))
        monkeypatch.setattr(worker.sessions.pool, "borrow", borrow)
        worker._run_job(retry)
        borrow.assert_not_called()
        assert query_one("SELECT status FROM job_items WHERE job_id=?", (retry,))["status"] == "error"


def test_retry_chain_preserves_full_access_requirement(client, monkeypatch):
    from app import permissions, worker
    from app.database import execute

    with FakeRouter(username="tikpilot", password="s3cret") as router:
        device = _add_device(client, router, "retry-chain-full")
        original = _finished_job("check", [device], ["error"])
        user_id = _make_user(client, "retry-chain-user", ["full"])
        create = worker.create_job

        def deferred(*args, **kwargs):
            return create(*args, **kwargs, scheduled_at="2099-01-01 00:00:00")

        monkeypatch.setattr(worker, "create_job", deferred)
        with _as("retry-chain-user") as admin:
            response = admin.post(f"/api/jobs/{original}/retry-failed")
            assert response.status_code == 200
            retry = response.json()["job_id"]
            execute("UPDATE job_items SET status='error' WHERE job_id=?", (retry,))
            execute("UPDATE jobs SET status='done', done=total WHERE id=?", (retry,))
            permissions.save(user_id, ["action.check"], False, (), [device])
            assert admin.post(f"/api/jobs/{retry}/retry-failed").status_code == 403


def test_non_full_retry_rejects_saved_password_parameters(client):
    with FakeRouter(username="tikpilot", password="s3cret") as router:
        device = _add_device(client, router, "retry-saved-password")
        original = _finished_job(
            "backup", [device], ["error"], {"backup_password": "synthetic"},
            username="retry-password-user",
        )
        _make_user(
            client, "retry-password-user", ["action.backup"],
            scope_all=False, devices=[device],
        )
        with _as("retry-password-user") as limited:
            assert limited.post(f"/api/jobs/{original}/retry-failed").status_code == 403
            assert 'id="job-retry-failed"' not in limited.get(f"/jobs/{original}").text


def test_non_full_retry_rejects_saved_free_form_commands(client):
    with FakeRouter(username="tikpilot", password="s3cret") as router:
        device = _add_device(client, router, "retry-saved-command")
        original = _finished_job(
            "cli", [device], ["error"], {"script": "/system identity print"},
            username="retry-command-user",
        )
        _make_user(
            client, "retry-command-user", ["action.cli"],
            scope_all=False, devices=[device],
        )
        with _as("retry-command-user") as limited:
            assert limited.post(f"/api/jobs/{original}/retry-failed").status_code == 403
            assert 'id="job-retry-failed"' not in limited.get(f"/jobs/{original}").text
