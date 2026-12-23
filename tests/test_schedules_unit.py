"""Unit tests for job and backup scheduling."""

import time

import pytest


def test_schedule_converts_local_time_to_utc():
    """Браузер присылает местное время — в базе должно лежать UTC."""
    from datetime import datetime, timezone

    from app.routes.jobs import _parse_schedule

    local = datetime(2026, 8, 4, 2, 0).astimezone()
    expected = local.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    assert _parse_schedule("2026-08-04T02:00") == expected
    assert _parse_schedule("") is None


def test_daily_schedule_keeps_wall_clock_time_across_dst(monkeypatch):
    from datetime import datetime, timezone

    from app.schedules import next_run

    if not hasattr(time, "tzset"):
        pytest.skip("The platform does not support changing the local timezone")
    monkeypatch.setenv("TZ", "Europe/Rome")
    time.tzset()

    try:
        cases = (
            (datetime(2026, 3, 28, 12), datetime(2026, 3, 29, 3)),
            (datetime(2026, 10, 24, 12), datetime(2026, 10, 25, 3)),
        )
        for after, expected_local in cases:
            result = next_run("03:00", [], after=after)
            planned = datetime.strptime(
                result, "%Y-%m-%d %H:%M:%S"
            ).replace(tzinfo=timezone.utc)
            assert planned.astimezone().replace(tzinfo=None) == expected_local
    finally:
        monkeypatch.undo()
        time.tzset()


def test_next_run_respects_time_and_weekdays():
    """
    Расчёт следующего запуска: время суток и дни недели.

    Считается в местном времени сервера, а в базу кладётся UTC. Правило
    «03:00» должно означать три часа ночи там, где сервер стоит, иначе
    ночное окно обслуживания у половины пользователей окажется днём.
    """
    from datetime import datetime, timedelta, timezone

    from app.schedules import is_due, next_run, parse_days, parse_time

    assert parse_time("03:00") == (3, 0)
    assert parse_time("3.5") == (3, 5)
    assert parse_time("25:00") is None
    assert parse_time("") is None
    assert parse_days("1,3,5,9,nonsense") == [1, 3, 5]

    # Понедельник, 10 августа 2026, полдень по местному времени
    monday = datetime(2026, 8, 10, 12, 0).astimezone()

    # Ежедневное правило: следующий запуск завтра ночью
    daily = next_run("03:00", [], after=monday)
    planned = datetime.strptime(daily, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    assert planned.astimezone().strftime("%Y-%m-%d %H:%M") == "2026-08-11 03:00"

    # Правило «по средам» от понедельника ждёт двое суток
    wednesday = next_run("03:00", [3], after=monday)
    planned = datetime.strptime(wednesday, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    assert planned.astimezone().strftime("%Y-%m-%d %H:%M") == "2026-08-12 03:00"
    assert planned.astimezone().isoweekday() == 3

    # Сегодняшнее время, которое ещё не наступило, берётся сегодня же
    early = datetime(2026, 8, 10, 1, 0).astimezone()
    today = next_run("03:00", [], after=early)
    planned = datetime.strptime(today, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    assert planned.astimezone().strftime("%Y-%m-%d") == "2026-08-10"

    # Без времени правило не запускается вовсе
    assert next_run("", []) is None

    now = datetime.now(timezone.utc)
    assert is_due((now - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S"))
    assert not is_due((now + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"))
    assert not is_due("")
