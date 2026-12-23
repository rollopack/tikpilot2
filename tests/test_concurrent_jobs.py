"""Regression tests for concurrent execution of independent jobs."""

from contextlib import ExitStack
from threading import Event, Lock, Thread
from time import monotonic, sleep

import pytest

from tests.fake_router import FakeRouter
from tests.test_app import _add_device, _only_enabled_devices, client  # noqa: F401


def _wait_until(predicate, timeout=5):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if predicate():
            return True
        sleep(0.02)
    return False


def _queue(worker, execute, action, device, params=None):
    job = worker.create_job(
        action, [device], params or {}, "concurrency-test",
        scheduled_at="2099-01-01 00:00:00",
    )
    execute("UPDATE jobs SET scheduled_at=NULL WHERE id=?", (job,))
    worker.notify()
    return job


def test_dispatcher_runs_jobs_for_distinct_routers_concurrently(client, monkeypatch):
    from app import worker
    from app.actions import get_action
    from app.database import execute, query_one

    entered = Event()
    both_entered = Event()
    release = Event()
    calls = []
    guard = Lock()

    def handler(_connection, device, _params):
        with guard:
            calls.append(device["id"])
            entered.set()
            if len(calls) == 2:
                both_entered.set()
        if not release.wait(8):
            raise TimeoutError("test did not release the simulated operation")
        return "ok"

    monkeypatch.setattr(get_action("check"), "handler", handler)
    with FakeRouter(username="tikpilot", password="s3cret") as first, \
            FakeRouter(username="tikpilot", password="s3cret") as second:
        devices = [
            _add_device(client, first, "concurrency-first"),
            _add_device(client, second, "concurrency-second"),
        ]
        jobs = [
            worker.create_job("check", [device], {}, "concurrency-test",
                              scheduled_at="2099-01-01 00:00:00")
            for device in devices
        ]
        try:
            execute(
                "UPDATE jobs SET scheduled_at = NULL WHERE id IN (?, ?)", jobs
            )
            worker.notify()
            assert entered.wait(5), "first job did not start"
            assert both_entered.wait(3), "second job waited for the first job"
        finally:
            release.set()
            deadline = monotonic() + 10
            while monotonic() < deadline:
                if all(
                    query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"]
                    in ("done", "cancelled")
                    for job in jobs
                ):
                    break
                sleep(0.05)


def test_queued_job_reports_when_all_coordinators_are_busy(client, monkeypatch):
    from app import worker
    from app.actions import get_action
    from app.database import execute, query_one

    monkeypatch.setattr(worker.settings, "max_workers", 1)
    started, release = Event(), Event()

    def handler(_connection, _device, _params):
        started.set()
        assert release.wait(8)
        return "ok"

    monkeypatch.setattr(get_action("check"), "handler", handler)
    with FakeRouter(username="tikpilot", password="s3cret") as first, \
            FakeRouter(username="tikpilot", password="s3cret") as second:
        devices = [_add_device(client, first, "slot-wait-0"),
                   _add_device(client, second, "slot-wait-1")]
        first_job = _queue(worker, execute, "check", devices[0])
        second_job = None
        try:
            assert started.wait(5)
            second_job = _queue(worker, execute, "check", devices[1])
            assert _wait_until(lambda: query_one(
                "SELECT result FROM job_items WHERE job_id=?", (second_job,)
            )["result"] == "Waiting for an available job slot")
            assert "Waiting for an available job slot" in client.get(
                f"/jobs/{second_job}/items"
            ).text
        finally:
            if second_job is not None:
                worker.cancel_job(second_job)
            release.set()
            assert _wait_until(lambda: query_one(
                "SELECT status FROM jobs WHERE id=?", (first_job,)
            )["status"] == "done")


def test_cancelling_job_waiting_for_same_router_never_starts_it(client, monkeypatch):
    from app import worker
    from app.actions import get_action
    from app.database import execute, query_one

    entered, release = Event(), Event()
    calls = []

    def handler(_connection, _device, params):
        calls.append(params["_job_id"])
        entered.set()
        assert release.wait(8)
        return "ok"

    monkeypatch.setattr(get_action("check"), "handler", handler)
    with FakeRouter(username="tikpilot", password="s3cret") as router:
        device = _add_device(client, router, "concurrency-same")
        first = _queue(worker, execute, "check", device)
        second = None
        try:
            assert entered.wait(5)
            second = _queue(worker, execute, "check", device)
            assert _wait_until(
                lambda: bool(query_one(
                    "SELECT result FROM job_items WHERE job_id=?", (second,)
                )["result"])
            )
            assert query_one("SELECT status FROM jobs WHERE id=?", (second,))["status"] == "pending"
            item = query_one("SELECT status, result FROM job_items WHERE job_id=?", (second,))
            assert item["status"] == "pending"
            assert item["result"] == "Waiting for another job on a selected router"
            assert item["result"] in client.get(f"/jobs/{second}/items").text
            worker.cancel_job(second)
            assert _wait_until(
                lambda: query_one("SELECT status FROM jobs WHERE id=?", (second,))["status"]
                == "cancelled"
            )
            item = query_one("SELECT status FROM job_items WHERE job_id=?", (second,))
            assert item["status"] == "skipped"
            assert calls == [first]
        finally:
            release.set()
            assert _wait_until(
                lambda: query_one("SELECT status FROM jobs WHERE id=?", (first,))["status"]
                == "done"
            )


