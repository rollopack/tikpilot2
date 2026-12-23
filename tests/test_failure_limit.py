"""Failure limits stop unscheduled upgrade items without interrupting active work."""

from threading import Event
from time import monotonic, sleep

import pytest

from tests.fake_router import FakeRouter
from tests.test_app import _add_device, client  # noqa: F401


def _wait_until(predicate, timeout=8):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if predicate():
            return True
        sleep(0.02)
    return False


def _start_upgrade(worker, execute, devices, failure_limit):
    job = worker.create_job(
        "upgrade_ros", devices, {"failure_limit": failure_limit}, "limit-test",
        scheduled_at="2099-01-01 00:00:00",
    )
    execute("UPDATE jobs SET scheduled_at=NULL WHERE id=?", (job,))
    worker.notify()
    return job


@pytest.mark.parametrize("failure", ["device", "timeout"])
def test_failure_limit_skips_remaining_devices(client, monkeypatch, failure):
    from app import worker
    from app.actions import get_action
    from app.database import execute, query, query_one
    from app.job_admission import JobAdmission
    from app.mikrotik import DeviceError

    monkeypatch.setattr(worker, "_admission", JobAdmission(1))
    calls = []

    def fail(_connection, device, _params):
        calls.append(device["id"])
        if failure == "timeout":
            raise TimeoutError("synthetic timeout")
        raise DeviceError("synthetic error")

    monkeypatch.setattr(get_action("upgrade_ros"), "handler", fail)
    with FakeRouter(username="tikpilot", password="s3cret") as router:
        devices = [_add_device(client, router, f"failure-limit-{i}") for i in range(3)]
        job = _start_upgrade(worker, execute, devices, "1")
        assert _wait_until(
            lambda: query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"] == "done"
        )
        items = query(
            "SELECT status, result FROM job_items WHERE job_id=? ORDER BY id", (job,)
        )
        assert calls == [devices[0]]
        assert [row["status"] for row in items] == ["error", "skipped", "skipped"]
        assert all("failure limit" in row["result"].lower() for row in items[1:])
        summary = query_one("SELECT done, total, fail_count FROM jobs WHERE id=?", (job,))
        assert summary["done"] == summary["total"] == 3
        assert summary["fail_count"] == 1
        page = client.get(f"/jobs/{job}").text
        assert 'id="job-stop-notice">' in page
        assert 'role="status">Stopped after reaching the failure limit' in page


def test_failure_limit_lets_already_started_devices_finish(client, monkeypatch):
    from app import worker
    from app.actions import get_action
    from app.database import execute, query, query_one
    from app.job_admission import JobAdmission
    from app.mikrotik import DeviceError

    monkeypatch.setattr(worker, "_admission", JobAdmission(2))
    second_started, release_second = Event(), Event()
    calls = []
    devices = []

    def handler(_connection, device, _params):
        calls.append(device["id"])
        if device["id"] == devices[0]:
            assert second_started.wait(5)
            raise DeviceError("synthetic error")
        second_started.set()
        assert release_second.wait(8)
        return "ok"

    monkeypatch.setattr(get_action("upgrade_ros"), "handler", handler)
    with FakeRouter(username="tikpilot", password="s3cret") as router:
        devices.extend(_add_device(client, router, f"failure-parallel-{i}") for i in range(3))
        job = _start_upgrade(worker, execute, devices, 1)
        try:
            assert second_started.wait(5)
            assert _wait_until(
                lambda: query_one(
                    "SELECT status FROM job_items WHERE job_id=? AND device_id=?",
                    (job, devices[2]),
                )["status"] == "skipped"
            )
            assert query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"] == "running"
            assert devices[2] not in calls
        finally:
            release_second.set()
            assert _wait_until(
                lambda: query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"] == "done"
            )
        assert [row["status"] for row in query(
            "SELECT status FROM job_items WHERE job_id=? ORDER BY id", (job,)
        )] == ["error", "ok", "skipped"]


@pytest.mark.parametrize("value", ["-1", "1.5", "abc", "1000001", True, "9" * 5000, "0" * 5000])
def test_invalid_failure_limit_is_rejected_before_queueing(client, value):
    from app.database import query_one

    with FakeRouter(username="tikpilot", password="s3cret") as router:
        device = _add_device(client, router, f"failure-invalid-{str(value)[:20]}")
        before = query_one("SELECT COUNT(*) AS n FROM jobs")["n"]
        response = client.post("/api/jobs", json={
            "action": "upgrade_ros",
            "device_ids": [device],
            "params": {"failure_limit": value},
            "scheduled_at": "2099-01-01T00:00",
        })
        assert response.status_code == 400
        assert query_one("SELECT COUNT(*) AS n FROM jobs")["n"] == before


