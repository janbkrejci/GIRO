"""Backlog CLI publication from a stale base must not stage reversions of remote work."""

from pathlib import Path

import pytest
from test_base_changes_pr import _identity, _repo

from aifactory import providers
from aifactory.backlog import add_task
from aifactory.config import ProjectSettings
from aifactory.providers import git
from aifactory.providers.base import PullRequest
from aifactory.providers.local import LocalProvider
from cli_json import run_json

__all__ = ["_identity"]


def remote_edit(repo: Path) -> str:
    base = git.git(repo, "rev-parse", "origin/main")
    changes = [
        ("existing.txt", "100644", git.hash_blob(repo, b"remote edit\n")),
        ("new-test.txt", "100644", git.hash_blob(repo, b"remote test\n")),
    ]
    head = git.commit_tree_with(repo, base, changes, "Another operator's work")
    git.push_ref(repo, "origin", head, "main")
    return head


class HostedMerge(LocalProvider):
    name = "azure"
    race = False

    def create_pr(self, branch: str, title: str, body: str) -> PullRequest:
        if self.race:
            remote_edit(self.root)
        return super().create_pr(branch, title, body)

    def merge(
        self, pr: PullRequest, head_sha: str, subject: str, strategy: str | None = None
    ) -> str:
        base = git.git(self.root, "rev-parse", "origin/main")
        merged = git.merge_commit(self.root, base, head_sha, self._strategy(strategy), subject)
        git.push_ref(self.root, "origin", merged, "main")
        return merged


def prepare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, strategy: str = "squash") -> Path:
    repo = _repo(tmp_path, "auto")
    git.git(repo, "config", "core.autocrlf", "true")
    (repo / ".gitattributes").write_bytes(b"* text=auto eol=lf\n")
    (repo / "existing.txt").write_bytes(b"old\n")
    git.git(repo, "add", "--", ".gitattributes", "existing.txt")
    git.git(repo, "commit", "-m", "Original local base")
    git.git(repo, "push", "origin", "main")

    def provider(settings: ProjectSettings, root: Path) -> HostedMerge:
        return HostedMerge(root, settings.model_copy(update={"merge_strategy": strategy}))

    monkeypatch.setattr(providers, "get_provider", provider)
    return repo


@pytest.mark.parametrize("strategy", ["squash", "merge"])
@pytest.mark.parametrize("race", [False, True])
def test_backlog_cli_repaired_merge_synchronizes_entire_checkout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    strategy: str,
    race: bool,
) -> None:
    repo = prepare(tmp_path, monkeypatch, strategy)
    before = git.git(repo, "rev-parse", "HEAD")
    added = add_task(repo, "M01-S01", "Local task")
    (repo / "notes.txt").write_bytes(b"untracked notes\n")
    if race:
        monkeypatch.setattr(HostedMerge, "race", True)
    else:
        remote_edit(repo)

    code, envelope = run_json(capsys, ["backlog", "commit", "--repo", str(repo), "--json"])

    assert code == 0 and envelope["data"]["merged"]
    assert not envelope["warnings"]
    head = git.git(repo, "rev-parse", "HEAD")
    assert head != before and head == git.git(repo, "rev-parse", "origin/main")
    assert git.git(repo, "diff", "--cached") == ""
    assert git.git(repo, "diff") == ""
    assert (repo / "existing.txt").read_bytes() == b"remote edit\n"
    assert (repo / "new-test.txt").read_bytes() == b"remote test\n"
    assert git.git(repo, "show", f"HEAD:{added.path}")
    assert git.git(repo, "status", "--porcelain") == "?? notes.txt"
    assert (repo / "notes.txt").read_bytes() == b"untracked notes\n"


@pytest.mark.parametrize("work", ["dirty", "staged", "staged_task", "untracked_collision"])
def test_backlog_cli_repaired_merge_preserves_local_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    work: str,
) -> None:
    repo = prepare(tmp_path, monkeypatch)
    before = git.git(repo, "rev-parse", "HEAD")
    added = add_task(repo, "M01-S01", "Local task")
    remote_edit(repo)
    path = repo / "existing.txt"
    if work == "untracked_collision":
        path = repo / "new-test.txt"
    elif work == "staged_task":
        path = repo / added.path
    original = path.read_bytes() if path.exists() else None
    path.write_bytes(b"operator's separate work\n")
    if work in {"staged", "staged_task"}:
        git.git(repo, "add", "--", path.relative_to(repo).as_posix())
        assert original is not None
        path.write_bytes(original)
    files = {p: p.read_bytes() for p in (repo / "existing.txt", repo / added.path, path)}
    index = git.git(repo, "ls-files", "--stage")

    code, envelope = run_json(capsys, ["backlog", "commit", "--repo", str(repo), "--json"])

    assert code == 0 and envelope["data"]["merged"]
    assert envelope["warnings"]
    assert git.git(repo, "rev-parse", "HEAD") == before
    assert git.git(repo, "rev-parse", "origin/main") != before
    assert git.git(repo, "ls-files", "--stage") == index
    assert all(p.read_bytes() == content for p, content in files.items())
    if work != "untracked_collision":
        assert not (repo / "new-test.txt").exists()