def test_serial_action_blocks_other_jobs_on_different_routers(client, monkeypatch):
    from app import worker
    from app.actions import get_action
    from app.database import execute, query_one

    serial_entered, other_entered, release = Event(), Event(), Event()

    def serial_handler(_connection, _device, _params):
        serial_entered.set()
        assert release.wait(8)
        return "ok"

    def other_handler(_connection, _device, _params):
        other_entered.set()
        return "ok"

    monkeypatch.setattr(get_action("secure_services"), "handler", serial_handler)
    monkeypatch.setattr(get_action("check"), "handler", other_handler)
    with FakeRouter(username="tikpilot", password="s3cret") as first_router, \
            FakeRouter(username="tikpilot", password="s3cret") as second_router:
        first_device = _add_device(client, first_router, "concurrency-serial")
        second_device = _add_device(client, second_router, "concurrency-other")
        first = _queue(worker, execute, "secure_services", first_device)
        second = None
        try:
            assert serial_entered.wait(5)
            second = _queue(worker, execute, "check", second_device)
            assert _wait_until(
                lambda: bool(query_one(
                    "SELECT result FROM job_items WHERE job_id=?", (second,)
                )["result"])
            )
            assert query_one("SELECT status FROM jobs WHERE id=?", (second,))["status"] == "pending"
            assert not other_entered.wait(0.3)
            item = query_one("SELECT status, result FROM job_items WHERE job_id=?", (second,))
            assert item["status"] == "pending"
            assert item["result"] == "Waiting for an earlier serial job"
        finally:
            release.set()
            if second is not None:
                assert _wait_until(
                    lambda: query_one("SELECT status FROM jobs WHERE id=?", (second,))["status"]
                    == "done"
                )
            assert _wait_until(
                lambda: query_one("SELECT status FROM jobs WHERE id=?", (first,))["status"]
                == "done"
            )
    assert other_entered.is_set()


def test_unexpected_worker_error_finishes_job_and_releases_capacity(client, monkeypatch):
    from app import worker
    from app.database import execute, query_one

    def fail_item(*_args, **_kwargs):
        raise RuntimeError("synthetic worker failure")

    monkeypatch.setattr(worker, "_run_item", fail_item)
    with FakeRouter(username="tikpilot", password="s3cret") as router:
        device = _add_device(client, router, "concurrency-internal-error")
        job = _queue(worker, execute, "check", device)
        assert _wait_until(
            lambda: query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"]
            == "done"
        )
        result = query_one("SELECT * FROM jobs WHERE id=?", (job,))
        item = query_one("SELECT status FROM job_items WHERE job_id=?", (job,))
        assert result["done"] == result["fail_count"] == 1
        assert item["status"] == "error"


def test_global_limit_applies_across_jobs(client, monkeypatch):
    from app import worker
    from app.actions import get_action
    from app.database import execute, query_one
    from app.job_admission import JobAdmission

    monkeypatch.setattr(worker, "_admission", JobAdmission(2))
    two_entered, three_entered, release = Event(), Event(), Event()
    calls = []
    guard = Lock()

    def handler(_connection, device, _params):
        with guard:
            calls.append(device["id"])
            if len(calls) == 2:
                two_entered.set()
            if len(calls) == 3:
                three_entered.set()
        assert release.wait(8)
        return "ok"

    monkeypatch.setattr(get_action("check"), "handler", handler)
    with ExitStack() as stack:
        routers = [
            stack.enter_context(FakeRouter(username="tikpilot", password="s3cret"))
            for _ in range(3)
        ]
        devices = [
            _add_device(client, router, f"concurrency-limit-{index}")
            for index, router in enumerate(routers)
        ]
        jobs = []
        try:
            jobs = [_queue(worker, execute, "check", device) for device in devices]
            assert two_entered.wait(5)
            assert _wait_until(
                lambda: all(
                    query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"]
                    == "running"
                    for job in jobs
                )
            )
            assert not three_entered.wait(0.3)
        finally:
            release.set()
            assert _wait_until(
                lambda: all(
                    query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"]
                    == "done"
                    for job in jobs
                )
            )
        assert three_entered.is_set()


def test_monitor_skips_device_during_concurrent_job(client, monkeypatch):
    from app import monitor, worker
    from app.actions import get_action
    from app.database import execute, query_one

    entered, release = Event(), Event()
    checked = []

    def handler(_connection, _device, _params):
        entered.set()
        assert release.wait(8)
        return "ok"

    monkeypatch.setattr(get_action("check"), "handler", handler)
    monkeypatch.setattr(monitor, "_check_device", lambda device, full: checked.append(device["id"]))
    monkeypatch.setattr(monitor.settings, "monitor_interval", 0)
    with FakeRouter(username="tikpilot", password="s3cret") as first, \
            FakeRouter(username="tikpilot", password="s3cret") as second:
        busy = _add_device(client, first, "concurrency-monitor-busy")
        idle = _add_device(client, second, "concurrency-monitor-idle")
        job = _queue(worker, execute, "check", busy)
        try:
            assert entered.wait(5)
            monitor.run_cycle()
            assert busy not in checked
            assert idle in checked
        finally:
            release.set()
            assert _wait_until(
                lambda: query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"]
                == "done"
            )


