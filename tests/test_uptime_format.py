from app.routes.deps import format_uptime


def test_long_uptimes_keep_only_requested_precision_in_italian():
    assert format_uptime("1w6d2:56:48", "it") == "13 giorni"
    assert format_uptime("2d20:05:56", "it") == "2 giorni e 20 ore"
    assert format_uptime("4d17:08:21", "it") == "4 giorni e 17 ore"
    assert format_uptime("6d23:59:59", "en") == "6 days and 23 hours"
    assert format_uptime("7d23:59:59", "en") == "7 days"
    assert format_uptime("15h55m", "it") == "15 ore e 55 minuti"


def test_seconds_are_shown_only_for_uptimes_under_one_minute():
    assert format_uptime("1h2m3s", "en") == "1 hour and 2 minutes"
    assert format_uptime("1h2m3s", "it") == "1 ora e 2 minuti"
    assert format_uptime("59s", "en") == "59 seconds"
    assert format_uptime("1m3s", "en") == "1 minute"
    assert format_uptime("60s", "en") == "1 minute"
    assert format_uptime("1d", "it") == "1 giorno"
    assert format_uptime("not-an-uptime", "it") == "not-an-uptime"
    assert format_uptime("", "it") == "—"
