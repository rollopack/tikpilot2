from __future__ import annotations

from tests.test_app import _add_device, client, router


def test_signal_strength_display_parses_routeros_rate_and_quality():
    from app.clients import parse_signal_strength

    assert parse_signal_strength("-49@1Mbps dBm") == {
        "dbm": "-49",
        "rate": "1Mbps",
        "quality": "good",
    }
    assert parse_signal_strength("-60 dBm") == {
        "dbm": "-60",
        "rate": "",
        "quality": "good",
    }
    assert parse_signal_strength("-66 dBm") == {
        "dbm": "-66",
        "rate": "",
        "quality": "fair",
    }
    assert parse_signal_strength("-70 dBm") == {
        "dbm": "-70",
        "rate": "",
        "quality": "fair",
    }
    assert parse_signal_strength("-71 dBm") == {
        "dbm": "-71",
        "rate": "",
        "quality": "weak",
    }
    assert parse_signal_strength("-73@6Mbps") == {
        "dbm": "-73",
        "rate": "6Mbps",
        "quality": "weak",
    }
    assert parse_signal_strength("not reported") == {
        "dbm": None,
        "rate": "",
        "quality": "unknown",
    }


def test_device_resources_calculate_display_values_without_missing_data_defaults():
    from app.routes.devices import _device_resources

    assert _device_resources({
        "cpu_load": "37",
        "free_memory": "8.0 MiB",
        "total_memory": 10 * 1024 ** 2,
        "free_space": 8 * 1024 ** 2,
        "free_space_known": 1,
        "total_space": 32 * 1024 ** 2,
    }) == {
        "cpu_percent": 37,
        "memory_used": 2 * 1024 ** 2,
        "memory_total": 10 * 1024 ** 2,
        "memory_percent": 20,
        "memory_used_label": "2.0 MiB",
        "memory_total_label": "10.0 MiB",
        "disk_free_label": "8.0 MiB",
        "disk_total_label": "32.0 MiB",
        "disk_used_percent": 75,
    }
    assert _device_resources({
        "cpu_load": "",
        "free_memory": "",
        "total_memory": 0,
        "free_space": 0,
        "free_space_known": 0,
        "total_space": 0,
    }) == {
        "cpu_percent": None,
        "memory_used": None,
        "memory_total": None,
        "memory_percent": None,
        "memory_used_label": None,
        "memory_total_label": None,
        "disk_free_label": None,
        "disk_total_label": None,
        "disk_used_percent": None,
    }


def test_device_internet_card_does_not_repeat_ip_inside_operator_details(client, router):
    from app.database import execute

    device_id = _add_device(client, router, "dashboard-internet-deduplicate")
    public_ip = "198.51.100.22"
    execute(
        "UPDATE devices SET public_ip=?,operator=?,operator_detail=? WHERE id=?",
        (public_ip, "Example carrier", f"{public_ip} · LTE -71 dBm", device_id),
    )

    page = client.get(f"/devices/{device_id}").text
    internet_card = page.split("<h2>Internet</h2>", 1)[1].split("</section>", 1)[0]

    assert internet_card.count(public_ip) == 1
    assert "LTE -71 dBm" in internet_card


def test_device_resources_card_shows_disk_free_and_total_space(client, router):
    from app.database import execute

    device_id = _add_device(client, router, "dashboard-disk-space")
    execute(
        "UPDATE devices SET free_space=?, free_space_known=1, total_space=? WHERE id=?",
        (8 * 1024 ** 2, 32 * 1024 ** 2, device_id),
    )

    page = client.get(f"/devices/{device_id}").text
    resources = page.split("<h2>Resources</h2>", 1)[1].split("</section>", 1)[0]

    assert "Disk free" in resources
    assert "8.0 MiB / 32.0 MiB" in resources
    assert 'aria-label="Disk usage"' in resources
    assert 'aria-valuenow="75"' in resources


def test_device_software_card_shows_one_clear_status_per_software(client, router):
    from app.database import execute

    device_id = _add_device(client, router, "dashboard-software-status")
    execute(
        "UPDATE devices SET ros_version=?,latest_version=?,update_channel=?,"
        "update_status=?,current_firmware=?,upgrade_firmware=? WHERE id=?",
        ("7.25.3", "7.25.3", "stable", "System is already up to date",
         "7.25.3", "7.25.3", device_id),
    )

    page = client.get(f"/devices/{device_id}").text
    software = page.split("<h2>Software</h2>", 1)[1].split("</section>", 1)[0]

    assert "RouterOS" in software and "7.25.3" in software
    assert "channel stable" in software
    assert software.count("up to date") == 2
    assert "System is already up to date" not in software


def test_device_detail_dashboard_sorts_shown_clients_by_ip_and_avoids_unverified_wired_label(
        client, router):
    from app.database import execute, utcnow

    device_id = _add_device(client, router, "dashboard-device")
    now = utcnow()
    execute(
        "INSERT INTO clients (device_id,mac,hostname,ip,port,link,signal,first_seen,last_seen) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (device_id, "aa:bb:cc:dd:ee:10", "Later IP", "192.0.2.10", "ether3",
         "wired", "", now, now),
    )
    execute(
        "INSERT INTO clients (device_id,mac,hostname,ip,port,link,signal,first_seen,last_seen) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (device_id, "aa:bb:cc:dd:ee:02", "Wi-Fi phone", "192.0.2.2", "wlan1",
         "wireless", "-49@1Mbps dBm", now, "2000-01-01 00:00:00"),
    )

    page = client.get(f"/devices/{device_id}").text
    client_table = page.split('class="device-clients"', 1)[1].split("</table>", 1)[0]

    assert client_table.index("192.0.2.2") < client_table.index("192.0.2.10")
    assert "ether3" in client_table
    assert "wired" not in client_table
    assert "Wi-Fi phone" in client_table
    assert "aa:bb:cc:dd:ee:02" in client_table
    assert "-49 dBm" in client_table
    assert "1Mbps" in client_table
    assert "<thead>" in client_table