def test_shutdown_does_not_start_items_waiting_for_a_router(client, monkeypatch):
    from app import worker
    from app.actions import get_action
    from app.database import execute, query_one

    entered, release = Event(), Event()
    calls = []

    def handler(_connection, _device, params):
        calls.append(params["_job_id"])
        entered.set()
        assert release.wait(10)
        return "ok"

    monkeypatch.setattr(get_action("check"), "handler", handler)
    with FakeRouter(username="tikpilot", password="s3cret") as router:
        device = _add_device(client, router, "concurrency-shutdown")
        first = _queue(worker, execute, "check", device)
        second = None
        stopping = None
        try:
            assert entered.wait(5)
            second = _queue(worker, execute, "check", device)
            assert _wait_until(
                lambda: bool(query_one(
                    "SELECT result FROM job_items WHERE job_id=?", (second,)
                )["result"])
            )
            assert query_one("SELECT status FROM jobs WHERE id=?", (second,))["status"] == "pending"
            stopping = Thread(target=worker.stop)
            stopping.start()
            assert _wait_until(worker._stop.is_set)
            assert query_one("SELECT status FROM jobs WHERE id=?", (second,))["status"] == "pending"
            item = query_one("SELECT status FROM job_items WHERE job_id=?", (second,))
            assert item["status"] == "pending"
            assert stopping.is_alive()
            assert calls == [first]
        finally:
            release.set()
            if stopping is not None:
                stopping.join(timeout=10)
                assert not stopping.is_alive()
            if second is not None:
                worker.cancel_job(second)
            worker.start()


def test_lifespan_stops_worker_before_monitor_closes_sessions(monkeypatch):
    import asyncio

    from app import main

    calls = []
    monkeypatch.setattr(main, "init_db", lambda: None)
    monkeypatch.setattr(main.worker, "recover_interrupted_jobs", lambda: None)
    monkeypatch.setattr(main, "ensure_wireguard_api_schema", lambda: None)
    monkeypatch.setattr(main, "_self_check", lambda: None)
    monkeypatch.setattr(main.syslog, "install_builtin_rules", lambda: None)
    monkeypatch.setattr(main.prefs, "apply", lambda: {})
    monkeypatch.setattr(main.snippets, "backfill_markers", lambda: 0)
    monkeypatch.setattr(main.operator, "rename_known", lambda: 0)
    monkeypatch.setattr(main.activity, "install", lambda: None)
    monkeypatch.setattr(main.worker, "start", lambda: None)
    monkeypatch.setattr(main.monitor, "start", lambda: None)
    monkeypatch.setattr(main.syslog, "start", lambda: None)
    monkeypatch.setattr(main.worker, "stop", lambda: calls.append("worker"))
    monkeypatch.setattr(main.monitor, "stop", lambda: calls.append("monitor"))
    monkeypatch.setattr(main.syslog, "stop", lambda: calls.append("syslog"))

    async def exercise():
        async with main.lifespan(main.app):
            pass

    asyncio.run(exercise())
    assert calls.index("worker") < calls.index("monitor")


def test_fast_scheduled_job_keeps_its_final_result(client, monkeypatch):
    from app import worker
    from app.database import execute, query_one

    with FakeRouter(username="tikpilot", password="s3cret") as router:
        device = _add_device(client, router, "concurrency-fast-schedule")
        response = client.post("/api/backup-schedules", json={
            "target": "all", "at_time": "03:00",
        })
        assert response.status_code == 200
        rule = dict(query_one("SELECT * FROM backup_schedules ORDER BY id DESC LIMIT 1"))
        create = worker.create_job

        def finish_before_return(*args, **kwargs):
            job_id = create(*args, **kwargs, scheduled_at="2099-01-01 00:00:00")
            execute("UPDATE job_items SET status='ok' WHERE job_id=?", (job_id,))
            execute("UPDATE jobs SET status='done', done=total, ok_count=total WHERE id=?",
                    (job_id,))
            worker._update_scheduled_backup_result(job_id, rule["id"], "done")
            return job_id

        monkeypatch.setattr(worker, "create_job", finish_before_return)
        with _only_enabled_devices([device]):
            worker._run_schedule(rule)
        result = query_one(
            "SELECT last_result FROM backup_schedules WHERE id=?", (rule["id"],)
        )["last_result"]
        assert "completed" in result
        assert "1 succeeded" in result


def test_older_scheduled_job_cannot_replace_newer_outcome(client):
    from app import worker
    from app.database import execute, query_one

    with FakeRouter(username="tikpilot", password="s3cret") as router:
        device = _add_device(client, router, "concurrency-overlapping-schedules")
        response = client.post("/api/backup-schedules", json={
            "target": "all", "at_time": "03:00",
        })
        assert response.status_code == 200
        rule = query_one("SELECT id FROM backup_schedules ORDER BY id DESC LIMIT 1")
        jobs = [
            worker.create_job(
                "backup", [device], {}, "scheduler",
                schedule_id=rule["id"], scheduled_at="2099-01-01 00:00:00",
            )
            for _ in range(2)
        ]
        for job in jobs:
            execute("UPDATE job_items SET status='ok' WHERE job_id=?", (job,))
            execute("UPDATE jobs SET status='done', done=total, ok_count=total WHERE id=?",
                    (job,))
        worker._update_scheduled_backup_result(jobs[1], rule["id"], "done")
        worker._update_scheduled_backup_result(jobs[0], rule["id"], "done")
        result = query_one(
            "SELECT last_result FROM backup_schedules WHERE id=?", (rule["id"],)
        )["last_result"]
        assert result.startswith(f"Job {jobs[1]}:")


