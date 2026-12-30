"""rm, clean and --rm: work that exists nowhere else, and a sandbox in use,
are never removed by accident.

Real git in throwaway repositories, driven through the real command line.
Docker is a stand-in that answers `docker ps`, or does not.
"""
# ruff: noqa: F811  (fixtures imported from test_hostgit)

import json
import os
import resource
import shutil
import struct
import subprocess

import pytest

from agent_sandbox import cleanup, cli, config, gitdir, hostgit, image, locks, safefs, state, worktree
from agent_sandbox.metadata import RunRecord
from test_hostgit import (  # noqa: F401  (fixtures)
    _admin, _break_head, _empty_git, _git, _lose_refs, _record, launched, repo, user, ws)

SID = "src-00000001"
CONTAINER = f"agent-sandbox-{SID}-100-42"
RM = ["rm", SID]
CLEAN = ["clean", "--older-than", "0"]


@pytest.fixture
def docker(user, monkeypatch):
    """`docker.up` maps each container to its sandbox; None is a daemon that is
    down. One that does not `stops` leaves its containers running."""
    class Docker:
        up = {}
        stops = True

    def run(args):
        if Docker.up is None:
            return subprocess.CompletedProcess(args, 1, "", "Cannot connect to the Docker daemon")
        if args[:2] == ["rm", "-f"]:
            if Docker.stops:
                for name in args[2:]:
                    del Docker.up[name]
            return subprocess.CompletedProcess(args, int(not Docker.stops), "", "")
        assert args[0] == "ps"
        rows = "".join(f"{name}\t{sid}\n" for name, sid in Docker.up.items())
        return subprocess.CompletedProcess(args, 0, rows, "")

    monkeypatch.setattr(config, "run_docker", run)
    return Docker


def _commit(ws, name="work"):
    (ws.path / name).write_text(f"{name}\n")
    _git(ws.path, "add", ".")
    _git(ws.path, "commit", "-qm", name)
    return _git(ws.path, "rev-parse", "HEAD").strip()


def _entry(status, container=CONTAINER, pid=None):
    """Add a container entry to the sandbox's record, as a launch does."""
    rec = RunRecord.load(SID).add_container(container, "runc", ["bash"], status, pid=pid)
    rec.update(status=status).save()


def _branches_holding(repo, commit):
    return _git(repo, "branch", "--format=%(refname:short)", "--contains", commit).split()


# ---------------------------------------------------------------- unmerged commits
@pytest.mark.parametrize("command", [RM, CLEAN], ids=" ".join)
def test_a_commit_left_behind_on_the_sandbox_branch_is_kept(repo, ws, docker, capfd, command):
    commit = _commit(ws)
    _git(ws.path, "checkout", "-q", "--detach", "main")
    assert cli.main(command) == (1 if command == RM else 0)
    out = "".join(capfd.readouterr())
    assert "1 commit(s) not present on any other branch" in out and commit[:7] in out
    assert ws.path.exists()
    assert _branches_holding(repo, commit) == [ws.branch]


def test_commits_on_the_checkout_and_on_the_branch_are_both_counted(repo, ws, docker, capfd):
    on_branch = _commit(ws, "one")
    _git(ws.path, "checkout", "-q", "--detach", "main")
    detached = _commit(ws, "two")
    assert cli.main(RM) == 1
    err = capfd.readouterr().err
    assert "2 commit(s)" in err and on_branch[:7] in err and detached[:7] in err


def test_a_renamed_sandbox_branch_holds_its_own_commits(repo, ws, docker):
    commit = _commit(ws)
    _git(ws.path, "branch", "-m", "topic")
    assert cli.main(RM) == 0
    assert _branches_holding(repo, commit) == ["topic"]


@pytest.mark.parametrize("command", [RM, CLEAN], ids=" ".join)
def test_a_commit_another_branch_holds_does_not_stop_removal(repo, ws, docker, command):
    commit = _commit(ws)
    _git(repo, "branch", "topic", commit)
    assert cli.main(command) == 0
    assert not ws.path.exists()
    assert _branches_holding(repo, commit) == ["topic"]


