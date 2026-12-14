"""The connection, transactions and locks the trace store's repositories share."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from aifactory import database, oscompat
from aifactory.engine.tracer import BUSY_TIMEOUT
from aifactory.engine.utils import now_iso
from aifactory.errors import TaskRunError
from aifactory.locks import path_lock
from aifactory.runstore.schema import _ensure_wal, ensure


def _detail_json(detail: dict[str, Any]) -> str:
    """A failure detail as stored in ``task_runs.failure_detail``."""
    return json.dumps(detail, ensure_ascii=False, default=str)


def _now() -> str:
    return str(now_iso())


def _marks(values: list[str]) -> str:
    return ", ".join("?" for _ in values)


def _alive(pid: int | None) -> bool:
    if pid is None:
        return True  # unknown owner: never assume it is gone
    return oscompat.alive(pid)


SERIAL_TIMEOUT = 60.0  # maximum resource-lock acquisition wait
ADMISSION_TIMEOUT = 5.0


def is_db_busy(exc: BaseException) -> bool:
    """True for SQLite's "database is locked/busy" and for a lock wait that ran out."""
    if isinstance(exc, TaskRunError):
        return exc.code == "trace_db_locked"
    if isinstance(exc, sqlite3.OperationalError):
        text = str(exc).lower()
        return "locked" in text or "busy" in text
    return False