def test_scheduled_retention_finishes_before_next_job_on_same_router(client, monkeypatch):
    from app import worker
    from app.actions import get_action
    from app.database import execute, query_one, utcnow

    pruning, release_prune, next_started = Event(), Event(), Event()

    def backup_handler(_connection, device, params):
        execute(
            "INSERT INTO backups (device_id, device_name, job_id, kind, filename, size, "
            "created_at) VALUES (?, ?, ?, 'export', ?, 1, ?)",
            (device["id"], device["name"], params["_job_id"], "synthetic.rsc", utcnow()),
        )
        return "ok"

    def prune(_device_ids, _keep):
        pruning.set()
        assert release_prune.wait(8)
        return 0

    def check_handler(_connection, _device, _params):
        next_started.set()
        return "ok"

    monkeypatch.setattr(get_action("backup"), "handler", backup_handler)
    monkeypatch.setattr(get_action("check"), "handler", check_handler)
    monkeypatch.setattr(worker, "prune_backups", prune)
    with FakeRouter(username="tikpilot", password="s3cret") as router:
        device = _add_device(client, router, "concurrency-retention")
        response = client.post("/api/backup-schedules", json={
            "target": "all", "at_time": "03:00", "keep": 1,
        })
        assert response.status_code == 200
        rule = query_one("SELECT id FROM backup_schedules ORDER BY id DESC LIMIT 1")
        backup = worker.create_job(
            "backup", [device], {"_scheduled_keep": 1}, "scheduler",
            schedule_id=rule["id"], scheduled_at="2099-01-01 00:00:00",
        )
        execute("UPDATE jobs SET scheduled_at=NULL WHERE id=?", (backup,))
        worker.notify()
        check = None
        try:
            assert pruning.wait(5)
            check = _queue(worker, execute, "check", device)
            assert _wait_until(
                lambda: bool(query_one(
                    "SELECT result FROM job_items WHERE job_id=?", (check,)
                )["result"])
            )
            assert query_one("SELECT status FROM jobs WHERE id=?", (check,))["status"] == "pending"
            assert not next_started.wait(0.3)
        finally:
            release_prune.set()
            assert _wait_until(
                lambda: query_one("SELECT status FROM jobs WHERE id=?", (backup,))["status"]
                == "done"
            )
            if check is not None:
                assert _wait_until(
                    lambda: query_one("SELECT status FROM jobs WHERE id=?", (check,))["status"]
                    == "done"
                )
    assert next_started.is_set()


def test_retention_failure_remains_visible_in_scheduled_outcome(client, monkeypatch):
    from app import worker
    from app.actions import get_action
    from app.database import execute, query_one, utcnow

    def backup_handler(_connection, device, params):
        execute(
            "INSERT INTO backups (device_id, device_name, job_id, kind, filename, size, "
            "created_at) VALUES (?, ?, ?, 'export', ?, 1, ?)",
            (device["id"], device["name"], params["_job_id"], "synthetic.rsc", utcnow()),
        )
        return "ok"

    def fail_retention(_device_ids, _keep):
        raise OSError("synthetic retention failure")

    monkeypatch.setattr(get_action("backup"), "handler", backup_handler)
    monkeypatch.setattr(worker, "prune_backups", fail_retention)
    with FakeRouter(username="tikpilot", password="s3cret") as router:
        device = _add_device(client, router, "concurrency-retention-error")
        response = client.post("/api/backup-schedules", json={
            "target": "all", "at_time": "03:00", "keep": 1,
        })
        assert response.status_code == 200
        rule = query_one("SELECT id FROM backup_schedules ORDER BY id DESC LIMIT 1")
        job = worker.create_job(
            "backup", [device], {"_scheduled_keep": 1}, "scheduler",
            schedule_id=rule["id"], scheduled_at="2099-01-01 00:00:00",
        )
        execute("UPDATE jobs SET scheduled_at=NULL WHERE id=?", (job,))
        worker.notify()
        assert _wait_until(
            lambda: "retention cleanup failed" in (query_one(
                "SELECT last_result FROM backup_schedules WHERE id=?", (rule["id"],)
            )["last_result"] or "")
        )
        result = query_one("SELECT status, fail_count FROM jobs WHERE id=?", (job,))
        assert result["status"] == "done"
        assert result["fail_count"] == 0


@pytest.mark.parametrize("probe", ["session", "tcp"])
@pytest.mark.parametrize("full", [False, True])
def test_monitor_skips_speedtest_secondary_router(client, monkeypatch, probe, full):
    from app import monitor, worker
    from app.actions import get_action
    from app.database import execute, query_one

    entered, release = Event(), Event()

    def handler(_connection, _device, _params):
        entered.set()
        assert release.wait(8)
        return "ok"

    monkeypatch.setattr(get_action("speedtest"), "handler", handler)
    monkeypatch.setattr(monitor.settings, "monitor_probe_method", probe)
    monkeypatch.setattr(monitor.settings, "monitor_session_timeout", 0.05)
    monkeypatch.setattr(monitor.settings, "monitor_interval", 0)
    with FakeRouter(username="tikpilot", password="s3cret") as first, \
            FakeRouter(username="tikpilot", password="s3cret") as second:
        source = _add_device(client, first, "speed-monitor-source")
        target = _add_device(client, second, "speed-monitor-target")
        with _only_enabled_devices([source, target]):
            job = worker.create_job(
                "speedtest", [source], {"target_id": target}, "speed-monitor-test",
                scheduled_at="2099-01-01 00:00:00",
            )
            execute("UPDATE jobs SET scheduled_at=NULL WHERE id=?", (job,))
            worker.notify()
            try:
                assert entered.wait(5)
                monitor.run_cycle(full=full)
                assert query_one(
                    "SELECT status FROM devices WHERE id=?", (target,)
                )["status"] == "unknown"
            finally:
                release.set()
                assert _wait_until(
                    lambda: query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"]
                    == "done"
                )


