from __future__ import annotations

from unittest.mock import patch

import pytest

from tests import test_app


@pytest.fixture
def client():
    with patch(
        "app.routes.auth_routes.hash_password", test_app.hash_test_password
    ), test_app.TestClient(test_app.app) as test_client:
        test_client.post(
            "/login", data={"username": "admin", "password": "admin", "next": "/"}
        )
        yield test_client


@pytest.fixture
def router():
    with test_app.FakeRouter(username="tikpilot", password="s3cret") as fake_router:
        yield fake_router


def _availability_row(index: int) -> dict:
    return {
        "id": index + 1,
        "name": f"availability-{index:02}",
        "host": f"192.0.2.{index + 1}",
        "group_name": "",
        "group_color": "slate",
        "uptime_percent": 90 + index / 100,
        "covered": 100,
        "down_seconds": 300,
        "outages": 1,
        "flaps": 0,
        "status": "offline",
    }


def _latency_row(index: int, prefix: str) -> dict:
    return {
        "device_id": index + 1,
        "device_name": f"{prefix}-{index:02}",
        "target": "192.0.2.1",
        "label": "",
        "loss": 10,
        "rtt": 20,
        "rtt_max": 30,
        "samples": 10,
    }


def _alert_event(index: int) -> dict:
    return {
        "ts": "2026-01-01 12:00:00",
        "device_id": index + 1,
        "device_name": f"alert-{index:02}",
        "rule_name": "Synthetic rule",
        "kind": "fired",
        "value_text": "90%",
        "began_text": "12:00",
        "lasted_text": "5 min",
    }


def _firing_alert(index: int) -> dict:
    return {
        "device_id": index + 1,
        "device_name": f"firing-{index:02}",
        "rule_name": "Synthetic rule",
        "value_text": "90%",
        "fired_at": "2026-01-01 12:00:00",
    }


def _monitoring_data(monkeypatch) -> None:
    from app import monitor
    from app.routes import alerts as alerts_page

    groups = [{
        "name": "Synthetic fleet",
        "color": "slate",
        "online": 55,
        "offline": 0,
        "devices": [
            {
                "id": index + 1,
                "name": f"map-{index:02}",
                "host": f"192.0.2.{index + 1}",
                "status": "offline",
                "fail_streak": 0,
                "status_changed_at": None,
                "ros_version": "",
                "last_error": "",
            }
            for index in range(55)
        ],
    }]
    monkeypatch.setattr(monitor, "availability", lambda hours, scope: [
        _availability_row(index) for index in range(23)
    ])
    monkeypatch.setattr(
        monitor,
        "summary",
        lambda scope: {
            "total": 55,
            "online": 55,
            "offline": 0,
            "shaky": 0,
            "events_24h": 0,
        },
    )
    monkeypatch.setattr(
        monitor,
        "status_map",
        lambda scope, problems_only=False: groups if problems_only else [],
    )
    monkeypatch.setattr(
        monitor,
        "latency_summary",
        lambda hours, scope: {
            "problems": [_latency_row(index, "latency") for index in range(23)],
            "mute": [_latency_row(index, "mute") for index in range(23)],
        },
    )
    monkeypatch.setattr(
        monitor,
        "flapping_devices",
        lambda scope=monitor.NO_SCOPE, limit=10: [
            {
                "device_id": index + 1,
                "device_name": f"flapping-{index:02}",
                "device_host": f"192.0.2.{index + 1}",
                "events": 5,
                "flaps": 1,
            }
            for index in range(15)
        ],
    )
    monkeypatch.setattr(monitor, "recent_events", lambda limit, scope: [])
    monkeypatch.setattr(
        alerts_page,
        "live_context",
        lambda lang, event_limit=20: {
            "firing": [_firing_alert(index) for index in range(13)],
            "pending": [],
            "alert_events": [_alert_event(index) for index in range(23)],
            "alert_events_count": 23,
        },
    )


def test_monitoring_caps_long_lists_but_keeps_full_map(client, monkeypatch):
    _monitoring_data(monkeypatch)

    response = client.get("/monitoring")

    assert response.status_code == 200
    html = response.text
    assert "map-54" in html
    assert "availability-19" in html
    assert "availability-20" not in html
    assert "latency-19" in html
    assert "latency-20" not in html
    assert "mute-19" in html
    assert "mute-20" not in html
    assert "alert-19" in html
    assert "alert-20" not in html
    assert "firing-09" in html
    firing_heading_start = html.index("Currently over threshold")
    firing_heading_end = html.index("</h2>", firing_heading_start)
    firing_heading = html[firing_heading_start:firing_heading_end]
    assert "Showing 10 of 13" in firing_heading, firing_heading
    assert "firing-10" not in html
    assert "flapping-09" in html
    assert "flapping-10" not in html
    assert "Showing 20 of 23" in html
    assert "Show all (23)" in html


def test_monitoring_can_expand_one_limited_section(client, monkeypatch):
    _monitoring_data(monkeypatch)

    cases = {
        "availability": "availability-22",
        "latency": "latency-22",
        "mute": "mute-22",
        "alerts": "alert-22",
        "flapping": "flapping-14",
        "firing": "firing-12",
    }
    for section, last_item in cases.items():
        response = client.get(f"/monitoring?expand={section}")
        assert response.status_code == 200
        assert last_item in response.text

    assert "latency-20" not in client.get(
        "/monitoring?expand=availability"
    ).text


def test_status_map_only_includes_devices_with_issues(client, router):
    from app import monitor
    from app.database import execute

    healthy_id = test_app._add_device(client, router, "map-healthy")
    offline_id = test_app._add_device(client, router, "map-offline")
    shaky_id = test_app._add_device(client, router, "map-shaky")
    unknown_id = test_app._add_device(client, router, "map-unknown")
    execute("UPDATE devices SET status = 'online' WHERE id = ?", (healthy_id,))
    execute("UPDATE devices SET status = 'offline' WHERE id = ?", (offline_id,))
    execute(
        "UPDATE devices SET status = 'online', fail_streak = 1 WHERE id = ?",
        (shaky_id,),
    )
    execute("UPDATE devices SET status = 'unknown' WHERE id = ?", (unknown_id,))

    device_ids = [healthy_id, offline_id, shaky_id, unknown_id]
    scope = (
        " AND d.id IN (" + ",".join("?" for _ in device_ids) + ")",
        device_ids,
    )
    groups = monitor.status_map(scope, problems_only=True)
    mapped_ids = {
        device["id"]
        for group in groups
        for device in group["devices"]
    }

    assert mapped_ids == {offline_id, shaky_id, unknown_id}


def test_flapping_limit_can_be_removed_for_expanded_view(client, router):
    from app import monitor
    from app.database import execute

    device_ids = []
    for index in range(12):
        device_id = test_app._add_device(client, router, f"flapping-test-{index}")
        device_ids.append(device_id)
        for _ in range(4):
            execute(
                "INSERT INTO status_events "
                "(device_id, device_name, device_host, status, reason, ts) "
                "VALUES (?, ?, ?, 'offline', '', datetime('now'))",
                (device_id, f"flapping-test-{index}", "192.0.2.1"),
            )

    scope = (
        " AND d.id IN (" + ",".join("?" for _ in device_ids) + ")",
        device_ids,
    )
    assert len(monitor.flapping_devices(scope=scope)) == 10
    assert len(monitor.flapping_devices(scope=scope, limit=-1)) == 12