def test_upgrade_exposes_disabled_failure_limit_by_default(client):
    response = client.get("/api/actions")
    assert response.status_code == 200
    actions = response.json()
    upgrade = next(action for action in actions if action["name"] == "upgrade_ros")
    limit = next(param for param in upgrade["params"] if param["name"] == "failure_limit")
    assert limit["default"] == "0"


def test_failure_limit_rechecks_after_waiting_for_session(client, monkeypatch):
    from app import worker
    from app.actions import get_action
    from app.database import execute, query_one
    from app.job_admission import JobAdmission
    from app.mikrotik import DeviceError

    monkeypatch.setattr(worker, "_admission", JobAdmission(2))
    release_failure = Event()
    devices = []
    connected = []
    connect = worker.sessions.pool._connect

    def tracked_connect(device):
        connected.append(device["id"])
        return connect(device)

    def handler(_connection, device, _params):
        if device["id"] == devices[0]:
            assert release_failure.wait(8)
            raise DeviceError("synthetic error")
        return "unexpected"

    monkeypatch.setattr(worker.sessions.pool, "_connect", tracked_connect)
    monkeypatch.setattr(get_action("upgrade_ros"), "handler", handler)
    with FakeRouter(username="tikpilot", password="s3cret") as router:
        devices.extend(_add_device(client, router, f"failure-session-{i}") for i in range(2))
        lock = worker.sessions.pool._lock_for(devices[1])
        lock.acquire()
        job = _start_upgrade(worker, execute, devices, "1")
        try:
            assert _wait_until(
                lambda: query_one(
                    "SELECT result FROM job_items WHERE job_id=? AND device_id=?",
                    (job, devices[1]),
                )["result"] == "Waiting for the monitoring session"
            )
            release_failure.set()
            assert _wait_until(
                lambda: query_one(
                    "SELECT status FROM job_items WHERE job_id=? AND device_id=?",
                    (job, devices[0]),
                )["status"] == "error"
            )
        finally:
            release_failure.set()
            lock.release()
            assert _wait_until(
                lambda: query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"] == "done"
            )
        assert devices[1] not in connected
        item = query_one(
            "SELECT status, result FROM job_items WHERE job_id=? AND device_id=?",
            (job, devices[1]),
        )
        assert item["status"] == "skipped"
        assert "failure limit" in item["result"].lower()


def test_zero_failure_limit_preserves_existing_behavior(client, monkeypatch):
    from app import worker
    from app.actions import get_action
    from app.database import execute, query, query_one
    from app.job_admission import JobAdmission
    from app.mikrotik import DeviceError

    monkeypatch.setattr(worker, "_admission", JobAdmission(1))
    calls = []

    def fail(_connection, device, _params):
        calls.append(device["id"])
        raise DeviceError("synthetic error")

    monkeypatch.setattr(get_action("upgrade_ros"), "handler", fail)
    with FakeRouter(username="tikpilot", password="s3cret") as router:
        devices = [_add_device(client, router, f"failure-disabled-{i}") for i in range(2)]
        job = _start_upgrade(worker, execute, devices, "0")
        assert _wait_until(
            lambda: query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"] == "done"
        )
        assert calls == devices
        assert [row["status"] for row in query(
            "SELECT status FROM job_items WHERE job_id=? ORDER BY id", (job,)
        )] == ["error", "error"]


def test_failure_limit_stops_after_unexpected_item_error(client, monkeypatch):
    from app import worker
    from app.database import execute, query, query_one
    from app.job_admission import JobAdmission

    monkeypatch.setattr(worker, "_admission", JobAdmission(1))
    calls = []

    def fail(_job_id, _action, item, _params, **_kwargs):
        calls.append(item["device_id"])
        raise RuntimeError("synthetic worker error")

    monkeypatch.setattr(worker, "_run_item", fail)
    with FakeRouter(username="tikpilot", password="s3cret") as router:
        devices = [_add_device(client, router, f"failure-internal-{i}") for i in range(2)]
        job = _start_upgrade(worker, execute, devices, "1")
        assert _wait_until(
            lambda: query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"] == "done"
        )
        assert calls == [devices[0]]
        assert [row["status"] for row in query(
            "SELECT status FROM job_items WHERE job_id=? ORDER BY id", (job,)
        )] == ["error", "skipped"]