def test_a_commit_a_remote_holds_does_not_stop_removal(repo, ws, docker):
    _git(repo, "update-ref", "refs/remotes/origin/topic", _commit(ws))
    assert cli.main(RM) == 0
    assert not ws.path.exists()


@pytest.mark.parametrize("detached", [False, True], ids=["branch", "detached"])
@pytest.mark.parametrize("command", [RM, CLEAN], ids=" ".join)
def test_commits_are_kept_when_the_worktree_folder_is_gone(
        repo, ws, docker, capfd, command, detached):
    if detached:
        _git(ws.path, "checkout", "-q", "--detach")
    commit = _commit(ws)
    ws.path.rename(ws.path.with_name("moved"))
    cli.main(command)
    assert commit[:7] in "".join(capfd.readouterr())
    assert _admin(repo, ws).is_dir()
    assert _git(repo, "branch", "--list", ws.branch)


def test_a_sandbox_whose_folder_was_pruned_by_the_user_can_be_removed(repo, ws, docker):
    _git(repo, "worktree", "remove", ws.path)
    assert cli.main(CLEAN) == 0
    assert RunRecord.load(SID) is None


def test_a_branch_that_only_points_to_the_sandbox_branch_holds_nothing(repo, ws, docker, capfd):
    commit = _commit(ws)
    _git(repo, "symbolic-ref", "refs/heads/alias", f"refs/heads/{ws.branch}")
    _git(repo, "symbolic-ref", "refs/remotes/alias", f"refs/heads/{ws.branch}")
    assert cli.main(RM) == 1
    assert commit[:7] in capfd.readouterr().err


@pytest.mark.parametrize("command", [RM, [*RM, "--force"], CLEAN], ids=" ".join)
def test_commits_left_on_a_detached_head_are_named_on_removal(repo, ws, docker, capfd, command):
    _git(ws.path, "checkout", "-q", "--detach")
    commit = _commit(ws)
    _git(ws.path, "checkout", "-q", ws.branch)
    assert cli.main(command) == 0
    assert commit[:7] in capfd.readouterr().err
    assert not ws.path.exists()


def test_removal_without_commits_left_behind_names_none(repo, ws, docker, capfd):
    _git(repo, "branch", "topic", _commit(ws))
    assert cli.main(RM) == 0
    assert capfd.readouterr().err == ""


def _by_a_replace_ref(repo, main, commit):
    """Git reads another commit in place of main's, one that has ours as a parent."""
    fake = _git(repo, "commit-tree", f"{main}^{{tree}}", "-p", commit, "-m", "x").strip()
    _git(repo, "update-ref", f"refs/replace/{main}", fake)


def _by_a_commit_graph(repo, main, commit):
    """Git takes a commit's parents from this file when there is one."""
    _git(repo, "commit-graph", "write", "--reachable")
    path = repo / ".git" / "objects" / "info" / "commit-graph"
    graph = bytearray(path.read_bytes())
    chunks = {bytes(graph[at:at + 4]): struct.unpack(">Q", graph[at + 4:at + 12])[0]
              for at in range(8, 8 + 12 * graph[6], 12)}
    order = sorted([main, commit])              # each has 20 bytes of tree, then two parents
    at = chunks[b"CDAT"] + 36 * order.index(main) + 20
    graph[at:at + 4] = struct.pack(">I", order.index(commit))
    path.chmod(0o644)
    path.write_bytes(graph)


@pytest.mark.parametrize("hide", [_by_a_replace_ref, _by_a_commit_graph])
def test_a_commit_that_only_seems_to_be_on_another_branch_is_kept(repo, ws, docker, capfd, hide):
    commit = _commit(ws)
    hide(repo, _git(repo, "rev-parse", "main").strip(), commit)
    assert _git(repo, "rev-list", commit, "--not", "main") == ""        # git is taken in
    assert cli.main(RM) == 1
    assert commit[:7] in capfd.readouterr().err and ws.path.exists()


