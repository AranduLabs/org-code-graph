"""Periodic background sync."""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable

log = logging.getLogger(__name__)


class PeriodicSync:
    """Runs ``job`` every ``interval_s`` seconds on a daemon thread.

    Exceptions (e.g. transient network errors) are logged and reported via ``on_error``;
    the loop keeps running. ``trigger()`` requests an immediate run.
    """

    def __init__(self, job: Callable[[], object], interval_s: float, run_immediately: bool = True,
                 on_result: Callable[[object], None] | None = None,
                 on_error: Callable[[BaseException], None] | None = None):
        self.job = job
        self.interval_s = max(1.0, float(interval_s))
        self.run_immediately = run_immediately
        self.on_result = on_result
        self.on_error = on_error
        self.runs = 0
        self.failures = 0
        self.last_result: object = None
        self.last_error: BaseException | None = None
        self.last_run_at: float | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> "PeriodicSync":
        self._thread = threading.Thread(target=self._loop, name="org-code-graph-sync", daemon=True)
        self._thread.start()
        return self

    def trigger(self) -> None:
        self._wake.set()

    def stop(self, timeout: float | None = 10) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout)

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def run_once(self) -> object:
        self.last_run_at = time.time()
        try:
            result = self.job()
        except BaseException as e:  # noqa: BLE001 — never kill the loop
            self.failures += 1
            self.last_error = e
            log.warning("periodic sync failed: %s", e)
            if self.on_error:
                self.on_error(e)
            return None
        finally:
            self.runs += 1
        self.last_result = result
        if self.on_result:
            self.on_result(result)
        return result

    def _loop(self) -> None:
        if not self.run_immediately:
            self._wake.wait(self.interval_s)
            self._wake.clear()
        while not self._stop.is_set():
            self.run_once()
            self._wake.wait(self.interval_s)
            self._wake.clear()