def test_speedtest_waits_for_inflight_tcp_monitor_on_target(client, monkeypatch):
    from contextlib import contextmanager

    from app import monitor, worker
    from app.actions import get_action
    from app.database import execute, query_one

    monitoring, waiting, release, started = Event(), Event(), Event(), Event()
    target_id = None
    reserve_external = worker.sessions.pool.reserve_external

    @contextmanager
    def track_reservation(device_id, **kwargs):
        waiting.set()
        with reserve_external(device_id, **kwargs) as acquired:
            yield acquired

    def probe(device):
        if device["id"] == target_id:
            monitoring.set()
            assert release.wait(8)
        return True, ""

    monkeypatch.setattr(monitor.settings, "monitor_probe_method", "tcp")
    monkeypatch.setattr(monitor.settings, "monitor_interval", 0)
    monkeypatch.setattr(monitor, "_tcp_probe", probe)
    monkeypatch.setattr(worker.sessions.pool, "reserve_external", track_reservation)
    monkeypatch.setattr(
        get_action("speedtest"), "handler", lambda *_args: (started.set() or "ok")
    )
    with FakeRouter(username="tikpilot", password="s3cret") as first, \
            FakeRouter(username="tikpilot", password="s3cret") as second:
        source = _add_device(client, first, "tcp-monitor-source")
        target_id = _add_device(client, second, "tcp-monitor-target")
        with _only_enabled_devices([source, target_id]):
            thread = Thread(target=monitor.run_cycle)
            thread.start()
            job = None
            try:
                assert monitoring.wait(5)
                job = worker.create_job(
                    "speedtest", [source], {"target_id": target_id}, "speed-monitor-test",
                    scheduled_at="2099-01-01 00:00:00",
                )
                execute("UPDATE jobs SET scheduled_at=NULL WHERE id=?", (job,))
                worker.notify()
                assert waiting.wait(5)
                assert not started.is_set()
                release.set()
                assert started.wait(5)
            finally:
                release.set()
                thread.join(timeout=10)
                assert not thread.is_alive()
                if job is not None:
                    assert _wait_until(
                        lambda: query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"]
                        == "done"
                    )


def test_speedtest_can_be_cancelled_while_secondary_session_is_busy(client, monkeypatch):
    from contextlib import contextmanager

    from app import worker
    from app.actions import get_action
    from app.database import execute, query_one

    waiting, invoked = Event(), Event()
    original_reserve = worker.sessions.pool.reserve_external

    @contextmanager
    def track_reservation(device_id, **kwargs):
        waiting.set()
        with original_reserve(device_id, **kwargs) as acquired:
            yield acquired

    monkeypatch.setattr(worker.sessions.pool, "reserve_external", track_reservation)
    monkeypatch.setattr(
        get_action("speedtest"), "handler",
        lambda *_args: (invoked.set() or "ok"),
    )
    with FakeRouter(username="tikpilot", password="s3cret") as first, \
            FakeRouter(username="tikpilot", password="s3cret") as second:
        source = _add_device(client, first, "speed-wait-source")
        target = _add_device(client, second, "speed-wait-target")
        target_lock = worker.sessions.pool._lock_for(target)
        target_lock.acquire()
        job = worker.create_job(
            "speedtest", [source], {"target_id": target}, "speed-wait-test",
            scheduled_at="2099-01-01 00:00:00",
        )
        try:
            execute("UPDATE jobs SET scheduled_at=NULL WHERE id=?", (job,))
            worker.notify()
            assert waiting.wait(5)
            worker.cancel_job(job)
            assert _wait_until(
                lambda: query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"]
                == "cancelled"
            )
            assert query_one(
                "SELECT status FROM job_items WHERE job_id=?", (job,)
            )["status"] == "skipped"
            assert not invoked.is_set()
        finally:
            target_lock.release()


def test_waiting_jobs_on_one_router_do_not_block_an_independent_job(client, monkeypatch):
    from app import worker
    from app.actions import get_action
    from app.database import execute, query_one
    from app.job_admission import JobAdmission

    monkeypatch.setattr(worker.settings, "max_workers", 2)
    monkeypatch.setattr(worker, "_admission", JobAdmission(2))
    first_entered, independent_entered, release = Event(), Event(), Event()
    devices = []

    def handler(_connection, device, _params):
        if device["id"] == devices[0]:
            first_entered.set()
            assert release.wait(8)
        else:
            independent_entered.set()
        return "ok"

    monkeypatch.setattr(get_action("check"), "handler", handler)
    with FakeRouter(username="tikpilot", password="s3cret") as first_router, \
            FakeRouter(username="tikpilot", password="s3cret") as second_router:
        devices.extend([
            _add_device(client, first_router, "queue-contended"),
            _add_device(client, second_router, "queue-independent"),
        ])
        first = _queue(worker, execute, "check", devices[0])
        waiting = independent = None
        try:
            assert first_entered.wait(5)
            waiting = _queue(worker, execute, "check", devices[0])
            assert _wait_until(
                lambda: bool(query_one(
                    "SELECT result FROM job_items WHERE job_id=?", (waiting,)
                )["result"])
            )
            independent = _queue(worker, execute, "check", devices[1])
            assert independent_entered.wait(3)
        finally:
            if waiting is not None:
                worker.cancel_job(waiting)
            release.set()
            assert _wait_until(
                lambda: all(
                    query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"]
                    in ("done", "cancelled")
                    for job in (first, waiting, independent) if job is not None
                )
            )


