"""Cross-process file locks (``flock``), re-entrant within the process.

``path_lock`` returns one ``PathLock`` per resolved path, so nested ``hold`` calls of
the same thread do not deadlock. The trace DB, backlog writes, the backlog database and
follow-up publication use it. A lock that cannot be taken in time raises
``TaskRunError("trace_db_locked")``.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path

from aifactory import oscompat
from aifactory.errors import TaskRunError

log = logging.getLogger(__name__)


@contextlib.contextmanager
def timed(operation: str) -> Iterator[None]:
    """Diagnostics independent of SQLite; operation names must never contain user data."""
    started = time.monotonic()
    try:
        yield
    finally:
        log.info("operation=%s elapsed_s=%.3f", operation, time.monotonic() - started)


class PathLock:
    """A cross-process ``flock`` on one file, re-entrant within the process."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.local = threading.RLock()
        self.depth = 0
        self.fd: int | None = None

    @contextlib.contextmanager
    def hold(self, timeout: float, *, operation: str = "resource") -> Iterator[None]:
        started = time.monotonic()
        identity = hashlib.sha256(os.fsencode(self.path)).hexdigest()[:12]
        deadline = time.monotonic() + timeout
        if not self.local.acquire(timeout=timeout):
            log.warning(
                "operation=%s lock=%s timeout_s=%.3f",
                operation,
                identity,
                time.monotonic() - started,
            )
            raise TaskRunError("trace_db_locked", f"{self.path} is held by another thread")
        try:
            if self.depth == 0:
                self.fd = self._lock(deadline)
            self.depth += 1
            acquired = time.monotonic()
            log.info("operation=%s lock=%s wait_s=%.3f", operation, identity, acquired - started)
            try:
                yield
            finally:
                log.info(
                    "operation=%s lock=%s hold_s=%.3f",
                    operation,
                    identity,
                    time.monotonic() - acquired,
                )
                self.depth -= 1
                if self.depth == 0 and self.fd is not None:
                    with contextlib.suppress(OSError):
                        oscompat.unlock(self.fd)
                    os.close(self.fd)
                    self.fd = None
        finally:
            self.local.release()

    def _lock(self, deadline: float) -> int:
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        while True:
            try:
                oscompat.lock(fd, blocking=False)
                return fd
            except OSError:
                if time.monotonic() >= deadline:
                    log.warning("lock timeout (cross-process)")
                    os.close(fd)
                    raise TaskRunError(
                        "trace_db_locked", f"{self.path} is held by another process"
                    ) from None
                time.sleep(0.05)


_PATH_LOCKS: dict[str, PathLock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def path_lock(path: Path) -> PathLock:
    """The one ``PathLock`` of ``path`` in this process."""
    key = os.path.normcase(str(path.resolve()))
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = _PATH_LOCKS[key] = PathLock(path)
        return lock
