"""rm, clean and --rm: work that exists nowhere else, and a sandbox in use,
are never removed by accident.

Real git in throwaway repositories, driven through the real command line.
Docker is a stand-in that answers `docker ps`, or does not.
"""
# ruff: noqa: F811  (fixtures imported from test_hostgit)

import json
import os
import subprocess

import pytest

from agent_sandbox import cleanup, cli, config, image, state, worktree
from agent_sandbox.metadata import RunRecord
from test_hostgit import _admin, _git, launched, repo, user, ws  # noqa: F401  (fixtures)

SID = "src-00000001"
CONTAINER = f"agent-sandbox-{SID}-100-42"
RM = ["rm", SID]
CLEAN = ["clean", "--older-than", "0"]


@pytest.fixture
def docker(user, monkeypatch):
    """`docker.up` maps each container to its sandbox; None is a daemon that is down."""
    class Docker:
        up = {}

    def run(args):
        assert args[0] == "ps"
        if Docker.up is None:
            return subprocess.CompletedProcess(args, 1, "", "Cannot connect to the Docker daemon")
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


def test_a_folder_that_cannot_be_deleted_is_reported(repo, ws, docker, capfd):
    stuck = ws.path / "stuck"
    stuck.mkdir()
    (stuck / "f").write_text("x\n")
    stuck.chmod(0o555)
    try:
        assert cli.main([*RM, "--force"]) == 1
        assert "could not delete" in capfd.readouterr().err
        assert RunRecord.load(SID)
    finally:
        stuck.chmod(0o755)
    assert cli.main([*RM, "--force"]) == 0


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


# ---------------------------------------------------------------- between looking and removing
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