def test_batch_pauses_do_not_block_independent_jobs(client, monkeypatch):
    from app import worker
    from app.actions import get_action
    from app.database import execute, query_one
    from app.job_admission import JobAdmission

    monkeypatch.setattr(worker.settings, "max_workers", 2)
    monkeypatch.setattr(worker, "_admission", JobAdmission(2))
    independent_started = Event()

    def handler(_connection, _device, params):
        if params.get("marker") == "independent":
            independent_started.set()
        return "ok"

    monkeypatch.setattr(get_action("check"), "handler", handler)
    with ExitStack() as stack:
        routers = [stack.enter_context(FakeRouter(username="tikpilot", password="s3cret"))
                   for _ in range(5)]
        devices = [_add_device(client, router, f"pause-saturation-{index}")
                   for index, router in enumerate(routers)]
        jobs = []
        try:
            for group in (devices[:2], devices[2:4]):
                job = worker.create_job(
                    "check", group, {"batch_size": "1", "batch_pause": "15"},
                    "pause-test", scheduled_at="2099-01-01 00:00:00",
                )
                jobs.append(job)
                execute("UPDATE jobs SET scheduled_at=NULL WHERE id=?", (job,))
                worker.notify()
            assert _wait_until(lambda: all(
                query_one("SELECT done FROM jobs WHERE id=?", (job,))["done"] == 1
                for job in jobs
            ))
            independent = _queue(worker, execute, "check", devices[4], {"marker": "independent"})
            jobs.append(independent)
            assert independent_started.wait(3)
        finally:
            for job in jobs[:2]:
                worker.cancel_job(job)
            assert _wait_until(lambda: all(
                query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"]
                in ("done", "cancelled") for job in jobs
            ), timeout=10)


def test_monitor_sessions_do_not_block_independent_jobs(client, monkeypatch):
    from app import worker
    from app.actions import get_action
    from app.database import execute, query_one
    from app.job_admission import JobAdmission

    monkeypatch.setattr(worker.settings, "max_workers", 2)
    monkeypatch.setattr(worker, "_admission", JobAdmission(2))
    independent_started = Event()
    monkeypatch.setattr(
        get_action("check"), "handler",
        lambda _connection, _device, params:
            (independent_started.set() or "ok") if params.get("independent") else "ok",
    )
    with ExitStack() as stack:
        routers = [stack.enter_context(FakeRouter(username="tikpilot", password="s3cret"))
                   for _ in range(3)]
        devices = [_add_device(client, router, f"monitor-saturation-{index}")
                   for index, router in enumerate(routers)]
        locks = [worker.sessions.pool._lock_for(device) for device in devices[:2]]
        for lock in locks:
            lock.acquire()
        jobs = []
        try:
            for device in devices[:2]:
                jobs.append(_queue(worker, execute, "check", device))
            assert _wait_until(lambda: all(
                query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"] == "running"
                for job in jobs
            ))
            jobs.append(_queue(worker, execute, "check", devices[2], {"independent": True}))
            assert independent_started.wait(3)
        finally:
            for job in jobs[:2]:
                worker.cancel_job(job)
            for lock in locks:
                lock.release()
            assert _wait_until(lambda: all(
                query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"]
                in ("done", "cancelled") for job in jobs
            ), timeout=10)


def test_busy_monitor_session_does_not_block_other_devices_in_batch(client, monkeypatch):
    from app import worker
    from app.actions import get_action
    from app.database import execute, query_one

    calls = []
    second_started, next_batch_started = Event(), Event()
    devices = []

    def handler(_connection, device, _params):
        calls.append(device["id"])
        if device["id"] == devices[1]:
            second_started.set()
        if device["id"] == devices[2]:
            next_batch_started.set()
        return "ok"

    monkeypatch.setattr(get_action("check"), "handler", handler)
    with ExitStack() as stack:
        routers = [stack.enter_context(FakeRouter(username="tikpilot", password="s3cret"))
                   for _ in range(3)]
        devices.extend(_add_device(client, router, f"monitor-batch-{index}")
                       for index, router in enumerate(routers))
        lock = worker.sessions.pool._lock_for(devices[0])
        lock.acquire()
        job = worker.create_job(
            "check", devices, {"batch_size": "2"}, "monitor-test",
            scheduled_at="2099-01-01 00:00:00",
        )
        try:
            execute("UPDATE jobs SET scheduled_at=NULL WHERE id=?", (job,))
            worker.notify()
            assert second_started.wait(3)
            assert not next_batch_started.is_set()
            assert devices[0] not in calls
        finally:
            lock.release()
            assert _wait_until(
                lambda: query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"] == "done"
            )
        assert next_batch_started.is_set()
        assert calls.index(devices[0]) < calls.index(devices[2])


@pytest.mark.parametrize("shutdown", [False, True])
def test_waiting_for_monitor_can_be_cancelled_or_interrupted(client, monkeypatch, shutdown):
    from app import worker
    from app.actions import get_action
    from app.database import execute, query_one

    invoked = Event()
    monkeypatch.setattr(
        get_action("check"), "handler", lambda *_args: (invoked.set() or "ok")
    )
    with FakeRouter(username="tikpilot", password="s3cret") as router:
        device = _add_device(client, router, "monitor-wait-interrupt")
        lock = worker.sessions.pool._lock_for(device)
        lock.acquire()
        job = _queue(worker, execute, "check", device)
        try:
            assert _wait_until(lambda: query_one(
                "SELECT result FROM job_items WHERE job_id=?", (job,)
            )["result"] == "Waiting for the monitoring session")
            if shutdown:
                worker.stop()
            else:
                worker.cancel_job(job)
            assert _wait_until(lambda: query_one(
                "SELECT status FROM jobs WHERE id=?", (job,)
            )["status"] == ("done" if shutdown else "cancelled"))
            assert query_one(
                "SELECT status FROM job_items WHERE job_id=?", (job,)
            )["status"] == ("error" if shutdown else "skipped")
            assert not invoked.is_set()
        finally:
            lock.release()
            if shutdown:
                worker.start()


