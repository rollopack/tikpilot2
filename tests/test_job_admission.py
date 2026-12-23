"""Safety properties of the process-local job admission coordinator."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest


def test_admission_limits_operations_and_releases_capacity():
    from app.job_admission import JobAdmission

    admission = JobAdmission(2)
    entered = Event()

    def enter():
        with admission.reserve([3]) as acquired:
            assert acquired
            entered.set()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with admission.reserve([1]), admission.reserve([2]):
            future = executor.submit(enter)
            assert not entered.wait(0.2)
            assert not future.done()
        assert entered.wait(2)
        future.result(timeout=2)


def test_admission_serializes_shared_devices_and_serial_actions():
    from app.job_admission import JobAdmission

    admission = JobAdmission(3)
    entered = Event()

    def enter(devices, serial):
        with admission.reserve(devices, serial=serial) as acquired:
            assert acquired
            entered.set()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with admission.reserve([1, 2], serial=True):
            future = executor.submit(enter, [2, 3], False)
            assert not entered.wait(0.2)
        future.result(timeout=2)
        entered.clear()
        with admission.reserve([1], serial=True):
            future = executor.submit(enter, [3], True)
            assert not entered.wait(0.2)
        future.result(timeout=2)


def test_serial_action_excludes_other_operations_globally():
    from app.job_admission import JobAdmission

    admission = JobAdmission(2)
    entered = Event()

    def enter():
        with admission.reserve([2]):
            entered.set()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with admission.reserve([1], serial=True):
            future = executor.submit(enter)
            assert not entered.wait(0.2)
        future.result(timeout=2)


def test_reservation_is_released_after_exception():
    from app.job_admission import JobAdmission

    admission = JobAdmission(1)
    with pytest.raises(RuntimeError):
        with admission.reserve([1]):
            raise RuntimeError("synthetic failure")
    with admission.reserve([1]) as acquired:
        assert acquired


def test_cancelled_waiter_never_reserves_a_device():
    from app.job_admission import JobAdmission

    admission = JobAdmission(1)
    cancelled = Event()
    waiting = Event()

    def cancel_requested():
        waiting.set()
        return cancelled.is_set()

    def enter():
        with admission.reserve([2], cancelled=cancel_requested) as acquired:
            return acquired

    with ThreadPoolExecutor(max_workers=1) as executor:
        with admission.reserve([1]):
            future = executor.submit(enter)
            assert waiting.wait(2)
            cancelled.set()
            assert future.result(timeout=2) is False
        with admission.reserve([2]) as acquired:
            assert acquired


def test_blocked_device_does_not_prevent_an_independent_operation():
    from app.job_admission import JobAdmission

    admission = JobAdmission(2)
    waiting = Event()
    entered = Event()

    def blocked():
        with admission.reserve([1], cancelled=lambda: (waiting.set() or False)):
            entered.set()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with admission.reserve([1]):
            future = executor.submit(blocked)
            assert waiting.wait(2)
            with admission.reserve([2]) as acquired:
                assert acquired
            assert not entered.is_set()
        future.result(timeout=2)


def test_conflicting_waiters_are_admitted_in_arrival_order():
    from app.job_admission import JobAdmission

    admission = JobAdmission(2)
    first_waiting, second_waiting = Event(), Event()
    first_entered, second_entered, release_first = Event(), Event(), Event()

    def first():
        with admission.reserve([1], cancelled=lambda: (first_waiting.set() or False)):
            first_entered.set()
            assert release_first.wait(3)

    def second():
        with admission.reserve([1], cancelled=lambda: (second_waiting.set() or False)):
            second_entered.set()

    with ThreadPoolExecutor(max_workers=2) as executor:
        try:
            with admission.reserve([1]):
                one = executor.submit(first)
                assert first_waiting.wait(2)
                two = executor.submit(second)
                assert second_waiting.wait(2)
            assert first_entered.wait(2)
            assert not second_entered.wait(0.2)
        finally:
            release_first.set()
        one.result(timeout=2)
        two.result(timeout=2)
    assert second_entered.is_set()


def test_admission_requires_positive_limit():
    from app.job_admission import JobAdmission

    with pytest.raises(ValueError):
        JobAdmission(0)
