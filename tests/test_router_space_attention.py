from __future__ import annotations

import pytest

from app import attention
from app.database import query_one
from tests.test_app import _add_device, _run_monitor_cycle_for_device, client, router


def test_router_with_zero_free_space_is_known_and_warns(client, router):
    device_id = _add_device(client, router, "router-disk-full")
    router.total_space = 16 * 1024 * 1024
    router.free_space = 0

    _run_monitor_cycle_for_device(device_id)

    stored = query_one(
        "SELECT free_space, free_space_known, total_space FROM devices WHERE id = ?",
        (device_id,),
    )
    assert stored["free_space"] == 0
    assert stored["free_space_known"] == 1
    assert stored["total_space"] == 16 * 1024 * 1024

    scope = (" AND d.id = ?", [device_id])
    item = next((entry for entry in attention.collect(scope)
                 if entry.key == "space"), None)
    assert item is not None
    assert "0 MiB free (0% of disk)" in item.detail


@pytest.mark.parametrize("raw_free_space", [None, "not-a-number", "-1"])
def test_missing_or_invalid_router_space_is_unknown_and_does_not_warn(
        client, router, monkeypatch, raw_free_space):
    device_id = _add_device(client, router, "router-disk-unknown")
    router.total_space = 16 * 1024 * 1024
    router.free_space = 900 * 1024
    _run_monitor_cycle_for_device(device_id)

    original_handle = router._handle

    def without_free_space(command, attrs):
        result = original_handle(command, attrs)
        if command == "/system/resource/print":
            if raw_free_space is None:
                result[0].pop("free-hdd-space", None)
            else:
                result[0]["free-hdd-space"] = raw_free_space
        return result

    monkeypatch.setattr(router, "_handle", without_free_space)
    _run_monitor_cycle_for_device(device_id)

    stored = query_one(
        "SELECT free_space, free_space_known FROM devices WHERE id = ?",
        (device_id,),
    )
    assert stored["free_space"] == 0
    assert stored["free_space_known"] == 0

    scope = (" AND d.id = ?", [device_id])
    assert not any(entry.key == "space" for entry in attention.collect(scope))