def test_other_worktrees_are_left_alone(repo, ws, docker, tmp_path):
    """One whose folder is missing may be on a disk that is not plugged in."""
    for name in ("theirs", "src-00000002"):
        _git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / name))
        (tmp_path / name).rename(tmp_path / f"{name}-moved")
    assert cli.main(RM) == 0
    assert not _admin(repo, ws).exists()
    assert sorted(p.name for p in (repo / ".git" / "worktrees").iterdir()) == [
        "src-00000002", "theirs"]


@pytest.mark.parametrize("folder", ["there", "gone"])
def test_a_locked_worktree_is_removed_whole(repo, ws, docker, folder):
    _git(ws.path, "worktree", "lock", str(ws.path))
    if folder == "gone":
        ws.path.rename(ws.path.with_name("moved"))
    assert cli.main(RM) == 0
    assert not ws.path.exists() and not _admin(repo, ws).exists()
    assert not _git(repo, "branch", "--list", ws.branch)


def test_a_branch_git_will_not_delete_is_reported_and_the_record_kept(repo, ws, docker, capfd):
    _git(ws.path, "checkout", "-q", "--detach")
    _git(repo, "checkout", "-q", ws.branch)
    assert cli.main(RM) == 1
    assert ws.branch in capfd.readouterr().err
    assert RunRecord.load(SID)
    _git(repo, "checkout", "-q", "main")
    assert cli.main(RM) == 0
    assert RunRecord.load(SID) is None and not _git(repo, "branch", "--list", ws.branch)


def test_a_folder_that_cannot_be_deleted_is_reported(repo, ws, docker, capfd, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(safefs, "delete_folder", lambda path: None)
        assert cli.main([*RM, "--force"]) == 1
    assert "could not delete" in capfd.readouterr().err
    assert RunRecord.load(SID)
    assert cli.main([*RM, "--force"]) == 0


@pytest.mark.parametrize("mode", [0o555, 0o000], ids=oct)
def test_folders_without_write_permission_are_removed(repo, ws, docker, tmp_path, mode):
    """Go's module cache makes such folders, for example. No link is followed."""
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o500)
    (repo / ".git" / "info" / "exclude").write_text("cache\n")
    deep = ws.path / "cache" / "deep"
    deep.mkdir(parents=True)
    (deep / "f").write_text("x\n")
    (deep / "link").symlink_to(outside)
    deep.chmod(mode)
    deep.parent.chmod(0o555)
    assert cli.main(RM) == 0
    assert not ws.path.exists() and RunRecord.load(SID) is None
    assert outside.stat().st_mode & 0o777 == 0o500


def test_a_folder_whose_mode_we_may_not_change_is_still_emptied(repo, ws, docker, monkeypatch):
    """One that another user in the container made, open to everyone."""
    (ws.path / "theirs").mkdir()
    (ws.path / "theirs" / "f").write_text("x\n")

    def chmod(*args, **kw):
        raise PermissionError

    monkeypatch.setattr(os, "chmod", chmod)
    assert cli.main([*RM, "--force"]) == 0
    assert not ws.path.exists()


def test_very_deep_folders_are_removed(repo, ws, docker):
    """Deeper than Python recurses, than files can be open, and than a path can be long."""
    fd = os.open(ws.path, os.O_RDONLY)
    for _ in range(1200):
        os.mkdir("deep", dir_fd=fd)
        below = os.open("deep", os.O_RDONLY, dir_fd=fd)
        os.close(fd)
        fd = below
    os.close(os.open("f", os.O_CREAT | os.O_WRONLY, dir_fd=fd))
    os.close(fd)
    limits = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (256, limits[1]))
    try:
        assert cli.main([*RM, "--force"]) == 0
        assert not ws.path.exists()
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, limits)
        subprocess.run(["rm", "-rf", str(ws.path)], check=True)


# ---------------------------------------------------------------- a source git cannot use
def _lose_git(repo):
    shutil.rmtree(repo / ".git")


