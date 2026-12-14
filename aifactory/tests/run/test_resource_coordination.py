"""Spawned processes (including Windows): slow external work cannot serialize claims."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest
from run_repo import git, make_run_repo

from aifactory.config import RunConfig
from aifactory.errors import TaskRunError
from aifactory.providers import GitProvider
from aifactory.runstore.rows import TaskRunRow
from aifactory.runstore.store import TaskRunStore

WORKER = r"""
import json, os, sys
from pathlib import Path
from types import SimpleNamespace as NS
from aifactory.runstore.store import TaskRunStore
from aifactory.runstore.rows import TaskRunRow
from aifactory.errors import TaskRunError
from aifactory.providers import git
root, mode = Path(sys.argv[1]), sys.argv[2]
store = TaskRunStore(root / '.factory/trace.db')
def stall(*args, **kwargs):
    print('held', flush=True)
    assert sys.stdin.readline().strip() == 'release'
try:
    if mode == 'fetch':
        from aifactory.backlog.followup_ids import publication_lock, current_target
        git.has_remote = lambda *a: True
        git.fetch = stall
        git.remote_tip = lambda *a: git.rev_parse(root, 'HEAD')
        with publication_lock(root):
            current_target(root, 'main', NS(remote='origin'))
    elif mode == 'merge':
        import aifactory.review.approve as approve
        row = NS(task_id='old', branch='factory/old', base='main', title='old',
                 url='fake', request=lambda: None)
        provider = NS(approve=lambda *a: True, merge=lambda *a: (stall(), None)[1])
        ctx = NS(main=root, store=store, provider=provider,
                 rc=NS(config=NS(settings=NS(base='main', merge_strategy='merge'))))
        prepared = NS(row=row, head='0'*40, worktree=root, temp=None)
        approve._refresh_follow_up_ids = lambda *a: False
        approve._catch_up_base = lambda *a: []
        approve._remove_run_worktrees = lambda *a: ([], [])
        store.update_pr = lambda *a, **k: None
        store.pr_for_branch = lambda *a: row
        with store.merge_lock():
            approve._finish_approve(ctx, prepared, 'operator')
    elif mode == 'cleanup':
        import aifactory.run.cleanup as cleanup
        import aifactory.worktree_processes as processes
        original = cleanup.shutil.rmtree
        def remove(path, *args, **kwargs):
            stall()
            return original(path, *args, **kwargs)
        cleanup.shutil.rmtree = remove
        original_git = git.git
        def clean_status(path, *args, **kwargs):
            return ("" if args == ("status", "--porcelain")
                    else original_git(path, *args, **kwargs))
        git.git = clean_status
        processes.stop_directory_processes = lambda *a: None
        cleanup.load_backlog = lambda *a, **k: NS(by_id={})
        settings = NS(remote='origin', worktrees_dir='.factory/worktrees')
        ctx = cleanup.RunContext(root, NS(config=NS(settings=settings)), store, NS())
        result = cleanup.clean(ctx)
        assert not result.warnings, result.warnings
    elif mode == 'base':
        with store.base_mutation(root, 'main', sys.argv[3]):
            if sys.argv[4] == 'move':
                git.git(root, 'update-ref', 'refs/heads/main', sys.argv[3])
            if sys.argv[4] == 'materialize':
                (root / 'untracked/new.txt').write_text('partial materialization')
            stall()
    elif mode in ('claim', 'reclaim'):
        print('ready', flush=True)
        assert sys.stdin.readline().strip() == 'release'
        try:
            if mode == 'claim':
                row = TaskRunRow(**json.loads(sys.argv[3]))
                row.pid = os.getpid()
                store.claim(row)
            else:
                store.reclaim('old', os.getpid(), {})
            print('claimed', flush=True)
        except TaskRunError as exc:
            print(exc.code, flush=True)
        sys.stdin.readline()  # keep successful ownership alive until the assertion
finally:
    store.close()
