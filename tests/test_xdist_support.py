def test_xdist_workers_get_distinct_data_directories_and_syslog_ports(tmp_path):
    from tests.xdist_support import worker_config

    first = worker_config(tmp_path, "gw0")
    second = worker_config(tmp_path, "gw1")

    assert first.data_dir == tmp_path / "gw0"
    assert second.data_dir == tmp_path / "gw1"
    assert first.data_dir != second.data_dir
    assert first.syslog_port != second.syslog_port


def test_xdist_worker_config_rejects_unexpected_worker_id(tmp_path):
    import pytest

    from tests.xdist_support import worker_config

    with pytest.raises(ValueError, match="unexpected pytest-xdist worker id"):
        worker_config(tmp_path, "worker-one")
