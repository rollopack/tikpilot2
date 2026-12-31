from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app import attention, syslog
from tests.test_app import _add_device, client, router


def test_devices_that_never_sent_syslog_are_not_reported(client, router):
    device_id = _add_device(client, router, "syslog-never-sent")

    scope = (" AND d.id = ?", [device_id])
    assert not any(entry.key == "syslog" for entry in attention.collect(scope))


def test_syslog_attention_survives_retention_for_silence_over_seven_days(
        client, router):
    device_id = _add_device(client, router, "syslog-silent-long")
    other_device_id = _add_device(client, router, "syslog-silent-out-of-scope")
    last_line = (datetime.now(timezone.utc) - timedelta(days=10)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    syslog.save([
        {
            "ts": last_line,
            "device_id": device_id,
            "device_name": "syslog-silent-long",
            "message": "last message",
        },
        {
            "ts": last_line,
            "device_id": other_device_id,
            "device_name": "syslog-silent-out-of-scope",
            "message": "last message",
        },
    ])

    syslog.prune(days=7, max_rows=0)

    scope = (" AND d.id = ?", [device_id])
    item = next((entry for entry in attention.collect(scope)
                 if entry.key == "syslog"), None)

    assert item is not None
    assert "syslog-silent-long" in item.detail
    assert "syslog-silent-out-of-scope" not in item.detail
