"""Relate connection wrapper.

Relate binds a connection to the thread that opened it and allows only one
writable connection per process. ``GraphDB`` therefore owns a single dedicated
worker thread that opens the connection and executes every statement; any
thread (or asyncio task) submits work to it through a queue.
"""

from __future__ import annotations

import asyncio
import logging
import queue
import threading
from concurrent.futures import Future
from pathlib import Path
from typing import Any, Callable, TypeVar

import relate

log = logging.getLogger(__name__)

T = TypeVar("T")
_STOP = object()


class StoreLockedError(RuntimeError):
    """The store is held by another process."""


class Tx:
    """Handle passed to transaction callbacks (runs on the worker thread)."""

    def __init__(self, conn: relate.Connection):
        self._conn = conn

    def run(self, query: str, params: dict | None = None) -> list[dict[str, Any]]:
        return [dict(r) for r in self._conn.execute(query, params or {})]


class GraphDB:
    def __init__(self, path: str | Path, read_only: bool = False):
        self.path = str(path)
        self.read_only = read_only
        self._queue: queue.Queue = queue.Queue()
        self._ready: Future = Future()
        self._thread = threading.Thread(target=self._worker, name="org-code-graph-db", daemon=True)
        self._thread.start()
        try:
            self._ready.result()
        except Exception:
            self._thread.join(timeout=5)
            raise

    # -- worker ---------------------------------------------------------------
    def _worker(self) -> None:
        try:
            if self.path != ":memory:" and not self.read_only:
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            conn = relate.connect(self.path, read_only=self.read_only)
        except relate.Error as e:
            err: Exception = StoreLockedError(str(e)) if "locked" in str(e) else e
            self._ready.set_exception(err)
            return
        self._ready.set_result(True)
        try:
            while True:
                item = self._queue.get()
                if item is _STOP:
                    break
                fn, fut = item
                if not fut.set_running_or_notify_cancel():
                    continue
                try:
                    fut.set_result(fn(conn))
                except BaseException as e:  # noqa: BLE001 - propagate to caller
                    fut.set_exception(e)
        finally:
            conn.close()

    # -- public API -----------------------------------------------------------
    def submit(self, fn: Callable[[relate.Connection], T]) -> "Future[T]":
        if not self._thread.is_alive():
            raise RuntimeError("GraphDB is closed")
        fut: Future = Future()
        self._queue.put((fn, fut))
        return fut

    def call(self, fn: Callable[[relate.Connection], T]) -> T:
        return self.submit(fn).result()

    async def acall(self, fn: Callable[[relate.Connection], T]) -> T:
        return await asyncio.wrap_future(self.submit(fn))

    def query(self, query: str, params: dict | None = None) -> list[dict[str, Any]]:
        return self.call(lambda c: [dict(r) for r in c.execute(query, params or {})])

    async def aquery(self, query: str, params: dict | None = None) -> list[dict[str, Any]]:
        return await self.acall(lambda c: [dict(r) for r in c.execute(query, params or {})])

    def transaction(self, fn: Callable[[Tx], T]) -> T:
        """Run ``fn`` inside one atomic transaction on the worker thread."""

        def _run(conn: relate.Connection) -> T:
            conn.autocommit = False
            try:
                result = fn(Tx(conn))
                conn.commit()
                return result
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.autocommit = True

        return self.call(_run)

    def close(self) -> None:
        if self._thread.is_alive():
            self._queue.put(_STOP)
            self._thread.join(timeout=30)

    def __enter__(self) -> "GraphDB":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def open_db(path: str | Path, read_only: bool = False, fallback_read_only: bool = False) -> GraphDB:
    """Open the store; optionally fall back to a read-only snapshot when locked.

    The fallback only works for directory stores (a ``.rl`` file is exclusive).
    """
    try:
        return GraphDB(path, read_only=read_only)
    except StoreLockedError:
        if read_only or not fallback_read_only:
            raise
        log.info("store %s is locked by another process; opening read-only snapshot", path)
        return GraphDB(path, read_only=True)
