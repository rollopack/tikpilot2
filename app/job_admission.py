"""Process-local admission control for operations on routers."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from threading import Condition
from typing import Callable, Iterable, Iterator


@dataclass(eq=False)
class _Request:
    devices: frozenset[int]
    serial: bool


class JobAdmission:
    """Bound active operations and reserve all devices involved in each one."""

    def __init__(self, limit: int) -> None:
        if limit < 1:
            raise ValueError("The operation limit must be positive")
        self._limit = limit
        self._condition = Condition()
        self._waiting: list[_Request] = []
        self._active: list[_Request] = []

    @staticmethod
    def _conflicts(left: _Request, right: _Request) -> bool:
        # A serial action can affect resources beyond its primary device.
        return bool(left.devices & right.devices) or left.serial or right.serial

    @contextmanager
    def reserve(
        self,
        devices: Iterable[int],
        *,
        serial: bool = False,
        cancelled: Callable[[], bool] | None = None,
    ) -> Iterator[bool]:
        """Wait for capacity and compatible devices; yield false if cancelled."""
        request = _Request(frozenset(devices), serial)
        acquired = False
        with self._condition:
            self._waiting.append(request)
            try:
                while True:
                    if cancelled is not None and cancelled():
                        break
                    earlier = self._waiting[:self._waiting.index(request)]
                    if (
                        len(self._active) < self._limit
                        and not any(self._conflicts(request, other) for other in self._active)
                        and not any(self._conflicts(request, other) for other in earlier)
                    ):
                        self._active.append(request)
                        acquired = True
                        break
                    self._condition.wait(timeout=0.1)
            finally:
                self._waiting.remove(request)
                self._condition.notify_all()

        try:
            yield acquired
        finally:
            if acquired:
                with self._condition:
                    self._active.remove(request)
                    self._condition.notify_all()