@pytest.mark.parametrize("damage", [_lose_git, _empty_git, _break_head, _lose_refs])
def test_a_sandbox_whose_source_is_no_repository_can_be_removed_by_force(
        repo, ws, docker, capfd, damage):
    damage(repo)
    assert cli.main(RM) == 1
    assert ws.path.exists()
    capfd.readouterr()
    assert cli.main([*RM, "--force"]) == 0
    assert f"git cannot use {repo}" in capfd.readouterr().err
    assert not ws.path.exists() and not (config.RUNS / SID).exists()


# ---------------------------------------------------------------- git waits
@pytest.fixture
def pipe(repo, ws, monkeypatch):
    """Makes a named pipe, on which git waits, in the worktree or its state."""
    monkeypatch.setattr(hostgit, "TIMEOUT", 2)

    def make(where):
        path = {"ignore": ws.path / ".gitignore", "log": _admin(repo, ws) / "logs" / "HEAD",
                "head": _admin(repo, ws) / "HEAD"}[where]
        path.unlink(missing_ok=True)
        os.mkfifo(path)
    return make


@pytest.mark.parametrize("where", ["ignore", "head"])
@pytest.mark.parametrize("command", [RM, CLEAN], ids=" ".join)
def test_no_answer_from_git_keeps_the_sandbox(repo, ws, docker, capfd, pipe, where, command):
    pipe(where)
    assert cli.main(command) == 1
    assert ("did not finish" if where == "ignore" else "cannot safely read") in capfd.readouterr().err
    assert ws.path.exists() and RunRecord.load(SID)
    assert (repo / ".git" / "refs" / "heads" / ws.branch).exists()


@pytest.mark.parametrize("where", ["ignore", "log", "head"])
def test_forced_removal_does_not_wait_for_ever(repo, ws, docker, capfd, pipe, where):
    pipe(where)
    assert cli.main([*RM, "--force"]) == 0
    err = capfd.readouterr().err
    assert ("could not be named" in err) == (where != "ignore")
    # Known to be a pipe without asking git, which would take minutes.
    assert "did not finish" not in err
    assert not ws.path.exists() and not _admin(repo, ws).exists()
    assert not _git(repo, "branch", "--list", ws.branch)


@pytest.mark.parametrize("flags", [[], ["--force"]], ids=["rm", "rm --force"])
def test_an_unknown_sandbox_is_an_error(repo, ws, docker, capfd, flags):
    assert cli.main(["rm", "src-0000000l", *flags]) == 1
    assert "no sandbox 'src-0000000l'" in capfd.readouterr().err
    assert ws.path.exists()


# ---------------------------------------------------------------- work that git status does not show
@pytest.mark.parametrize("mark", ["--skip-worktree", "--assume-unchanged"])
@pytest.mark.parametrize("command", [RM, CLEAN], ids=" ".join)
def test_an_edit_git_was_told_to_ignore_is_work(repo, ws, docker, capfd, command, mark):
    _git(ws.path, "update-index", mark, "tracked")
    (ws.path / "tracked").write_text("edited\n")
    cli.main(command)
    assert "'tracked'" in "".join(capfd.readouterr())
    assert (ws.path / "tracked").read_text() == "edited\n"


def test_a_file_left_out_of_a_sparse_checkout_is_not_work(repo, ws, docker):
    _git(ws.path, "update-index", "--skip-worktree", "tracked")
    (ws.path / "tracked").unlink()
    assert cli.main(RM) == 0