"""


def line(process: subprocess.Popen[str]) -> str:
    results: queue.Queue[str] = queue.Queue()
    assert process.stdout is not None
    stdout = process.stdout
    threading.Thread(target=lambda: results.put(stdout.readline()), daemon=True).start()
    return results.get(timeout=30).strip()


def release(process: subprocess.Popen[str]) -> None:
    assert process.stdin is not None
    process.stdin.write("release\n")
    process.stdin.flush()


@contextmanager
def worker(repo: Path, mode: str, *args: str) -> Iterator[subprocess.Popen[str]]:
    process = subprocess.Popen(
        [sys.executable, "-c", WORKER, str(repo), mode, *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        ready = line(process)
        if not ready:
            _, stderr = process.communicate(timeout=10)
            pytest.fail(stderr or "worker exited before reaching the stalled operation")
        assert ready == ("ready" if mode in {"claim", "reclaim"} else "held")
        yield process
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=10)


def row(repo: Path, identifier: str, task: str | None = None) -> TaskRunRow:
    return TaskRunRow(
        run_id=identifier,
        task_id=task or identifier,
        branch=f"factory/{identifier}",
        worktree=str(repo / ".factory/worktrees" / identifier),
        base="main",
        base_sha="0" * 40,
        head_sha=None,
        state="running",
        started_at="2026-01-01T00:00:00Z",
        pid=os.getpid(),
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_run_repo(tmp_path / "repo")


@pytest.mark.parametrize("mode", ["fetch", "merge", "cleanup"])
def test_disjoint_claims_progress_during_external_work(repo: Path, mode: str) -> None:
    store = TaskRunStore(repo / ".factory/trace.db")
    try:
        if mode == "cleanup":
            old = row(repo, "old")
            Path(old.worktree).mkdir(parents=True)
            store.claim(old)
            store.finish("old", "succeeded", None, None)
            store.claim(row(repo, "newer", "old"))
            store.finish("newer", "succeeded", None, None)
        with worker(repo, mode) as process:
            # The worker cannot finish until explicitly released. A global lock
            # would time out here, independently of machine speed.
            store.claim(row(repo, "independent"))
            claimed = store.get("independent")
            assert claimed is not None and claimed.state == "running"
            release(process)
            _, stderr = process.communicate(timeout=30)
            assert process.returncode == 0, stderr
    finally:
        store.close()


def test_same_task_has_one_winner_across_processes(repo: Path) -> None:
    from dataclasses import asdict

    with worker(repo, "claim", json.dumps(asdict(row(repo, "one", "same")))) as one:
        with worker(repo, "claim", json.dumps(asdict(row(repo, "two", "same")))) as two:
            release(one)
            release(two)
            assert sorted([line(one), line(two)]) == ["already_running", "claimed"]


def test_cleanup_crash_releases_lock_but_refuses_retry(repo: Path) -> None:
    store = TaskRunStore(repo / ".factory/trace.db")
    try:
        old = row(repo, "old")
        Path(old.worktree).mkdir(parents=True)
        store.claim(old)
        store.finish("old", "failed", None, "failure")
        store.claim(row(repo, "newer", "old"))
        store.finish("newer", "succeeded", None, None)
        with worker(repo, "cleanup") as cleanup:
            with worker(repo, "reclaim") as retry:
                release(retry)
                # Deletion has reserved the path but not removed it yet.
                assert Path(old.worktree).exists()
                cleanup.kill()
                cleanup.wait(timeout=10)
                assert line(retry) == "run_not_retryable"
    finally:
        store.close()


def test_completed_retirement_allows_fresh_creation_not_old_retry(repo: Path) -> None:
    store = TaskRunStore(repo / ".factory/trace.db")
    try:
        old = row(repo, "old")
        store.claim(old)
        store.finish("old", "failed", None, "failure")
        key = store.worktree_key(old.worktree)
        store.retire_resource(key)
        with pytest.raises(TaskRunError, match="run_not_retryable"):
            store.claim(replace(old, run_id="fresh"), create_resources=True)
        store.complete_retirement(key)
        store.claim(replace(old, run_id="fresh"), create_resources=True)
        store.finish("fresh", "succeeded", None, None)
        with pytest.raises(TaskRunError, match="run_not_retryable"):
            store.reclaim("old", os.getpid(), {})
    finally:
        store.close()


def test_new_retry_upstream_is_checked(repo: Path) -> None:
    store = TaskRunStore(repo / ".factory/trace.db")
    try:
        store.claim(row(repo, "old"))
        store.finish("old", "failed", None, "failure")
        store.retire_resource("branch:factory/new-upstream")
        with pytest.raises(TaskRunError, match="run_not_retryable"):
            store.reclaim("old", os.getpid(), {}, stacked_on="factory/new-upstream")
    finally:
        store.close()


@pytest.mark.parametrize("remaining", ["missing", "directory", "registered", "query_error"])
def test_missing_retirement_recovery(
    repo: Path, monkeypatch: pytest.MonkeyPatch, remaining: str
) -> None:
    from types import SimpleNamespace

    from aifactory.run.cleanup import CleanResult, RunContext, _reconcile_missing_retirements

    store = TaskRunStore(repo / ".factory/trace.db")
    try:
        old = row(repo, "old")
        store.claim(old)
        store.finish("old", "failed", None, "failure")
        path = Path(old.worktree)
        store.retire_resource(store.worktree_key(path))
        # A second tombstone has no surviving run row (orphan/archive deletion).
        orphan = path.with_name("orphan")
        assert store.reserve_orphan(orphan)
        if remaining == "directory":
            path.mkdir(parents=True)
        if remaining == "query_error":

            def unavailable(*args: object) -> set[Path]:
                raise RuntimeError("cannot inspect worktrees")

            monkeypatch.setattr("aifactory.run.cleanup._registered_worktrees", unavailable)
        else:
            monkeypatch.setattr(
                "aifactory.run.cleanup._registered_worktrees",
                lambda ctx: {path} if remaining == "registered" else set(),
            )
        ctx = RunContext(
            repo, cast(RunConfig, SimpleNamespace()), store, cast(GitProvider, SimpleNamespace())
        )
        result = CleanResult()
        _reconcile_missing_retirements(ctx, result)
        if remaining == "missing":
            assert not store.pending_retired_paths()
            store.claim(replace(old, run_id="fresh"), create_resources=True)
            store.finish("fresh", "succeeded", None, None)
        else:
            assert path in store.pending_retired_paths()
            with pytest.raises(TaskRunError, match="run_not_retryable"):
                store.claim(replace(old, run_id="fresh"), create_resources=True)
        with pytest.raises(TaskRunError, match="run_not_retryable"):
            store.reclaim("old", os.getpid(), {})
        assert bool(result.warnings) == (remaining == "query_error")
    finally:
        store.close()


def test_running_child_without_pr_protects_upstream(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from aifactory.run.cleanup import RunContext, delete_unused_branch

    store = TaskRunStore(repo / ".factory/trace.db")
    try:
        upstream = "factory/upstream"
        git(repo, "branch", upstream)
        store.claim(replace(row(repo, "child"), stacked_on=upstream))
        settings = SimpleNamespace(base="main", remote="origin")
        ctx = RunContext(
            repo,
            cast(RunConfig, SimpleNamespace(config=SimpleNamespace(settings=settings))),
            store,
            cast(GitProvider, SimpleNamespace()),
        )
        monkeypatch.setattr("aifactory.providers.git.has_remote", lambda *a: False)
        deleted: list[str] = []
        warnings: list[str] = []
        delete_unused_branch(ctx, upstream, deleted, warnings)
        assert not deleted and not warnings
        assert git(repo, "rev-parse", upstream)
        store.finish("child", "failed", None, "failure")
        delete_unused_branch(ctx, upstream, deleted, warnings)
        assert deleted == [upstream] and not warnings
    finally:
        store.close()


@pytest.mark.parametrize("dirty", [False, True])
def test_base_snapshot_preserves_raw_index(
    repo: Path, monkeypatch: pytest.MonkeyPatch, dirty: bool
) -> None:
    from aifactory.providers.coordination import _snapshot

    (repo / "src/app/model.py").write_text("VALUE = 1\n")
    git(repo, "add", "src/app/model.py")
    git(repo, "commit", "-qm", "Track the file used by the snapshot regression")
    # Explicitly enable the cache: ordinary status persists its scan into the index.
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "1")
    git(repo, "config", "core.untrackedCache", "true")
    git(repo, "update-index", "--force-untracked-cache")
    if dirty:
        (repo / "src/app/model.py").write_text("LOCAL WORK\n")
        (repo / "untracked.txt").write_text("preserve\n")
    index = repo / ".git/index"
    before = index.read_bytes()

    snapshot = _snapshot(repo, "main", ["src/app/model.py"])

    assert index.read_bytes() == before
    assert snapshot["head"] == git(repo, "rev-parse", "main")
    assert snapshot["index"] == git(repo, "rev-parse", "HEAD^{tree}")
    if dirty:
        assert "M src/app/model.py" in snapshot["status"]
        assert "?? untracked.txt" in snapshot["status"]
    else:
        assert snapshot["status"] == ""
    assert _snapshot(repo, "main", ["src/app/model.py"]) == snapshot
    assert index.read_bytes() == before


@pytest.mark.parametrize("move", ["unchanged", "move"])
def test_base_crash_is_reconciled_without_stealing_partial_mutation(repo: Path, move: str) -> None:
    before = git(repo, "rev-parse", "HEAD")
    git(repo, "commit", "--allow-empty", "-m", "next")
    after = git(repo, "rev-parse", "HEAD")
    git(repo, "update-ref", "refs/heads/main", before)
    store = TaskRunStore(repo / ".factory/trace.db")
    try:
        with worker(repo, "base", after, move) as process:
            process.kill()
            process.wait(timeout=10)
        with pytest.raises(TaskRunError, match="base_recovery_required"):
            store.claim(row(repo, "blocked"))
        if move == "move":
            with pytest.raises(TaskRunError, match="base_recovery_required"):
                store.recover_base()
            git(repo, "update-ref", "refs/heads/main", before)
        store.recover_base()
        store.claim(row(repo, "recovered"))
    finally:
        store.close()


def test_other_clone_reservation_is_neither_blocking_nor_recovered(repo: Path) -> None:
    store = TaskRunStore(repo / ".factory/trace.db")
    try:
        detail = json.dumps({"phase": "preparing", "pid": os.getpid()})
        store.conn.execute(
            "INSERT INTO base_mutations VALUES (?, ?)", ("other-machine-clone", detail)
        )
        store.recover_base()
        store.claim(row(repo, "independent"))
        assert store.conn.execute("SELECT detail FROM base_mutations").fetchall() == [(detail,)]
    finally:
        store.close()


def test_partial_materialization_inside_untracked_directory_requires_recovery(repo: Path) -> None:
    before = git(repo, "rev-parse", "HEAD")
    directory = repo / "untracked"
    directory.mkdir()
    incoming = directory / "new.txt"
    incoming.write_text("incoming")
    git(repo, "add", "untracked/new.txt")
    git(repo, "commit", "-qm", "incoming")
    after = git(repo, "rev-parse", "HEAD")
    git(repo, "reset", "--hard", before)
    directory.mkdir(exist_ok=True)
    (directory / "existing.txt").write_text("preserve")
    status = git(repo, "status", "--porcelain", "--", "untracked")
    store = TaskRunStore(repo / ".factory/trace.db")
    try:
        with worker(repo, "base", after, "materialize") as process:
            process.kill()
            process.wait(timeout=10)
        assert git(repo, "status", "--porcelain", "--", "untracked") == status
        with pytest.raises(TaskRunError, match="base_recovery_required"):
            store.recover_base()
        incoming.unlink()
        store.recover_base()
        store.claim(row(repo, "recovered"))
    finally:
        store.close()


@pytest.mark.parametrize("retry_first", [False, True])
def test_free_branch_rechecks_retry_and_retires_removed_paths(
    repo: Path, monkeypatch: pytest.MonkeyPatch, retry_first: bool
) -> None:
    from types import SimpleNamespace

    from aifactory.review.context import _free_branch
    from aifactory.review.errors import ReviewError
    from aifactory.run.cleanup import RunContext
    from aifactory.runstore.rows import TaskPrRow

    store = TaskRunStore(repo / ".factory/trace.db")
    try:
        old = row(repo, "old")
        path = Path(old.worktree)
        git(repo, "worktree", "add", "-b", old.branch, str(path))
        store.claim(old)
        store.finish("old", "failed", None, "failure")
        ctx = RunContext(
            repo, cast(RunConfig, SimpleNamespace()), store, cast(GitProvider, SimpleNamespace())
        )
        pr = cast(TaskPrRow, SimpleNamespace(branch=old.branch))
        if retry_first:
            # Admission wins after the initial review check but before destruction.
            store.reclaim("old", os.getpid(), {})
            with pytest.raises(ReviewError, match="already_running"):
                _free_branch(ctx, pr)
            assert path.is_dir()
        else:
            assert _free_branch(ctx, pr) == []
            assert not path.exists()
            with pytest.raises(TaskRunError, match="run_not_retryable"):
                store.reclaim("old", os.getpid(), {})
    finally:
        store.close()


def test_base_pending_is_bounded_and_distinct_from_sqlite_busy(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aifactory.runstore.base import is_db_busy

    store = TaskRunStore(repo / ".factory/trace.db")
    try:
        monkeypatch.setattr("aifactory.runstore.base.ADMISSION_TIMEOUT", 0.1)
        with worker(repo, "base", git(repo, "rev-parse", "HEAD"), "unchanged") as process:
            with pytest.raises(TaskRunError, match="base_mutation_pending") as caught:
                store.claim(row(repo, "blocked"))
            assert not is_db_busy(caught.value)
            assert not store.conn.in_transaction
            release(process)
            _, stderr = process.communicate(timeout=30)
            assert process.returncode == 0, stderr
        store.claim(row(repo, "after"))
    finally:
        store.close()