def test_cancellation_is_rechecked_before_connecting_reserved_session(client, monkeypatch):
    from contextlib import contextmanager

    from app import worker
    from app.actions import get_action
    from app.database import execute, query_one

    original_borrow = worker.sessions.pool.borrow
    invoked = Event()
    job = None

    @contextmanager
    def cancel_before_connect(device, **kwargs):
        worker.cancel_job(job)
        with original_borrow(device, **kwargs) as session:
            yield session

    monkeypatch.setattr(worker.sessions.pool, "borrow", cancel_before_connect)
    monkeypatch.setattr(
        get_action("check"), "handler", lambda *_args: (invoked.set() or "ok")
    )
    with FakeRouter(username="tikpilot", password="s3cret") as router:
        device = _add_device(client, router, "monitor-preflight-cancel")
        job = worker.create_job(
            "check", [device], {}, "monitor-test", scheduled_at="2099-01-01 00:00:00"
        )
        execute("UPDATE jobs SET scheduled_at=NULL WHERE id=?", (job,))
        worker.notify()
        assert _wait_until(
            lambda: query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"] == "cancelled"
        )
        assert query_one(
            "SELECT status FROM job_items WHERE job_id=?", (job,)
        )["status"] == "skipped"
        assert not invoked.is_set()


@pytest.mark.parametrize("shutdown", [False, True])
def test_paused_job_resumes_or_is_interrupted_on_shutdown(client, monkeypatch, shutdown):
    from app import worker
    from app.actions import get_action
    from app.database import execute, query, query_one

    calls = []
    monkeypatch.setattr(
        get_action("check"), "handler",
        lambda _connection, device, _params: (calls.append(device["id"]) or "ok"),
    )
    with FakeRouter(username="tikpilot", password="s3cret") as first, \
            FakeRouter(username="tikpilot", password="s3cret") as second:
        devices = [
            _add_device(client, first, "pause-resume-0"),
            _add_device(client, second, "pause-resume-1"),
        ]
        job = worker.create_job(
            "check", devices, {"batch_size": "1", "batch_pause": "3" if shutdown else "1"},
            "pause-test", scheduled_at="2099-01-01 00:00:00",
        )
        try:
            execute("UPDATE jobs SET scheduled_at=NULL WHERE id=?", (job,))
            worker.notify()
            assert _wait_until(
                lambda: query_one("SELECT done FROM jobs WHERE id=?", (job,))["done"] == 1
            )
            if shutdown:
                worker.stop()
            assert _wait_until(
                lambda: query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"] == "done"
            )
            items = query("SELECT status FROM job_items WHERE job_id=? ORDER BY id", (job,))
            assert [item["status"] for item in items] == (
                ["ok", "error"] if shutdown else ["ok", "ok"]
            )
            assert calls == (devices[:1] if shutdown else devices)
        finally:
            if shutdown:
                worker.start()


def test_queue_preserves_order_for_overlapping_jobs_but_runs_disjoint_jobs(client, monkeypatch):
    from app import worker
    from app.actions import get_action
    from app.database import execute, query_one
    from app.job_admission import JobAdmission

    monkeypatch.setattr(worker.settings, "max_workers", 2)
    monkeypatch.setattr(worker, "_admission", JobAdmission(2))
    first_entered, disjoint_entered, later_entered, release = Event(), Event(), Event(), Event()
    events = []
    guard = Lock()

    def handler(_connection, device, params):
        marker = params["marker"]
        with guard:
            events.append((marker, device["id"]))
        if marker == "first":
            first_entered.set()
            assert release.wait(8)
        elif marker == "disjoint":
            disjoint_entered.set()
        elif marker == "later":
            later_entered.set()
        return "ok"

    monkeypatch.setattr(get_action("check"), "handler", handler)
    with ExitStack() as stack:
        routers = [
            stack.enter_context(FakeRouter(username="tikpilot", password="s3cret"))
            for _ in range(3)
        ]
        devices = [
            _add_device(client, router, f"queue-order-{index}")
            for index, router in enumerate(routers)
        ]
        first = _queue(worker, execute, "check", devices[0], {"marker": "first"})
        second = later = disjoint = None
        try:
            assert first_entered.wait(5)
            second = worker.create_job(
                "check", devices[:2], {"marker": "second"}, "concurrency-test",
                scheduled_at="2099-01-01 00:00:00",
            )
            execute("UPDATE jobs SET scheduled_at=NULL WHERE id=?", (second,))
            worker.notify()
            assert _wait_until(lambda: bool(query_one(
                "SELECT result FROM job_items WHERE job_id=? LIMIT 1", (second,)
            )["result"]))
            later = _queue(worker, execute, "check", devices[1], {"marker": "later"})
            disjoint = _queue(worker, execute, "check", devices[2], {"marker": "disjoint"})
            assert disjoint_entered.wait(5)
            assert not later_entered.wait(0.3)
        finally:
            release.set()
            assert _wait_until(lambda: all(
                query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"]
                in ("done", "cancelled")
                for job in (first, second, later, disjoint) if job is not None
            ))
        assert later_entered.is_set()
        assert events.index(("second", devices[1])) < events.index(("later", devices[1]))


