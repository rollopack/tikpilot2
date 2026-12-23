"""Unit tests for traffic counters and uplink detection."""


def test_traffic_rate_from_counters():
    """Скорость считается из разницы счётчиков, а не из мгновенного замера."""
    from app import traffic

    was = {"rx_bytes": 1_000_000, "tx_bytes": 500_000}
    now = {"rx-byte": "1_750_000".replace("_", ""), "tx-byte": "500000"}

    # За 60 секунд пришло 750 000 байт: это 100 000 бит в секунду
    assert traffic.rate(was, now, 60) == (100_000, 0)

    # Первый обход считать нечем
    assert traffic.rate(None, now, 60) is None


def test_traffic_skips_counter_reset_and_bad_spans():
    """
    Обнулившийся счётчик не превращается в всплеск на гигабиты.

    Роутер перезагрузили, интерфейс пересоздали, в шестой версии счётчик
    переполнился. Признак один: новое значение меньше прежнего.
    """
    from app import traffic

    was = {"rx_bytes": 10_000_000, "tx_bytes": 10_000_000}
    after_reboot = {"rx-byte": "1000", "tx-byte": "1000"}
    assert traffic.rate(was, after_reboot, 60) is None

    # Слишком короткий и слишком длинный интервалы тоже не считаем
    ok = {"rx-byte": "10001000", "tx-byte": "10001000"}
    assert traffic.rate(was, ok, 1) is None
    assert traffic.rate(was, ok, 100000) is None
    assert traffic.rate(was, ok, 60) is not None


def test_uplink_detected_from_default_route():
    """Аплинк узнаётся и в седьмой версии, и в шестой."""
    from app import traffic

    seven = [{"dst-address": "10.0.0.0/8", "gateway": "wg1"},
             {"dst-address": "0.0.0.0/0", "gateway": "10.8.0.1",
              "immediate-gw": "10.8.0.1%ether1"}]
    assert traffic.uplink_from_routes(seven) == "ether1"

    six = [{"dst-address": "0.0.0.0/0", "gateway": "192.168.1.1",
            "gateway-status": "192.168.1.1 reachable via ether5"}]
    assert traffic.uplink_from_routes(six) == "ether5"

    # Выключенный маршрут по умолчанию не считается, как и его отсутствие
    assert traffic.uplink_from_routes([{"dst-address": "0.0.0.0/0",
                                        "immediate-gw": "1.1.1.1%ether1",
                                        "disabled": True}]) == ""
    assert traffic.uplink_from_routes([]) == ""
