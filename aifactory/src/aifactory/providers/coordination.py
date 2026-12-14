"""Local base mutations: durable admission reservation, no SQLite lock during Git.

Order: publication, resource locks, base writer, SQLite transaction. Claims use only
resource locks and a short transaction. A crashed writer is recovered by the next
base operation, never by deleting a lock file or guessing from an expired timeout.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from aifactory import backup, basemoves, oscompat
from aifactory.errors import TaskRunError
from aifactory.locks import timed
from aifactory.providers import git
from aifactory.runstore.base import StoreBase


def _contents(checkout: Path, paths: list[str]) -> dict[str, str]:
    """Hash only paths changed by the incoming tree, including currently ignored files."""
    evidence = {}
    for name in paths:
        path = checkout / name
        try:
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                value = "link:" + os.readlink(path)
            elif stat.S_ISREG(mode):
                with path.open("rb") as stream:
                    value = hashlib.file_digest(stream, "sha256").hexdigest()
            else:
                value = "non-file"
            evidence[name] = f"{mode}:{value}"
        except FileNotFoundError:
            evidence[name] = "absent"
    return evidence


def _snapshot(root: Path, base: str, paths: list[str]) -> dict[str, Any]:
    checkout = git.checked_out_in(root, base)
    return {
        "head": git.rev_parse(root, f"refs/heads/{base}"),
        "checkout": str(checkout) if checkout else None,
        "index": backup.index_tree(checkout) if checkout else None,
        # Evidence collection must not refresh stat data or the untracked cache in
        # the operator's index, including when the proposed mutation is rejected.
        "status": git.git(checkout, "--no-optional-locks", "status", "--porcelain")
        if checkout
        else None,
        "contents": _contents(checkout, paths) if checkout else None,
    }


def _recover(store: StoreBase) -> None:
    row = store.conn.execute(
        "SELECT detail FROM base_mutations WHERE scope = ?", (store.resource_scope,)
    ).fetchone()
    if row is None:
        return
    detail = json.loads(row[0])
    # No mutation is possible until the preparation record has been replaced.
    safe = detail.get("phase") == "preparing"
    if not safe:
        root, base = Path(detail["root"]), detail["base"]
        current = _snapshot(root, base, detail["paths"])
        before = detail["before"]
        safe = current == before
        if not safe and current["head"] == detail["new"]:
            safe = any(
                move.ref == f"refs/heads/{base}"
                and move.old == before["head"]
                and move.new == current["head"]
                and move.index_tree == current["index"]
                for move in basemoves.moves_since(root, detail["offset"])
            )
    if not safe:
        detail["repair"] = True
        store.conn.execute(
            "UPDATE base_mutations SET detail = ? WHERE scope = ?",
            (json.dumps(detail), store.resource_scope),
        )
        raise TaskRunError(
            "base_recovery_required",
            "interrupted base mutation: restore the previous ref/index/checkout or repair "
            "the base-move journal, then retry the base operation; admission remains blocked",
        )
    with store._txn():
        store.conn.execute("DELETE FROM base_mutations WHERE scope = ?", (store.resource_scope,))


def recover_base(store: StoreBase) -> None:
    """Reconcile a previous writer under its OS lock (also released on process death)."""
    with store.resources("base-writer", operation="base_recovery"):
        _recover(store)


@contextlib.contextmanager
def mutate_base(store: StoreBase, root: Path, base: str, new: str) -> Iterator[None]:
    with store.resources("base-writer", operation="base_mutation"), timed("base_mutation"):
        _recover(store)
        with store._txn():
            store.conn.execute(
                "INSERT INTO base_mutations VALUES (?, ?)",
                (
                    store.resource_scope,
                    json.dumps(
                        {
                            "phase": "preparing",
                            "pid": os.getpid(),
                            "created": oscompat.process_created_at(os.getpid()),
                        }
                    ),
                ),
            )
        try:
            changes = git.run_bytes(
                root, ["diff", "--name-only", "--no-renames", "-z", f"refs/heads/{base}", new]
            )
            if changes.returncode:
                raise RuntimeError("cannot inspect base mutation paths")
            paths = [p for p in changes.stdout.decode("utf-8", "surrogateescape").split("\0") if p]
            detail = {
                "root": str(root.resolve()),
                "base": base,
                "new": new,
                "paths": paths,
                "before": _snapshot(root, base, paths),
                "offset": basemoves.offset(root),
                "phase": "mutating",
                "pid": os.getpid(),
                "created": oscompat.process_created_at(os.getpid()),
            }
            with store._txn():
                store.conn.execute(
                    "UPDATE base_mutations SET detail = ? WHERE scope = ?",
                    (json.dumps(detail), store.resource_scope),
                )
            yield
        finally:
            # A partial mutation stays reserved. Never clear merely because a PID died.
            _recover(store)
