"""Live console showing what the panel is doing right now.

The server log is usually stored in systemd and requires SSH access to view.
Many questions about the panel are answered by its log, so the console exposes
recent entries in the UI.

## How it works

A handler attached to the `tikpilot2` logger stores entries in an in-memory
ring buffer. The page polls it and renders new entries.

The buffer is in memory rather than the database: entries are short-lived, and
there is no need to write them to disk only to delete them an hour later. The
buffer is empty after a restart, which is appropriate because the console
shows the present, not history. Crash and job history are stored separately.

## Passwords

Secrets must not enter the log, but not every log call can be trusted to be
careful. A parameter dictionary might be logged in full, so values following
`password`, `private-key`, and similar labels are redacted as entries enter
the buffer.
"""

from __future__ import annotations

import logging
import re
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Any

#: Keep enough entries for several minutes of activity across about 50
#: devices; more would not be practical to read in the UI.
CAPACITY = 1000

#: Values of these fields must never appear in the console.
_SECRET = re.compile(
    r"((?:password|passwd|pass|private-key|preshared-key|secret|token|key)"
    r"\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|\S+)",
    re.I,
)

_lock = threading.Lock()
_buffer: deque[dict[str, Any]] = deque(maxlen=CAPACITY)
_counter = 0

#: Friendly source labels; logger names are less useful to people than
#: labels such as "monitoring" and "jobs".
SOURCES = {
    "tikpilot2.audit": "actions",
    "tikpilot2.monitor": "monitoring",
    "tikpilot2.worker": "jobs",
    "tikpilot2.sessions": "sessions",
    "tikpilot2.mikrotik": "devices",
    "tikpilot2": "panel",
}


def hide_secrets(text: str) -> str:
    """Replace password and key values with asterisks."""
    return _SECRET.sub(lambda m: m.group(1) + "***", text)


def source_name(logger: str) -> str:
    """Return a friendly label for a log entry's source."""
    return SOURCES.get(logger, logger.replace("tikpilot2.", "") or "panel")


def add(level: str, message: str, logger: str = "tikpilot2") -> dict[str, Any]:
    """Add an entry to the console and return it."""
    global _counter

    with _lock:
        _counter += 1
        row = {
            "id": _counter,
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            "level": level.lower(),
            "source": source_name(logger),
            "text": hide_secrets(message)[:2000],
        }
        _buffer.append(row)
        return row


def tail(after: int = 0, limit: int = 300, level: str = "",
         needle: str = "") -> list[dict[str, Any]]:
    """
    Return entries newer than the specified one.

    `after` is the last entry already shown: the page requests only new
    entries instead of redrawing the entire screen.
    """
    wanted = str(level or "").lower()
    text = str(needle or "").strip().lower()

    with _lock:
        rows = [r for r in _buffer if r["id"] > after]

    if wanted in ("warning", "error"):
        # «Предупреждения» показывают и ошибки: человек, включивший фильтр,
        # ищет проблемы, а не конкретный уровень
        allowed = {"warning", "error", "critical"} if wanted == "warning" else {"error", "critical"}
        rows = [r for r in rows if r["level"] in allowed]
    if text:
        rows = [r for r in rows if text in r["text"].lower() or text in r["source"].lower()]

    return rows[-limit:]


def last_id() -> int:
    """Return the last entry ID, from which the page starts polling."""
    with _lock:
        return _buffer[-1]["id"] if _buffer else 0


def clear() -> None:
    """Clear the console without affecting panel operation."""
    with _lock:
        _buffer.clear()


class BufferHandler(logging.Handler):
    """
    Handler that stores entries in a ring buffer.

    Errors inside the handler are suppressed so logging cannot interrupt the
    operation being logged.
    """

    def emit(self, record: logging.LogRecord) -> None:
        try:
            add(record.levelname, record.getMessage(), record.name)
        except Exception:  # noqa: BLE001
            pass


def install() -> None:
    """Attach the buffer to the application logger at startup."""
    logger = logging.getLogger("tikpilot2")
    # Set our logger's level directly instead of relying on the root logger:
    # pytest and some environments configure the root at WARNING, which would
    # otherwise leave the console empty while the panel is running.
    logger.setLevel(logging.INFO)
    if any(isinstance(h, BufferHandler) for h in logger.handlers):
        return
    handler = BufferHandler()
    handler.setLevel(logging.INFO)
    logger.addHandler(handler)
