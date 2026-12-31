import logging
from contextlib import nullcontext


def test_client_count_is_logged_at_debug_and_saved(monkeypatch, caplog):
    from app import clients, monitor

    device = {"id": 17, "name": "Cliente", "host": "192.0.2.17"}
    rows = [{"mac": f"02:00:00:00:00:{index:02x}"} for index in range(11)]
    saved = []

    monkeypatch.setattr(monitor.pool, "borrow", lambda _device: nullcontext(object()))
    monkeypatch.setattr(clients, "collect", lambda _mt: rows)
    monkeypatch.setattr(clients, "save", lambda device_id, values: saved.append((device_id, values)))

    with caplog.at_level(logging.DEBUG, logger="tikpilot2.monitor"):
        monitor._collect_clients(device)

    assert saved == [(device["id"], rows)]
    records = [
        record for record in caplog.records
        if record.name == "tikpilot2.monitor" and "11 clients" in record.getMessage()
    ]
    assert len(records) == 1
    assert records[0].levelno == logging.DEBUG


def test_monitor_cycle_summary_remains_info(monkeypatch, caplog):
    from app import monitor

    device = {"id": 17, "name": "Cliente"}

    def query_rows(sql):
        if "FROM devices WHERE enabled = 1" in sql:
            return [device]
        if "FROM job_items WHERE status = 'running'" in sql:
            return []
        raise AssertionError(f"Unexpected monitor query: {sql}")

    monkeypatch.setattr(monitor, "query", query_rows)
    monkeypatch.setattr(monitor, "query_one", lambda _sql: {"c": 0})
    monkeypatch.setattr(monitor, "_check_device", lambda _device, _full: None)
    monkeypatch.setattr(monitor.pool, "size", lambda: 0)
    monkeypatch.setattr(monitor.settings, "monitor_interval", 0)

    with caplog.at_level(logging.DEBUG, logger="tikpilot2.monitor"):
        monitor.run_cycle()

    records = [
        record for record in caplog.records
        if record.name == "tikpilot2.monitor"
        and record.getMessage().startswith("check: 1 devices, 0 unreachable, in ")
    ]
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