class StoreBase:
    """One sqlite connection to the trace DB, its transactions and lock files."""

    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path
        # Shared DB rows coordinate task ownership globally, but local checkout
        # maintenance must never reserve or recover another machine/clone's base.
        self.resource_scope = hashlib.sha256(
            (database.MACHINE + ":" + os.path.normcase(str(db_path.resolve()))).encode()
        ).hexdigest()
        self.conn = database.connect(str(db_path), isolation_level=None, timeout=BUSY_TIMEOUT)
        self.conn.execute(f"PRAGMA busy_timeout={int(BUSY_TIMEOUT * 1000)};")
        _ensure_wal(self.conn, db_path)
        ensure(self.conn, db_path)

    def owned_here(self, id: str) -> bool:
        if not database.is_remote(self.db_path):
            return True
        owner = self.conn.execute("SELECT machine FROM giro_owners WHERE id = ?", (id,)).fetchone()
        return owner is not None and owner[0] == database.MACHINE

    def _own(self, id: str) -> None:
        if database.is_remote(self.db_path):
            self.conn.execute(
                "INSERT OR REPLACE INTO giro_owners VALUES (?, ?)", (id, database.MACHINE)
            )

    @contextlib.contextmanager
    def _txn(self) -> Iterator[None]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    @contextlib.contextmanager
    def serialized(self) -> Iterator[None]:
        """Legacy explicit mutex. Run admission and production operations do not use it."""
        with self.resources("legacy"):
            yield

    @contextlib.contextmanager
    def resources(
        self, *keys: str, timeout: float | None = None, operation: str = "resource"
    ) -> Iterator[None]:
        """Acquire sorted resource locks before DB transactions, never the reverse.

        Keys are hashed: diagnostics and lock filenames contain no task names or paths.
        OS locks are released on process death; the protected state is always re-read.
        """
        directory = self.db_path.with_name(self.db_path.name + ".resources")
        directory.mkdir(parents=True, exist_ok=True)
        with contextlib.ExitStack() as stack:
            for key in sorted(set(keys)):
                digest = hashlib.sha256(key.encode()).hexdigest()
                stack.enter_context(
                    path_lock(directory / digest).hold(
                        SERIAL_TIMEOUT if timeout is None else timeout, operation=operation
                    )
                )
            yield

    @staticmethod
    def worktree_key(path: str | Path) -> str:
        return "path:" + os.path.normcase(str(Path(path).resolve()))

    def path_resources(self, path: str | Path) -> list[str]:
        resolved = Path(path).resolve()
        return [self.worktree_key(p) for p in (resolved, *resolved.parents)]

    def reserve_orphan(self, path: Path) -> bool:
        """Reserve a directory against new claims, including nested worktrees."""
        resolved = path.resolve()
        with self._txn():
            for (worktree,) in self.conn.execute("SELECT worktree FROM task_runs").fetchall():
                known = Path(worktree).resolve()
                if known == resolved or resolved in known.parents:
                    return False
            self.conn.execute(
                "INSERT OR REPLACE INTO retired_resources VALUES (?, ?, 0)",
                (self.resource_scope, self.worktree_key(path)),
            )
        return True

    def _check_admission(self) -> None:
        """Caller holds BEGIN IMMEDIATE; base writers reserve in the same transaction domain."""
        row = self.conn.execute(
            "SELECT detail FROM base_mutations WHERE scope = ?", (self.resource_scope,)
        ).fetchone()
        if row:
            detail = json.loads(row[0])
            if (
                detail.get("repair")
                or not _alive(detail.get("pid"))
                or (
                    detail.get("pid")
                    and oscompat.process_matches(detail["pid"], detail.get("created")) is False
                )
            ):
                raise TaskRunError(
                    "base_recovery_required",
                    "retry the interrupted base operation before starting runs",
                )
            raise TaskRunError(
                "base_mutation_pending",
                "base mutation pending; retry the base operation to recover",
            )

    @contextlib.contextmanager
    def admission_transaction(self) -> Iterator[None]:
        deadline = time.monotonic() + ADMISSION_TIMEOUT
        while True:
            entered = False
            try:
                with self._txn():
                    self._check_admission()
                    entered = True
                    yield
                return
            except TaskRunError as exc:
                if entered or exc.code != "base_mutation_pending" or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)  # no SQLite transaction while waiting

    def retire_resource(self, resource: str) -> None:
        """Persist before destructive cleanup. An interrupted deletion is never retryable."""
        with self._txn():
            self.conn.execute(
                "INSERT OR REPLACE INTO retired_resources VALUES (?, ?, 0)",
                (self.resource_scope, resource),
            )
            for run_id, branch, worktree in self.conn.execute(
                "SELECT run_id, branch, worktree FROM task_runs"
            ).fetchall():
                if self.owned_here(run_id) and resource in (
                    "branch:" + branch,
                    self.worktree_key(worktree),
                ):
                    self.conn.execute(
                        "INSERT OR IGNORE INTO retired_resources VALUES (?, ?, 0)",
                        (self.resource_scope, "run:" + run_id),
                    )

    def complete_retirement(self, resource: str) -> None:
        self.conn.execute(
            "UPDATE retired_resources SET complete = 1 WHERE scope = ? AND resource = ?",
            (self.resource_scope, resource),
        )

    def pending_retired_paths(self) -> list[Path]:
        """Include orphan paths whose deletion crashed after the directory disappeared."""
        return [
            Path(resource.removeprefix("path:"))
            for (resource,) in self.conn.execute(
                "SELECT resource FROM retired_resources WHERE scope = ? AND complete = 0",
                (self.resource_scope,),
            ).fetchall()
            if resource.startswith("path:")
        ]

    def _check_resources(self, *keys: str, create: bool = False) -> None:
        for key in keys:
            retired = self.conn.execute(
                "SELECT complete FROM retired_resources WHERE scope = ? AND resource = ?",
                (self.resource_scope, key),
            ).fetchone()
            if retired and create and retired[0]:
                self.conn.execute(
                    "DELETE FROM retired_resources WHERE scope = ? AND resource = ?",
                    (self.resource_scope, key),
                )
            elif retired:
                raise TaskRunError("run_not_retryable", "run resources were retired by cleanup")

    def recover_base(self) -> None:
        from aifactory.providers.coordination import recover_base

        recover_base(self)

    def base_mutation(
        self, root: Path, base: str, new: str
    ) -> contextlib.AbstractContextManager[None]:
        from aifactory.providers.coordination import mutate_base

        return mutate_base(self, root, base, new)

    @contextlib.contextmanager
    def merge_lock(self, timeout: float = 600.0) -> Iterator[None]:
        """Hold ``<trace db>.merge.lock``: one auto-merge into base at a time, across processes."""
        lock = path_lock(self.db_path.with_name(self.db_path.name + ".merge.lock"))
        with lock.hold(timeout, operation="merge"):
            yield

    def _has_table(self, name: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        return row is not None

    def close(self) -> None:
        self.conn.close()
