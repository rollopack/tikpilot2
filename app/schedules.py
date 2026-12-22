"""
Backup schedules: what to back up, when to run, and how many copies to keep.

Each rule describes three things:

* **What to back up:** a device group, the whole fleet, or a panel archive.
* **When to run:** a time of day and weekdays. An empty day list means daily.
* **How many copies to keep:** the newest copies per device. Older copies and
  their files are removed after the rule runs.

Time calculations live here and do not access the database or disk, so tests
can verify any date without waiting for the scheduled hour.

Time zones
----------

People enter schedule times as they read them on the clock, for example
“03:00”. The local time is stored unchanged; only the next run instant is
converted to UTC. Storing the converted time instead would shift schedules by
an hour when daylight saving time changes.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

#: ISO weekdays: 1 is Monday. An empty list means every day.
DAY_NAMES = {
    1: "Mon", 2: "Tue", 3: "Wed", 4: "Thu", 5: "Fri", 6: "Sat", 7: "Sun",
}

_TIME = re.compile(r"^\s*(\d{1,2})\s*[:.]\s*(\d{1,2})\s*$")


def parse_time(value: Any) -> tuple[int, int] | None:
    """Parse a time such as "03:00" into (3, 0), or return None if invalid."""
    found = _TIME.match(str(value or ""))
    if not found:
        return None
    hour, minute = int(found.group(1)), int(found.group(2))
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour, minute
    return None


def parse_days(value: Any) -> list[int]:
    """
    Convert a value such as "1,3,5" to ISO weekdays, dropping invalid entries
    and duplicates.

    An empty list means every day. There is intentionally no separate value for
    that case, avoiding two states that would need to be distinguished.

    Accept lists as well as strings: database values are strings, while JSON
    requests may contain arrays.
    """
    parts = value if isinstance(value, (list, tuple, set)) else \
        str(value or "").replace(";", ",").split(",")
    days = set()
    for part in (str(p) for p in parts):
        part = part.strip()
        if part.isdigit() and 1 <= int(part) <= 7:
            days.add(int(part))
    return sorted(days)


def dump_days(days: Iterable[int]) -> str:
    """Serialize weekdays for database storage."""
    return ",".join(str(d) for d in sorted(set(days)) if 1 <= d <= 7)


def describe_days(days: Iterable[int], lang: str = "en") -> str:
    """Return a readable day list or the daily label in the requested language."""
    from . import i18n

    chosen = sorted(set(days))
    if not chosen or len(chosen) == 7:
        return i18n.translate_text("daily", lang)
    return ", ".join(i18n.translate_text(DAY_NAMES[d], lang) for d in chosen)


def next_run(at_time: str, days: Iterable[int], after: datetime | None = None) -> str | None:
    """
    Return the next run after `after` as a UTC string for database storage.

    `after` is interpreted in the server's local time: a "03:00" rule means
    three o'clock where the server is located, not in UTC.

    Return None for an invalid time. A rule without a valid time must not run;
    silently substituting midnight would hide a misconfigured schedule.
    """
    parsed = parse_time(at_time)
    if parsed is None:
        return None
    hour, minute = parsed

    moment = after or datetime.now()
    if moment.tzinfo is not None:
        moment = moment.astimezone().replace(tzinfo=None)
    chosen = sorted(set(int(d) for d in days if 1 <= int(d) <= 7))

    # Naive candidates are interpreted with the server's local timezone rules
    # for their own date, so the UTC offset can change across daylight saving.
    candidate = moment.replace(hour=hour, minute=minute, second=0, microsecond=0)
    for _ in range(8):
        if candidate > moment and (not chosen or candidate.isoweekday() in chosen):
            return candidate.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        candidate += timedelta(days=1)
    return None


def is_due(next_run_at: Any, now: datetime | None = None) -> bool:
    """Return whether a scheduled time is due; empty values are not scheduled."""
    text = str(next_run_at or "").strip()
    if not text:
        return False
    try:
        planned = datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return planned <= (now or datetime.now(timezone.utc))


#: Schedule targets use explicit values so the database states what is backed up.
TARGET_ALL = "all"
TARGET_GROUP = "group"
TARGET_PANEL = "panel"

TARGET_LABELS = {
    TARGET_ALL: "All devices",
    TARGET_GROUP: "Group",
    TARGET_PANEL: "Panel archive",
}
