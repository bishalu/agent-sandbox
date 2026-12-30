"""gitdir: which git paths a worktree sandbox mounts, and which are read-only."""

import subprocess

import pytest

from agent_sandbox import config, gitdir, mounts, worktree
from agent_sandbox.errors import MountError


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)


@pytest.fixture
def repo(home, tmp_path):
    root = tmp_path / "src"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "commit", "-q", "--allow-empty", "-m", "init")
    return root


@pytest.fixture
def ws(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WORKTREES", tmp_path / "worktrees")
    return worktree.create(repo, sandbox_id="src-00000001")


@pytest.mark.parametrize("path", [
    "config", "config.worktree", "HEAD", "index", "hooks", "info", "modules", "worktrees",
    "worktrees/src-00000001/config.worktree",
    "worktrees/src-00000001/commondir", "worktrees/src-00000001/gitdir"])
def test_overlay_is_read_only(repo, ws, path):
    common, warning = gitdir.check(repo)
    assert warning is None
    mounted, trusted = gitdir.git_mounts(ws, common)
    (overlay,) = [m for m in mounted if m.container == str(repo / ".git" / path)]
    assert overlay.read_only
    assert overlay.docker_args()[1].endswith(",ro")
    assert overlay not in trusted


def test_the_worktrees_pointer_is_read_only_at_both_places_it_is_mounted(repo, ws):
    mounted, _ = gitdir.git_mounts(ws, repo / ".git")
    pointers = [m for m in mounted if m.host == ws.path / ".git"]
    assert [m.container for m in pointers] == ["/workspace/.git", str(ws.path / ".git")]
    assert all(m.read_only for m in pointers)


def test_read_write_mounts_are_exactly_the_trusted_set(repo, ws):
    mounted, trusted = gitdir.git_mounts(ws, repo / ".git")
    writable = [m for m in mounted if not m.read_only]
    assert writable == trusted
    assert [m.host for m in writable] == [
        repo / ".git", ws.path, repo / ".git" / "worktrees" / ws.sandbox_id]


def test_everything_git_in_a_worktree_does_not_write_is_read_only(repo, ws):
    """A rebase the user has in progress, for example, or a tool's own folder."""
    git = repo / ".git"
    for name in ("rebase-merge", "sequencer", "some-tool"):
        (git / name).mkdir()
    (git / "BISECT_LOG").write_text("")
    (git / "index.lock").write_text("")         # gone in a moment, so it cannot be mounted
    mounted, _ = gitdir.git_mounts(ws, git)
    read_only = {m.host.name for m in mounted if m.read_only and m.host.parent == git}
    assert {p.name for p in git.iterdir()} - read_only == {
        "objects", "refs", "logs", "index.lock"}


@pytest.mark.parametrize("name", ["hooks", "config", "info", "description", "objects"])
def test_a_link_in_the_shared_directory_is_refused_before_a_start(repo, ws, tmp_path, name):
    path = repo / ".git" / name
    path.rename(tmp_path / "elsewhere")
    path.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(MountError) as e:
        gitdir.git_mounts(ws, repo / ".git")
    assert str(path) in e.value.message


def test_a_missing_overlay_source_is_replaced_by_an_empty_one(repo, ws):
    """Skipping it would leave the path writable in the container."""
    assert not (repo / ".git" / "modules").exists()
    assert not (repo / ".git" / "config.worktree").exists()
    mounted, _ = gitdir.git_mounts(ws, repo / ".git")
    source = {m.container: m.host for m in mounted}
    stand_ins = config.RUNS / ws.sandbox_id / "git-overlays"
    modules = source[str(repo / ".git" / "modules")]
    assert modules == stand_ins / "modules" and list(modules.iterdir()) == []
    config_worktree = source[str(repo / ".git" / "config.worktree")]
    assert config_worktree == stand_ins / "config.worktree"
    assert config_worktree.read_bytes() == b""
    # Nothing is created in the host repository to make the mount work.
    assert not (repo / ".git" / "modules").exists()


def test_a_linked_worktree_source_gets_a_warning_and_no_shared_git_mounts(
        repo, tmp_path, monkeypatch):
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "-q", str(linked))
    common, warning = gitdir.check(linked)
    assert common is None
    assert "linked worktree" in warning
    # The agent could still change the pointer, so that is read-only there too.
    monkeypatch.setattr(config, "WORKTREES", tmp_path / "worktrees")
    ws = worktree.create(linked, sandbox_id="linked-00000001")
    plan = mounts.plan_for(ws, {})
    assert warning in plan.warnings
    assert [(m.host, m.container, m.read_only) for m in plan.mounts] == [
        (ws.path / ".git", "/workspace/.git", True)]


def test_a_workspace_git_did_not_create_is_refused(repo, tmp_path):
    stray = worktree.Workspace("src-00000002", tmp_path / "src-00000002", "worktree", repo=repo)
    with pytest.raises(MountError, match="admin directory missing"):
        gitdir.git_mounts(stray, repo / ".git")


@pytest.mark.parametrize("path", [".git", ".git/worktrees/src-00000001"])
def test_removal_inside_the_host_git_directory_is_refused(repo, path):
    with pytest.raises(MountError, match="refusing to remove"):
        gitdir.guard_removal(repo / path, repo)