@pytest.mark.parametrize("backend", ["--merge", "--apply"])
def test_changes_set_aside_by_a_stopped_rebase_are_work(repo, ws, docker, capfd, backend):
    (repo / "clash").write_text("main\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "clash")
    _commit(ws, "clash")
    _git(repo, "branch", "keep", ws.branch)      # the commit alone is safe to drop
    (ws.path / "tracked").write_text("not committed\n")
    with pytest.raises(subprocess.CalledProcessError):
        _git(ws.path, "rebase", backend, "--autostash", "main")
    _git(ws.path, "checkout", "-q", "-f", "HEAD")
    assert cli.main(RM) == 1
    assert "--autostash" in capfd.readouterr().err
    assert ws.path.exists()


def test_changes_set_aside_by_a_stopped_merge_are_work(repo, ws, docker, capfd):
    (repo / "clash").write_text("main\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "clash")
    _commit(ws, "clash")
    _git(repo, "branch", "keep", ws.branch)      # the commit alone is safe to drop
    (ws.path / "tracked").write_text("not committed\n")
    with pytest.raises(subprocess.CalledProcessError):
        _git(ws.path, "merge", "--autostash", "main")
    _git(ws.path, "checkout", "-q", "-f", "HEAD", "--", ".")
    assert (_admin(repo, ws) / "MERGE_AUTOSTASH").exists()
    assert not worktree.has_uncommitted_work(ws)
    assert cli.main(RM) == 1
    assert "--autostash" in capfd.readouterr().err


@pytest.fixture
def linked(repo):
    """A repository that links to another one from its folder `lib/sub`."""
    _git(repo, "update-index", "--add", "--cacheinfo",
         f"160000,{_git(repo, 'rev-parse', 'HEAD').strip()},lib/sub")
    (repo / "src" / "deep").mkdir(parents=True)
    (repo / "src" / "deep" / "code").write_text("x\n")
    (repo / ".gitignore").write_text("ignored\n")
    _git(repo, "add", "src", ".gitignore")
    _git(repo, "commit", "-qm", "link")
    return _record(worktree.create(repo, sandbox_id=SID))


@pytest.mark.parametrize("change", [
    lambda repo: ["--cacheinfo", f"160000,{_git(repo, 'rev-parse', 'HEAD').strip()},lib/sub"],
    lambda repo: ["--force-remove", "lib/sub"]], ids=["moved", "removed"])
@pytest.mark.parametrize("command", [RM, CLEAN], ids=" ".join)
def test_a_staged_submodule_change_is_work(repo, linked, docker, capfd, command, change):
    _git(linked.path, "update-index", *change(repo))
    cli.main(command)
    assert "uncommitted changes" in "".join(capfd.readouterr())
    assert linked.path.exists()


@pytest.mark.parametrize("folder", ["src", "src/deep", "lib"])
def test_a_repository_made_in_a_tracked_folder_is_work(linked, docker, capfd, folder):
    _git(linked.path / folder, "init", "-q")
    _git(linked.path / folder, "commit", "-q", "--allow-empty", "-m", "only here")
    assert _git(linked.path, "status", "--porcelain") == ""
    assert cli.main(RM) == 1
    assert f"a nested repository ({folder!r})" in capfd.readouterr().err


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every folder")
def test_a_folder_git_cannot_read_is_work(ws, docker):
    locked = ws.path / "locked"
    locked.mkdir()
    (locked / "work.txt").write_text("only here")
    locked.chmod(0)
    try:
        assert cli.main(RM) == 1
    finally:
        locked.chmod(0o700)
    assert (locked / "work.txt").read_text() == "only here"


def test_a_submodule_and_an_ignored_repository_are_not_work(linked, docker):
    _git(linked.path, "init", "-q", "ignored")
    assert (linked.path / "lib" / "sub").is_dir()
    assert cli.main(RM) == 0


def test_forced_removal_discards_commits(repo, ws, docker):
    _commit(ws)
    assert cli.main([*RM, "--force"]) == 0
    assert not ws.path.exists() and not _git(repo, "branch", "--list", ws.branch)


# ---------------------------------------------------------------- git cannot answer
def _lose_a_commit(repo, ws):
    parent = _commit(ws, "one")
    _commit(ws, "two")
    (repo / ".git" / "objects" / parent[:2] / parent[2:]).unlink()


def _break_the_checkout(repo, ws):
    _commit(ws)
    (_admin(repo, ws) / "HEAD").write_text("garbage\n")


def _break_the_branch(repo, ws):
    _commit(ws)
    _git(ws.path, "checkout", "-q", "--detach", "main")
    (repo / ".git" / "refs" / "heads" / ws.branch).write_text("garbage\n")


@pytest.mark.parametrize("damage", [_lose_a_commit, _break_the_checkout, _break_the_branch])
@pytest.mark.parametrize("command", [RM, CLEAN], ids=" ".join)
def test_corrupt_git_metadata_stops_removal(repo, ws, docker, capfd, command, damage):
    damage(repo, ws)
    cli.main(command)
    assert "commits git could not check" in "".join(capfd.readouterr())
    assert (ws.path / "tracked").exists() and _admin(repo, ws).is_dir()
    assert (repo / ".git" / "refs" / "heads" / ws.branch).exists()


# ---------------------------------------------------------------- a sandbox in use
def _container_up(docker):
    _entry("running")
    docker.up = {CONTAINER: SID}


def _an_earlier_container_up(docker):
    """A second shell was opened in the sandbox, and has exited."""
    _entry("running")
    _entry("completed", f"{CONTAINER}0")
    docker.up = {CONTAINER: SID}


def _a_container_the_record_lost(docker):
    """Two launches write one record, so the later write can drop an entry."""
    _entry("completed", f"{CONTAINER}0")
    docker.up = {CONTAINER: SID}


def _launching(docker):
    _entry("waiting", pid=os.getpid())


def _docker_down(docker):
    _entry("running")
    docker.up = None


IN_USE = [_container_up, _an_earlier_container_up, _a_container_the_record_lost,
          _launching, _docker_down]


@pytest.mark.parametrize("in_use", IN_USE)
@pytest.mark.parametrize("command", [RM, CLEAN, [*CLEAN, "--force"]], ids=" ".join)
def test_a_sandbox_in_use_is_left_alone(repo, ws, docker, capfd, command, in_use):
    in_use(docker)
    assert cli.main(command) == (1 if command == RM else 0)
    assert "in use" in "".join(capfd.readouterr())
    assert ws.path.exists() and RunRecord.load(SID)
    assert _git(repo, "branch", "--list", ws.branch)


@pytest.mark.parametrize("in_use", IN_USE)
def test_only_a_forced_rm_removes_a_sandbox_in_use(repo, ws, docker, in_use):
    in_use(docker)
    assert cli.main([*RM, "--force"]) == 0
    assert not ws.path.exists()


def _note(repo, ws):
    """As before a start."""
    gitdir.git_mounts(ws, repo / ".git")


def test_a_forced_rm_stops_the_sandboxes_containers_first(repo, ws, docker, capfd):
    _note(repo, ws)
    _container_up(docker)
    docker.up["other"] = "zoo-00000001"
    assert cli.main([*RM, "--force"]) == 0
    assert docker.up == {"other": "zoo-00000001"}
    assert CONTAINER in capfd.readouterr().err
    assert not ws.path.exists() and not (config.RUNS / SID).exists()


def test_what_a_container_leaves_as_it_is_stopped_is_named(
        repo, ws, docker, capfd, monkeypatch):
    _note(repo, ws)
    _container_up(docker)
    real = config.run_docker
    monkeypatch.setattr(config, "run_docker", lambda args: (
        args[0] == "rm" and (repo / ".git" / "rebase-merge").mkdir(), real(args))[1])
    assert cli.main([*RM, "--force"]) == 1
    assert "rebase-merge" in capfd.readouterr().err
    assert ws.path.exists() and RunRecord.load(SID)


@pytest.mark.parametrize("why", ["Docker does not answer", "could not be stopped", "has not ended"])
def test_a_forced_rm_forgets_nothing_while_something_may_still_write(
        repo, ws, docker, capfd, why):
    _note(repo, ws)
    _container_up(docker)
    launch = worktree.reopen(SID)
    if why == "Docker does not answer":
        docker.up = None
    elif why == "could not be stopped":
        docker.stops = False
    else:
        launch.hold()
    assert cli.main([*RM, "--force"]) == 0
    assert why in capfd.readouterr().err
    assert not ws.path.exists() and not _git(repo, "branch", "--list", ws.branch)
    assert sorted(p.name for p in (config.RUNS / SID).iterdir()) == [hostgit.ENTRIES, "run.json"]
    if why == "has not ended":                  # and it still counts as a user of the sandbox
        assert not worktree._use_lock(SID).acquire(blocking=False)
    planted = repo / ".git" / "rebase-merge"
    planted.mkdir()
    launch.release()
    docker.up, docker.stops = {}, True
    for command in (RM, [*RM, "--force"], CLEAN):
        assert cli.main(command) == 1
        assert str(planted) in capfd.readouterr().err
    planted.rmdir()
    assert cli.main(RM) == 0
    assert not (config.RUNS / SID).exists() and not list(config.LOCK_DIR.glob(f"{SID}*"))


def test_a_run_that_ends_while_docker_is_down_keeps_the_note(repo, ws, docker, launched, capfd):
    """Another container of the sandbox may run, and nothing else would tell."""
    def inside():
        docker.up = None
    launched.inside = inside
    assert cli.main(["enter", SID, "--", "true"]) == 0
    assert (config.RUNS / SID / hostgit.ENTRIES).exists()
    launched.inside = lambda: None
    docker.up = {}
    assert cli.main(["enter", SID, "--", "true"]) == 0
    assert not (config.RUNS / SID / hostgit.ENTRIES).exists()


def test_clean_names_what_is_in_use_and_never_lists_it_for_removal(repo, ws, docker, capfd):
    _container_up(docker)
    assert cli.main([*CLEAN, "--force", "--dry-run", "--json"]) == 0
    out = json.loads(capfd.readouterr().out)["sandboxes"]
    assert out["candidates"] == []
    (row,) = out["active"]
    assert row["id"] == SID and CONTAINER in row["reason"]


def test_another_sandboxes_container_does_not_stop_removal(repo, ws, docker):
    _entry("running")
    docker.up = {f"agent-sandbox-{SID}-other-1-2": f"{SID}-other"}
    assert cli.main(RM) == 0


@pytest.mark.parametrize("command", [RM, CLEAN], ids=" ".join)
def test_a_finished_sandbox_is_removed_while_docker_is_down(repo, ws, docker, command):
    _entry("completed")
    docker.up = None
    assert cli.main(command) == 0
    assert not ws.path.exists()


def test_a_missing_docker_program_is_docker_not_answering(monkeypatch):
    def run(args):
        raise FileNotFoundError("docker")
    monkeypatch.setattr(config, "run_docker", run)
    assert state.containers() is None


# ---------------------------------------------------------------- one that cannot be checked
@pytest.mark.parametrize("flags", [[], ["--force"], ["--json"], ["--dry-run"]], ids=" ".join)
def test_an_alarm_in_one_repository_does_not_stop_clean_for_others(
        user, repo, ws, docker, capfd, flags):
    second = user / "zoo"                       # surveyed after the first
    second.mkdir()
    _git(second, "init", "-q")
    _git(second, "commit", "-q", "--allow-empty", "-m", "init")
    other = _record(worktree.create(second, sandbox_id="zoo-00000001"))
    planted = repo / ".git" / "commondir"
    planted.write_text("x\n")
    assert cli.main([*CLEAN, *flags]) == 1
    out, err = capfd.readouterr()
    assert f"kept {SID}" in err and str(planted) in err and "→" in err
    assert ws.path.exists() and RunRecord.load(SID)
    assert other.path.exists() == ("--dry-run" in flags)
    if "--json" in flags:
        done = json.loads(out)["sandboxes"]
        assert done["removed"] == [other.sandbox_id]
        assert [f["id"] for f in done["failed"]] == [SID]
    else:
        assert f"{'would remove' if '--dry-run' in flags else 'removed'} {other.sandbox_id}" in out


def test_clean_reports_a_removal_that_fails(repo, ws, docker, capfd, monkeypatch):
    def remove(*args, **kw):
        raise OSError("disk trouble")

    monkeypatch.setattr(worktree, "remove", remove)
    assert cli.main(CLEAN) == 1
    assert f"kept {SID}: disk trouble" in capfd.readouterr().err


# ---------------------------------------------------------------- between looking and removing
def test_the_record_is_read_once_nothing_else_can_write_it(
        repo, ws, docker, monkeypatch):
    """A start that has just let go of the lock may have added to it."""
    docker.up = None
    real = locks.FileFlock.acquire

    def acquire(self, *args, **kw):
        _entry("running")
        return real(self, *args, **kw)

    monkeypatch.setattr(locks.FileFlock, "acquire", acquire)
    assert cli.main(RM) == 1
    assert ws.path.exists()


@pytest.mark.parametrize("change", ["commit", "start"])
def test_clean_checks_again_before_each_removal(repo, ws, docker, capfd, monkeypatch, change):
    real = worktree.remove

    def remove(*args, **kw):
        if change == "commit":
            _commit(ws)
        else:
            _container_up(docker)
        return real(*args, **kw)

    monkeypatch.setattr(worktree, "remove", remove)
    assert cli.main([*CLEAN, *(["--force"] if change == "start" else [])]) == 0
    out = capfd.readouterr().out
    assert f"kept {SID}" in out and f"removed {SID}" not in out
    assert ws.path.exists()


@pytest.mark.parametrize("command", [RM, CLEAN, [*CLEAN, "--force"]], ids=" ".join)
def test_a_sandbox_being_started_is_left_alone(
        repo, ws, docker, launched, capfd, monkeypatch, command):
    """Before a container or a record of one exists, as while an image is built."""
    def ensure(img, **kw):
        assert cli.main(command) == (1 if command == RM else 0)
        assert "in use" in "".join(capfd.readouterr())
        return img

    monkeypatch.setattr(image, "ensure", ensure)
    assert cli.main(["enter", SID, "--", "true"]) == 0
    assert ws.path.exists() and len(launched) == 1
    assert cli.main(RM) == 0                     # and once it has ended, it can go
    assert not list(config.LOCK_DIR.glob(f"{SID}*"))


def test_an_unknown_sandbox_is_reported_before_an_image_is_built(launched, monkeypatch, capfd):
    monkeypatch.setattr(image, "ensure", lambda *a, **kw: pytest.fail("built an image"))
    assert cli.main(["enter", "gone-00000000", "--", "true"]) == 1
    assert "no sandbox 'gone-00000000'" in capfd.readouterr().err


def test_a_start_that_loses_to_a_removal_says_so(repo, ws, docker, launched, capfd, monkeypatch):
    real = worktree.reopen

    def reopen(sandbox_id):
        found = real(sandbox_id)
        assert cli.main(RM) == 0
        return found

    monkeypatch.setattr(worktree, "reopen", reopen)
    assert cli.main(["enter", SID, "--", "true"]) == 1
    assert "has just been removed" in capfd.readouterr().err
    assert launched == [] and RunRecord.load(SID) is None


def test_docker_cleanup_leaves_a_container_that_has_started_since(monkeypatch):
    calls = []

    def docker(args):
        calls.append(args)
        refused = args == ["rm", "started"]
        listed = "started one\nstopped two\n" if args[0] == "ps" else ""
        return subprocess.CompletedProcess(args, int(refused), listed, "")

    monkeypatch.setattr(cleanup, "_docker", docker)
    assert cleanup.docker_prune()["containers"] == ["stopped two"]
    assert ["rm", "started"] in calls


# ---------------------------------------------------------------- --rm
def test_rm_after_a_run_keeps_a_commit_left_on_the_sandbox_branch(repo, docker, launched, capfd):
    def agent():
        path = launched[-1].workspace
        launched.commit = _commit(path)
        _git(path.path, "checkout", "-q", "--detach", "main")

    launched.inside = agent
    assert cli.main([str(repo), "--rm", "--", "true"]) == 0
    assert launched.commit[:7] in capfd.readouterr().err
    assert launched[0].workspace.path.exists()
    assert _branches_holding(repo, launched.commit) == [launched[0].workspace.branch]


def test_rm_after_a_run_keeps_a_sandbox_another_container_uses(repo, docker, launched, capfd):
    def agent():
        docker.up = {"other": launched[-1].sandbox_id}

    launched.inside = agent
    assert cli.main([str(repo), "--rm", "--", "true"]) == 0
    assert "in use" in capfd.readouterr().err
    assert launched[0].workspace.path.exists()