def test_future_serial_job_does_not_block_due_job(client, monkeypatch):
    from app import worker
    from app.actions import get_action
    from app.database import execute, query_one

    entered = Event()
    monkeypatch.setattr(
        get_action("check"), "handler", lambda *_args: (entered.set() or "ok")
    )
    with FakeRouter(username="tikpilot", password="s3cret") as router:
        first = _add_device(client, router, "queue-future-serial")
        second = _add_device(client, router, "queue-due")
        future = worker.create_job(
            "secure_services", [first], {}, "concurrency-test",
            scheduled_at="2099-01-01 00:00:00",
        )
        due = _queue(worker, execute, "check", second)
        try:
            assert entered.wait(5)
            assert query_one("SELECT status FROM jobs WHERE id=?", (future,))["status"] == "pending"
        finally:
            worker.cancel_job(future)
            assert _wait_until(
                lambda: query_one("SELECT status FROM jobs WHERE id=?", (due,))["status"] == "done"
            )


def test_due_serial_job_remains_a_barrier_for_later_independent_jobs(client, monkeypatch):
    from app import worker
    from app.actions import get_action
    from app.database import execute, query_one
    from app.job_admission import JobAdmission

    monkeypatch.setattr(worker.settings, "max_workers", 2)
    monkeypatch.setattr(worker, "_admission", JobAdmission(2))
    first_started, serial_started, later_started = Event(), Event(), Event()
    release_first, release_serial = Event(), Event()

    def check_handler(_connection, _device, params):
        if params.get("marker") == "first":
            first_started.set()
            assert release_first.wait(8)
        else:
            later_started.set()
        return "ok"

    def serial_handler(_connection, _device, _params):
        serial_started.set()
        assert release_serial.wait(8)
        return "ok"

    monkeypatch.setattr(get_action("check"), "handler", check_handler)
    monkeypatch.setattr(get_action("secure_services"), "handler", serial_handler)
    with ExitStack() as stack:
        routers = [
            stack.enter_context(FakeRouter(username="tikpilot", password="s3cret"))
            for _ in range(3)
        ]
        devices = [
            _add_device(client, router, f"queue-serial-barrier-{index}")
            for index, router in enumerate(routers)
        ]
        first = _queue(worker, execute, "check", devices[0], {"marker": "first"})
        serial = later = None
        try:
            assert first_started.wait(5)
            serial = _queue(worker, execute, "secure_services", devices[1])
            assert _wait_until(lambda: bool(query_one(
                "SELECT result FROM job_items WHERE job_id=?", (serial,)
            )["result"]))
            later = _queue(worker, execute, "check", devices[2])
            assert _wait_until(lambda: bool(query_one(
                "SELECT result FROM job_items WHERE job_id=?", (later,)
            )["result"]))
            assert not later_started.is_set()
            release_first.set()
            assert serial_started.wait(5)
            assert not later_started.wait(0.3)
            release_serial.set()
            assert later_started.wait(5)
        finally:
            release_first.set()
            release_serial.set()
            assert _wait_until(lambda: all(
                query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"]
                in ("done", "cancelled")
                for job in (first, serial, later) if job is not None
            ))


@pytest.mark.parametrize("missing_id", [None, "invalid"])
def test_missing_device_id_does_not_prevent_other_job_items(client, monkeypatch, missing_id):
    from app import worker
    from app.actions import get_action
    from app.database import execute, query, query_one

    calls = []
    monkeypatch.setattr(
        get_action("check"), "handler",
        lambda _connection, device, _params: (calls.append(device["id"]) or "ok"),
    )
    with FakeRouter(username="tikpilot", password="s3cret") as first, \
            FakeRouter(username="tikpilot", password="s3cret") as second:
        devices = [
            _add_device(client, first, "queue-missing-id-first"),
            _add_device(client, second, "queue-missing-id-second"),
        ]
        job = worker.create_job(
            "check", devices, {}, "concurrency-test", scheduled_at="2099-01-01 00:00:00",
        )
        execute(
            "UPDATE job_items SET device_id=? WHERE job_id=? AND device_id=?",
            (missing_id, job, devices[0]),
        )
        execute("UPDATE jobs SET scheduled_at=NULL WHERE id=?", (job,))
        worker.notify()
        assert _wait_until(
            lambda: query_one("SELECT status FROM jobs WHERE id=?", (job,))["status"] == "done"
        )
        items = query("SELECT status, result FROM job_items WHERE job_id=? ORDER BY id", (job,))
        assert [item["status"] for item in items] == ["error", "ok"]
        assert "removed" in items[0]["result"].lower()
        assert calls == [devices[1]]


def test_cancelling_a_queued_job_wakes_the_dispatcher(client, monkeypatch):
    from unittest.mock import Mock

    from app import worker

    notify = Mock()
    monkeypatch.setattr(worker, "notify", notify)
    with FakeRouter(username="tikpilot", password="s3cret") as router:
        device = _add_device(client, router, "queue-cancel-wakeup")
        job = worker.create_job(
            "check", [device], {}, "concurrency-test", scheduled_at="2099-01-01 00:00:00",
        )
        notify.reset_mock()
        worker.cancel_job(job)
        notify.assert_called_once_with()
