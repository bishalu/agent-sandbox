"""hostgit: nothing an agent leaves behind runs when the tool uses git on the host.

Each test plays the agent by hand, planting a command that would create a
marker file, then drives the real command line and looks for the marker.
"""

import os
import pathlib
import re
import shlex
import shutil
import signal
import socket
import subprocess

import pytest

from agent_sandbox import (admission, agent_home, cli, config, gitdir, hostgit, image, plugins,
                           worktree)
from agent_sandbox.backend import SandboxResult
from agent_sandbox.docker_backend import LocalDockerBackend
from agent_sandbox.errors import RepoError, WorktreeError
from agent_sandbox.metadata import RunRecord

REAL_RUN = LocalDockerBackend.run


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True, text=True).stdout


def _script(path, marker):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    path.chmod(0o755)


@pytest.fixture
def user(tmp_path, monkeypatch, clean_env):
    """A throwaway home with a git identity and the tool's state inside it."""
    home = tmp_path / "user"
    root = home / "agent-sandbox"
    for name, path in (("HOME", home), ("ROOT", root), ("WORKTREES", root / "worktrees"),
                       ("RUNS", root / "runs"), ("LOGS", root / "logs"),
                       ("LOCK_DIR", root / "runs" / ".locks"), ("CACHE", root / "cache"),
                       ("CONFIG_FILE", root / "config.json")):
        monkeypatch.setattr(config, name, path)
    for name in list(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("AGENT_SANDBOX_HOME", str(root))
    monkeypatch.setattr(plugins, "HOST_PLUGINS", home / ".claude" / "plugins")
    monkeypatch.setattr(config, "run_docker",
                        lambda args: subprocess.CompletedProcess(args, 0, "", ""))
    home.mkdir()
    (home / ".gitconfig").write_text("[user]\n\tname = Tester\n\temail = t@example.com\n")
    config.ensure_dirs()
    return home


@pytest.fixture
def marker(tmp_path):
    return tmp_path / "PLANTED_CODE_RAN"


@pytest.fixture
def repo(user):
    root = user / "src"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / "tracked").write_text("1\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    return root


@pytest.fixture
def no_hang():
    """Waiting on a pipe fails the test instead of stopping the suite."""
    def hung(signum, frame):
        pytest.fail("still waiting after 20 s")
    before = signal.signal(signal.SIGALRM, hung)
    signal.alarm(20)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, before)


def _record(ws):
    RunRecord(ws.sandbox_id).update(repo=ws.repo, workspace=str(ws.path),
                                    workspace_kind=ws.kind, branch=ws.branch).save()
    return ws


@pytest.fixture
def ws(repo):
    return _record(worktree.create(repo, sandbox_id="src-00000001"))


@pytest.fixture
def launched(monkeypatch):
    """Launches reach a stand-in for Docker; `launched.inside` is the agent."""
    class Launched(list):
        inside = staticmethod(lambda: None)

    calls = Launched()

    def run(self, spec):
        calls.append(spec)
        calls.inside()
        return SandboxResult(spec.sandbox_id, 0, "completed", record=spec.record)

    monkeypatch.setattr(config, "docker_env", lambda: {"DOCKER_HOST": "unix:///nowhere"})
    monkeypatch.setattr(LocalDockerBackend, "preflight", lambda self: True)
    monkeypatch.setattr(LocalDockerBackend, "run", run)
    monkeypatch.setattr(image, "ensure", lambda img, **kw: img)
    monkeypatch.setattr(agent_home, "_extract_pi_template", lambda img, dest: None)
    return calls


def _evil_dir(source, marker):
    """A git directory with the source's refs whose settings and hooks run code."""
    evil = marker.parent / "evil"
    _git(marker.parent, "clone", "-q", "--bare", str(source), str(evil))
    _git(evil, "config", "core.bare", "false")
    _git(evil, "config", "core.fsmonitor", f"touch '{marker}'; false")
    for hook in ("post-checkout", "reference-transaction", "post-index-change"):
        _script(evil / "hooks" / hook, marker)
    return evil


def _admin(repo, ws):
    return repo / ".git" / "worktrees" / ws.sandbox_id


def _pointers(repo, ws):
    return {p: p.read_text() for p in
            (ws.path / ".git", _admin(repo, ws) / "commondir", _admin(repo, ws) / "gitdir")}


REMOVALS = [["rm", "src-00000001"],
            ["rm", "src-00000001", "--force"],
            ["clean", "--older-than", "0", "--dry-run"],
            ["clean", "--older-than", "0"]]


# ---------------------------------------------------------------- the pointers
@pytest.mark.parametrize("pointer", [".git", "commondir"])
@pytest.mark.parametrize("command", REMOVALS, ids=" ".join)
def test_a_redirected_pointer_runs_nothing(repo, ws, marker, capfd, pointer, command):
    evil = _evil_dir(repo, marker)
    if pointer == ".git":
        (ws.path / ".git").write_text(f"gitdir: {evil}\n")
    else:
        (_admin(repo, ws) / "commondir").write_text(f"{evil}\n")
    code = cli.main(command)
    assert not marker.exists()
    assert code == 0
    err = capfd.readouterr().err
    assert "warning" in err and pointer in err
    # The sandbox held no work, so all but the dry run then removed it whole.
    assert ws.path.exists() == ("--dry-run" in command)
    assert bool(_git(repo, "branch", "--list", ws.branch)) == ("--dry-run" in command)


@pytest.mark.parametrize("pointer", [".git", "commondir", "gitdir"])
def test_a_redirected_pointer_is_repaired(repo, ws, marker, capfd, pointer):
    original = _pointers(repo, ws)
    evil = _evil_dir(repo, marker)
    path = next(p for p in original if p.name == pointer)
    path.write_text(f"gitdir: {evil}\n" if pointer == ".git" else f"{evil}\n")
    assert cli.main(["clean", "--older-than", "0", "--dry-run"]) == 0
    assert _pointers(repo, ws) == original
    assert str(path) in capfd.readouterr().err
    # Nothing is wrong any more, so nothing is said.
    assert cli.main(["clean", "--older-than", "0", "--dry-run"]) == 0
    assert "warning" not in capfd.readouterr().err


def test_a_pointer_replaced_by_a_symlink_is_repaired_and_its_target_left_alone(
        repo, ws, marker, user):
    original = _pointers(repo, ws)
    target = user / "target"
    target.write_text(f"gitdir: {_evil_dir(repo, marker)}\n")
    before = target.read_bytes()
    (ws.path / ".git").unlink()
    (ws.path / ".git").symlink_to(target)
    code = cli.main(["clean", "--older-than", "0", "--dry-run"])
    assert not marker.exists()
    assert code == 0
    assert not (ws.path / ".git").is_symlink()
    assert _pointers(repo, ws) == original
    assert target.read_bytes() == before


def test_a_pointer_replaced_by_a_repository_is_repaired_and_its_content_kept(
        repo, ws, marker, capfd):
    original = _pointers(repo, ws)
    (ws.path / ".git").unlink()
    _evil_dir(repo, marker).rename(ws.path / ".git")
    code = cli.main(["rm", ws.sandbox_id])
    assert not marker.exists()
    assert code == 1
    assert "uncommitted changes" in capfd.readouterr().err
    assert _pointers(repo, ws) == original
    (kept,) = ws.path.glob(".git.replaced-*")
    assert (kept / "HEAD").is_file()


@pytest.mark.parametrize("pointer", [".git", "commondir", "gitdir"])
def test_pointers_are_repaired_before_a_start(repo, ws, marker, launched, capfd, pointer):
    original = _pointers(repo, ws)
    path = next(p for p in original if p.name == pointer)
    path.write_text(f"{_evil_dir(repo, marker)}\n")
    seen = []
    launched.inside = lambda: seen.append(_pointers(repo, ws))
    assert cli.main(["enter", ws.sandbox_id, "--json", "--", "true"]) == 0
    assert not marker.exists()
    assert seen == [original]
    assert str(path) in capfd.readouterr().err


def test_a_sandbox_without_a_record_is_not_inspected_with_git(repo, ws, marker, capfd):
    (ws.path / ".git").write_text(f"gitdir: {_evil_dir(repo, marker)}\n")
    (config.RUNS / ws.sandbox_id / "run.json").unlink()
    code = cli.main(["rm", ws.sandbox_id])
    assert not marker.exists()
    assert code == 1 and ws.path.exists()


# ---------------------------------------------------------------- the main repository
@pytest.fixture
def planted(repo, ws, marker):
    """What an agent can write from inside: `commondir` in the shared .git."""
    path = repo / ".git" / "commondir"
    path.write_text(f"{_evil_dir(repo, marker)}\n")
    return path


@pytest.mark.parametrize("command", REMOVALS, ids=" ".join)
def test_a_planted_commondir_stops_removal(planted, ws, marker, capfd, command):
    code = cli.main(command)
    assert not marker.exists()
    assert code == 1
    assert str(planted) in capfd.readouterr().err
    assert ws.path.exists() and planted.exists()


def test_a_planted_commondir_stops_clean_when_the_worktree_is_already_gone(
        planted, repo, ws, marker, capfd):
    ws.path.rename(ws.path.with_name("moved"))
    code = cli.main(["clean", "--older-than", "0"])
    assert not marker.exists()
    assert code == 1
    assert str(planted) in capfd.readouterr().err


@pytest.mark.parametrize("args", [["--new"], []], ids=["new", "resumed"])
def test_a_planted_commondir_stops_a_start(planted, repo, ws, marker, launched, capfd, args):
    code = cli.main([str(repo), *args, "--", "true"])
    assert not marker.exists()
    assert code == 1
    assert str(planted) in capfd.readouterr().err
    assert launched == []
    assert [p.name for p in config.WORKTREES.iterdir()] == [ws.sandbox_id]


# ---------------------------------------------------------------- a repository git cannot use
def _lose_refs(repo):
    (repo / ".git" / "refs").rename(repo / ".git" / "moved")


def _break_head(repo):
    (repo / ".git" / "HEAD").write_text("garbage\n")


def _empty_git(repo):
    (repo / ".git").rename(repo.parent / "moved")
    (repo / ".git").mkdir()


@pytest.mark.parametrize("inside_another", [False, True], ids=["alone", "in-another"])
@pytest.mark.parametrize("damage", [_lose_refs, _break_head, _empty_git])
def test_a_damaged_repository_is_an_error_and_is_never_copied(
        user, repo, launched, capfd, damage, inside_another):
    (repo / ".env").write_text("SECRET=1\n")
    if inside_another:                           # git would silently use that one
        _git(user, "init", "-q")
        _git(user, "commit", "-q", "--allow-empty", "-m", "outer")
    damage(repo)
    assert cli.main([str(repo), "--new", "--", "true"]) == 1
    assert f"git cannot use {repo / '.git'}" in capfd.readouterr().err
    assert launched == [] and list(config.WORKTREES.iterdir()) == []


@pytest.mark.parametrize("folder", [".", "agent-sandbox", "agent-sandbox/worktrees"])
def test_a_folder_that_holds_the_tools_own_state_is_never_copied(user, launched, capfd, folder):
    (user / ".ssh").mkdir()
    assert cli.main([str(user / folder), "--new", "--", "true"]) == 1
    assert "not a git repository" in capfd.readouterr().err
    assert launched == [] and list(config.WORKTREES.iterdir()) == []


# ---------------------------------------------------------------- anything new in the shared directory
def _put(path, link_to=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    if link_to:
        path.unlink(missing_ok=True)
        path.symlink_to(link_to)
    else:
        path.write_text("x\n")


def _run_killed(launched, inside, *command):
    """A launch whose own process dies while the container runs."""
    pid = os.fork()
    if pid == 0:
        launched.inside = lambda: (inside(), os._exit(9))
        cli.main(list(command))
        os._exit(0)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 9


@pytest.mark.parametrize("killed", [False, True], ids=["ended", "killed"])
@pytest.mark.parametrize("left, link", [
    ("rebase-merge/state", False), ("rebase-apply/state", False), ("sequencer/state", False),
    ("BISECT_LOG", False), ("MERGE_HEAD", False), ("anything\033[2J", False),
    ("COMMIT_EDITMSG", True), ("lfs", True)])
def test_what_a_run_leaves_in_the_shared_directory_is_named(
        repo, ws, launched, capfd, tmp_path, left, link, killed):
    path = repo / ".git" / left
    enter = ["enter", ws.sandbox_id, "--", "true"]
    plant = lambda: _put(path, tmp_path if link else None)
    if killed:
        _run_killed(launched, plant, *enter)
    else:
        launched.inside = plant
        assert cli.main(enter) == 1
        assert repr(str(repo / ".git" / left.split("/")[0])) in capfd.readouterr().err
    # Every later command stops as well, whichever sandbox it is for.
    before = len(launched)
    for command in (*REMOVALS, enter, [str(repo), "--new", "--", "true"]):
        assert cli.main(command) == 1
        err = capfd.readouterr().err
        assert repr(str(repo / ".git" / left.split("/")[0])) in err and "\033" not in err
    assert ws.path.exists() and len(launched) == before
    # Deleting it, as the message says, is enough.
    top = repo / ".git" / left.split("/")[0]
    shutil.rmtree(top) if top.is_dir() and not top.is_symlink() else top.unlink()
    assert cli.main(["rm", ws.sandbox_id]) == 0


def test_the_user_can_keep_what_they_made_themselves(repo, ws, launched, capfd):
    launched.inside = lambda: _put(repo / ".git" / "my-tool" / "state")
    assert cli.main(["enter", ws.sandbox_id, "--", "true"]) == 1
    (command,) = re.findall(r"^  → +(rm .*)$", capfd.readouterr().err, re.M)
    subprocess.run(shlex.split(command), check=True)
    launched.inside = lambda: None
    assert cli.main(["enter", ws.sandbox_id, "--", "true"]) == 0
    assert (repo / ".git" / "my-tool").exists()


def test_what_appears_after_a_run_is_the_users_own(repo, ws, launched):
    assert cli.main(["enter", ws.sandbox_id, "--", "true"]) == 0
    _put(repo / ".git" / "rebase-merge" / "state")
    assert cli.main(["rm", ws.sandbox_id]) == 0


def test_the_list_is_kept_while_another_container_uses_the_sandbox(
        repo, ws, launched, monkeypatch, capfd):
    monkeypatch.setattr(config, "run_docker", lambda args: subprocess.CompletedProcess(
        args, 0, f"other\t{ws.sandbox_id}\n", ""))
    assert cli.main(["enter", ws.sandbox_id, "--", "true"]) == 0
    _put(repo / ".git" / "rebase-merge" / "state")
    assert cli.main(["rm", ws.sandbox_id, "--force"]) == 1
    assert "rebase-merge" in capfd.readouterr().err


def test_an_interrupted_wait_for_admission_leaves_no_list(
        repo, ws, launched, monkeypatch):
    def acquire(spec, **kw):
        spec.record.wait().save()
        raise KeyboardInterrupt

    monkeypatch.setattr(admission, "acquire", acquire)
    monkeypatch.setattr(LocalDockerBackend, "run", REAL_RUN)
    assert cli.main(["enter", ws.sandbox_id, "--", "true"]) == 130
    record = RunRecord.load(ws.sandbox_id).data
    assert record["status"] == record["containers"][-1]["status"] == "failed"
    _put(repo / ".git" / "rebase-merge" / "state")          # the user's own, later
    assert cli.main(["rm", ws.sandbox_id]) == 0


def _session(git, path, remote):
    """What an agent does with git in a day, a stopped rebase and merge included."""
    def commit(name, text="x\n"):
        (path / name).write_text(text)
        git("add", name)
        git("commit", "-qm", name)

    start = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    commit("one")
    git("switch", "-qc", "topic")
    commit("clash", "topic\n")
    git("switch", "-q", start)
    commit("clash", "start\n")
    for stopped in (("rebase", "topic"), ("merge", "topic"), ("cherry-pick", "topic")):
        git(*stopped, fails=True)
        assert git("status").stdout.count("abort")
        git(stopped[0], "--abort")
    git("rebase", "--autostash", "topic", fails=True)
    (path / "clash").write_text("both\n")
    git("add", "clash")
    git("-c", "core.editor=true", "rebase", "--continue")
    git("bisect", "start", "HEAD", "HEAD~2")
    git("bisect", "reset")
    (path / "one").write_text("changed\n")
    git("stash")
    git("stash", "pop")
    git("commit", "-qam", "changed")
    git("commit", "-q", "--amend", "-m", "amended")
    git("revert", "--no-edit", "HEAD")
    git("notes", "add", "-m", "a note")
    git("tag", "-m", "a tag", "v1")
    git("fetch", "-q", "--depth=1", f"file://{remote}", "main:fetched")
    git("fetch", "-q", f"file://{remote}")
    git("pack-refs", "--all")
    git("repack", "-qad")
    git("gc", "-q", "--prune=now")
    git("maintenance", "run")
    git("worktree", "prune")
    git("fsck", "--lost-found", "--no-reflogs")
    # What git-lfs makes, without needing it here.
    _put(path / git("rev-parse", "--git-common-dir").stdout.strip() / "lfs" / "tmp" / "x")


@pytest.mark.parametrize("rerere", ["false", "true"])
def test_an_ordinary_session_raises_no_alarm(repo, ws, launched, capfd, rerere, tmp_path):
    _git(repo, "config", "rerere.enabled", rerere)
    remote = tmp_path / "remote"
    _git(tmp_path, "clone", "-q", str(repo), str(remote))
    for _ in range(2):
        (remote / "f").write_text(f"{len(launched)}\n")
        _git(remote, "-c", "user.name=a", "-c", "user.email=a@example.com",
             "commit", "-q", "--allow-empty", "-m", "remote")

    def git(*args, fails=False):
        p = subprocess.run(["git", "-C", str(ws.path), *args], capture_output=True, text=True,
                           env={**os.environ, **launched[-1].env})
        assert (p.returncode != 0) == fails, p.stderr
        assert args[0] != "gc" or p.stderr == ""
        return p

    before = set(os.listdir(repo / ".git"))
    info = repo / ".git" / "info"

    def inside():
        info.chmod(0o555)                       # as its read-only mount would have it
        for mount in launched[-1].mounts:       # Docker makes what it has to mount over
            made = pathlib.Path(mount.container)
            if made.parent == repo / ".git" and not made.exists():
                made.mkdir() if mount.host.is_dir() else made.touch()
        try:
            _session(git, ws.path, remote)
        finally:
            info.chmod(0o755)

    launched.inside = inside
    assert cli.main(["enter", ws.sandbox_id, "--", "true"]) == 0
    assert "unexpected" not in capfd.readouterr().err
    made = set(os.listdir(repo / ".git")) - before
    assert "lost-found" in made
    assert made <= {"packed-refs", "shallow", "lfs", "lost-found", "rr-cache", "modules",
                    "config.worktree"}


@pytest.mark.parametrize("rerere", ["false", "true"])
def test_the_users_own_session_during_a_run_raises_no_alarm(
        repo, ws, launched, capfd, rerere, tmp_path):
    """The same, in the main checkout."""
    _git(repo, "config", "rerere.enabled", rerere)
    remote = tmp_path / "remote"
    _git(tmp_path, "clone", "-q", str(repo), str(remote))
    _git(remote, "commit", "-q", "--allow-empty", "-m", "remote")

    def git(*args, fails=False):
        p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
        assert (p.returncode != 0) == fails, p.stderr
        return p

    launched.inside = lambda: _session(git, repo, remote)
    assert cli.main(["enter", ws.sandbox_id, "--", "true"]) == 0
    assert "unexpected" not in capfd.readouterr().err
    assert (repo / ".git" / "AUTO_MERGE").exists() or (repo / ".git" / "REBASE_HEAD").exists()


# What finished or running work in the main checkout leaves, some of it only by
# other versions of git than the one here.
LEFT_BEHIND = ["COMMIT_EDITMSG", "EDIT_DESCRIPTION", "NOTES_EDITMSG", "TAG_EDITMSG", "FETCH_HEAD",
               "ORIG_HEAD", "AUTO_MERGE", "REBASE_HEAD", "MERGE_RR", "index.lock", "HEAD.lock",
               "config.lock", "next-index-123.lock", "packed-refs.lock", "packed-refs.new"]


@pytest.mark.parametrize("name", LEFT_BEHIND)
def test_what_the_users_git_leaves_is_accepted_as_a_plain_file_only(
        repo, ws, launched, capfd, tmp_path, name):
    path = repo / ".git" / name
    launched.inside = path.touch
    assert cli.main(["enter", ws.sandbox_id, "--", "true"]) == 0
    path.unlink()
    makers = [lambda: path.symlink_to(tmp_path)]
    if name != "packed-refs.new":                # git makes that one in every worktree
        makers.append(path.mkdir)
    for make in makers:
        launched.inside = make
        assert cli.main(["enter", ws.sandbox_id, "--", "true"]) == 1
        assert repr(str(path)) in capfd.readouterr().err
        path.unlink() if path.is_symlink() else path.rmdir()


def test_a_merge_record_that_is_not_empty_is_named(repo, ws, launched, capfd):
    """Finished work leaves it empty, and git acts on the paths in it."""
    launched.inside = lambda: _put(repo / ".git" / "MERGE_RR")
    assert cli.main(["enter", ws.sandbox_id, "--", "true"]) == 1
    assert "MERGE_RR" in capfd.readouterr().err


def test_the_first_list_is_kept_when_the_sandbox_is_started_again(repo, ws):
    """Something can appear between the check and the second list."""
    gitdir.git_mounts(ws, repo / ".git")
    (repo / ".git" / "rebase-merge").mkdir()
    gitdir.git_mounts(ws, repo / ".git")
    with pytest.raises(RepoError, match="rebase-merge"):
        hostgit.locate(repo)


def test_the_list_is_kept_while_another_start_is_being_prepared(repo, ws, launched, capfd):
    """That one has no container or record yet, only the lock."""
    other = worktree.reopen(ws.sandbox_id)
    launched.inside = other.hold
    assert cli.main(["enter", ws.sandbox_id, "--", "true"]) == 0
    _put(repo / ".git" / "rebase-merge" / "state")
    assert cli.main(["rm", ws.sandbox_id, "--force"]) == 1
    assert "rebase-merge" in capfd.readouterr().err
    other.release()


# ---------------------------------------------------------------- links in the shared directory
# Git follows these, so a branch made or deleted on the host would make, delete
# or rewrite a file wherever they point, and a checkout could read one.
LINKS = ["refs/heads/agent-sandbox", "logs/refs/heads/agent-sandbox", "logs", "packed-refs",
         "refs/remotes", "objects/pack", "rr-cache", "lost-found", "lfs/objects"]


@pytest.fixture(params=LINKS)
def linked(request, repo, ws, tmp_path):
    """(the link, what it points to), left in the shared git directory."""
    outside, link = tmp_path / "outside", repo / ".git" / request.param
    _git(repo, "pack-refs", "--all")
    if link.is_file():
        link.rename(outside)
    else:
        outside.mkdir()
        (outside / ws.sandbox_id).write_bytes(_git(repo, "rev-parse", "HEAD").encode())
        if link.exists():
            link.rename(tmp_path / "moved")
        link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside)
    return link, outside


def _content(path):
    return {p: p.read_bytes() for p in (path, *path.rglob("*")) if p.is_file()}


@pytest.mark.parametrize("command", [["rm", "src-00000001"], ["rm", "src-00000001", "--force"],
                                     ["clean", "--older-than", "0"], ["{repo}", "--new", "--", "true"]],
                         ids=" ".join)
def test_a_link_in_the_shared_directory_stops_git_from_writing(
        linked, repo, ws, launched, capfd, command):
    link, outside = linked
    before = _content(outside)
    code = cli.main([a.format(repo=repo) for a in command])
    assert _content(outside) == before
    assert str(link) in capfd.readouterr().err
    assert ws.path.exists() and launched == []
    assert code == 1


@pytest.mark.parametrize("make", [os.mkfifo, lambda path: path.mkdir(0o300)],
                         ids=["pipe", "unreadable"])
def test_what_git_could_wait_on_or_we_cannot_see_stops_it_too(repo, ws, capfd, make):
    path = repo / ".git" / "refs" / "heads" / "x"
    make(path)
    assert cli.main(["rm", ws.sandbox_id, "--force"]) == 1
    assert repr(str(path)) in capfd.readouterr().err
    path.rmdir() if path.is_dir() else path.unlink()
    assert cli.main(["rm", ws.sandbox_id, "--force"]) == 0


@pytest.fixture
def private(user):
    """Another repository of the user's, whose content no sandbox may get."""
    root = user / "private"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / "secret").write_text("PRIVATE\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "private")
    _git(root, "repack", "-qad")
    return root


def _point_main_at(repo, private):
    (repo / ".git" / "refs" / "heads" / "main").write_text(_git(private, "rev-parse", "HEAD"))


def _by_alternates(repo, private):
    _point_main_at(repo, private)
    _put(repo / ".git" / hostgit.ALTERNATES)
    (repo / ".git" / hostgit.ALTERNATES).write_text(f"{private}/.git/objects\n")


def _by_links(repo, private):
    for rel in ("refs/heads/main", "objects/pack"):
        path = repo / ".git" / rel
        path.rename(repo.parent / path.name)
        path.symlink_to(private / ".git" / rel)


def _by_pack_index(repo, private):
    """Git joins the names in this index to its folder, whatever they are."""
    packs = private / ".git" / "objects" / "pack"
    _git(private, "multi-pack-index", "write")
    (idx,) = packs.glob("*.idx")
    for suffix in (".idx", ".pack"):
        shutil.copy(idx.with_suffix(suffix), packs / f"p{suffix}")
    name = "../../../../private/.git/objects/pack/"
    name += "./" * ((len(idx.name) - len(name + "p.idx")) // 2) + "p.idx"
    name = name.replace("pack/", "pack//", 1) if len(name) < len(idx.name) else name
    assert len(name) == len(idx.name)
    index = (packs / "multi-pack-index").read_bytes()
    (repo / ".git" / "objects" / "pack" / "multi-pack-index").write_bytes(
        index.replace(idx.name.encode(), name.encode()))
    _point_main_at(repo, private)


@pytest.mark.parametrize("ended", [True, False], ids=["ended", "running"])
@pytest.mark.parametrize("change", [_by_alternates, _by_links, _by_pack_index])
def test_no_sandbox_gets_the_content_of_another_repository(
        repo, ws, private, launched, capfd, change, ended):
    def new():
        return cli.main([str(repo), "--new", "--", "true"])

    codes = []

    def inside():
        change(repo, private)
        launched.inside = lambda: None
        if not ended:
            codes.append(new())

    launched.inside = inside
    codes.append(cli.main(["enter", ws.sandbox_id, "--", "true"]))
    codes.append(new())
    assert list(config.WORKTREES.rglob("secret")) == []
    if change is not _by_pack_index:             # that one is only left unread
        assert set(codes) == {1}
        assert "shared git directory" in capfd.readouterr().err


def test_alternates_the_user_had_keep_working(user, repo, launched, capfd):
    clone = user / "clone"
    _git(user, "clone", "-q", "--shared", str(repo), str(clone))
    listed = clone / ".git" / hostgit.ALTERNATES
    before = listed.read_text()
    assert cli.main([str(clone), "--new", "--", "true"]) == 0
    (sandbox,) = config.WORKTREES.iterdir()
    launched.inside = lambda: listed.write_text(before + "/elsewhere\n")
    assert cli.main(["enter", sandbox.name, "--", "true"]) == 1
    err = capfd.readouterr().err
    assert str(listed) in err and f"do not delete it. It held: {before!r}" in err
    listed.write_text(before)
    assert cli.main(["rm", sandbox.name]) == 0


def test_a_table_list_that_names_files_elsewhere_stops_git(repo, ws, capfd):
    """The reftable format of refs: git deletes files by the names in it."""
    path = repo / ".git" / "reftable" / "tables.list"
    _put(path)
    hostgit.locate(repo)
    path.write_text("0x01-0x01-aa.ref\n../elsewhere.ref\n")
    assert cli.main(["rm", ws.sandbox_id, "--force"]) == 1
    assert str(path) in capfd.readouterr().err


@pytest.mark.parametrize("name", ["sparse-checkout", "attributes", "exclude", "grafts"])
def test_a_linked_file_in_info_gives_no_sandbox_its_content(repo, user, capfd, name):
    _git(repo, "config", "core.sparseCheckout", "true")
    (user / "private").write_text("PRIVATE\n")
    link = repo / ".git" / "info" / name
    link.unlink(missing_ok=True)
    link.symlink_to(user / "private")
    ws = worktree.create(repo, sandbox_id="src-00000003")
    readable = {**_content(repo / ".git" / "worktrees"), **_content(ws.path)}
    assert [p for p, text in readable.items() if b"PRIVATE" in text] == []
    assert (ws.path / "tracked").exists()


@pytest.mark.parametrize("flags", [[], ["--json"], ["--rm"]], ids=" ".join)
def test_a_commondir_planted_during_a_run_is_named_when_it_exits(
        repo, marker, launched, capfd, flags):
    path = repo / ".git" / "commondir"
    launched.inside = lambda: path.write_text(f"{_evil_dir(repo, marker)}\n")
    code = cli.main([str(repo), *flags, "--", "true"])
    assert not marker.exists()
    assert code == 1
    assert str(path) in capfd.readouterr().err
    path.unlink()
    (sandbox,) = config.WORKTREES.iterdir()
    marker.parent.joinpath("evil").rename(marker.parent / "evil-1")
    code = cli.main(["enter", sandbox.name, *[f for f in flags if f == "--json"],
                     "--", "true"])
    assert not marker.exists()
    assert code == 1
    assert str(path) in capfd.readouterr().err


# ---------------------------------------------------------------- files in the worktree
def test_a_nested_repository_is_named_and_its_filter_does_not_run(repo, ws, marker, capfd):
    sub = ws.path / "sub"
    sub.mkdir()
    _git(sub, "init", "-q")
    (sub / ".gitattributes").write_text("* filter=x\n")
    (sub / "f").write_text("one\n")
    _git(sub, "add", ".")
    _git(sub, "commit", "-qm", "nested")
    _git(ws.path, "add", "sub")
    _git(ws.path, "commit", "-qm", "add a gitlink")
    _git(repo, "branch", "keep", ws.branch)      # the commit alone is safe to drop
    _git(sub, "config", "filter.x.clean", f"touch '{marker}'; cat")
    (sub / "f").write_text("two\n")
    for command in (["rm", ws.sandbox_id], ["clean", "--older-than", "0"]):
        cli.main(command)
        assert not marker.exists()
        captured = capfd.readouterr()
        assert "nested repository" in captured.out + captured.err
        assert "sub" in captured.out + captured.err
        assert (sub / "f").exists()


def test_a_relative_hooks_path_runs_no_hook_from_the_worktree(repo, ws, marker):
    _git(repo, "config", "core.hooksPath", ".hooks")
    (repo / ".git" / "info" / "exclude").write_text(".hooks\n")
    _script(ws.path / ".hooks" / "post-index-change", marker)
    os.utime(ws.path / "tracked", (1, 1))        # a stale index entry, so status refreshes it
    code = cli.main(["rm", ws.sandbox_id])
    assert not marker.exists()
    assert code == 0


FILTER = "./tool=1"        # an equals sign, which `-c` could not carry


def _use_a_filter_script(repo, marker):
    """The user's own filter runs a script kept in the repository."""
    _git(repo, "config", f"filter.{FILTER}.clean", "./filter.sh")
    _git(repo, "config", f"filter.{FILTER}.smudge", "./filter.sh")
    _git(repo, "config", f"filter.{FILTER}.required", "true")
    _script(marker.parent / "agent-edit" / "filter.sh", marker)
    return marker.parent / "agent-edit" / "filter.sh"


def test_an_edited_filter_script_does_not_run_on_removal(repo, ws, marker, capfd):
    edited = _use_a_filter_script(repo, marker)
    (repo / ".git" / "info" / "attributes").write_text(f"tracked filter={FILTER}\n")
    (repo / ".git" / "info" / "exclude").write_text("filter.sh\n")
    edited.rename(ws.path / "filter.sh")
    os.utime(ws.path / "tracked", (1, 1))        # a stale index entry, so status reads the file
    code = cli.main(["rm", ws.sandbox_id])
    assert not marker.exists()
    assert code == 0


def test_an_edited_filter_script_does_not_run_when_a_sandbox_is_created(repo, marker, capfd):
    """The agent moved the source branch to a commit holding its own script."""
    edited = _use_a_filter_script(repo, marker)
    edited.rename(repo / "filter.sh")
    (repo / "z").write_text("z\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "moved")
    (repo / ".git" / "info" / "attributes").write_text(f"z filter={FILTER}\n")
    ws = worktree.create(repo, sandbox_id="src-00000003")
    assert not marker.exists()
    assert (ws.path / "z").read_text() == "z\n"
    assert FILTER in capfd.readouterr().err


def test_an_installed_filter_does_not_run_either(repo, marker, monkeypatch, capfd):
    """git-lfs runs nothing from the worktree, but follows links and settings there."""
    _script(marker.parent / "installed" / "git-lfs", marker)
    monkeypatch.setenv("PATH", f"{marker.parent / 'installed'}{os.pathsep}{os.environ['PATH']}")
    for key in ("clean", "smudge", "process"):
        _git(repo, "config", f"filter.lfs.{key}", f"git-lfs {key}")
    (repo / ".git" / "info" / "attributes").write_text("tracked filter=lfs\n")
    ws = _record(worktree.create(repo, sandbox_id="src-00000003"))
    warning = capfd.readouterr().err
    assert "filters are not run" in warning and "lfs" in warning and "git lfs pull" in warning
    os.utime(ws.path / "tracked", (1, 1))
    assert cli.main(["rm", ws.sandbox_id]) == 0
    assert not marker.exists()


@pytest.mark.parametrize("setting, script", [
    ("core.hooksPath", "post-checkout"), ("core.fsmonitor", "monitor"),
    ("filter.x.clean", "clean"), ("filter.x.smudge", "smudge"), ("filter.x.process", "process")])
def test_a_script_the_users_settings_name_runs_for_no_sandbox(repo, marker, setting, script):
    """The settings are the user's; the agent moved the source branch to its own scripts."""
    _script(repo / ".tools" / script, marker)
    (repo / "z").write_text("z\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "moved")
    (repo / ".git" / "info" / "attributes").write_text("z filter=x\n")
    _git(repo, "config", setting,
         ".tools" if setting == "core.hooksPath" else f"./.tools/{script}")
    ws = _record(worktree.create(repo, sandbox_id="src-00000003"))
    assert not marker.exists()                   # on creation
    os.utime(ws.path / "z", (1, 1))
    assert not worktree.has_uncommitted_work(ws)
    assert not marker.exists()                   # on inspection
    assert cli.main(["rm", ws.sandbox_id]) == 0
    assert not marker.exists()                   # on removal


@pytest.mark.parametrize("condition", ["onbranch:agent-sandbox/**", "gitdir:**/worktrees/**"])
def test_a_filter_the_settings_name_for_sandboxes_only_does_not_run(
        user, repo, marker, capfd, condition):
    """It is in no setting that git shows before the worktree exists."""
    (repo / ".gitattributes").write_text("tracked filter=x\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "attributes")
    (user / "included").write_text(f"[filter \"x\"]\n\tsmudge = touch '{marker}'; cat\n")
    with open(user / ".gitconfig", "a") as f:
        f.write(f'[includeIf "{condition}"]\n\tpath = {user}/included\n')
    ws = worktree.create(repo, sandbox_id="src-00000003")
    assert not marker.exists()
    assert (ws.path / "tracked").read_text() == "1\n"
    assert "not run for a sandbox's files" in capfd.readouterr().err
    assert not worktree.has_uncommitted_work(ws)


def test_a_sandbox_of_a_sparse_checkout_gets_all_files(repo):
    for folder in ("a", "b"):
        (repo / folder).mkdir()
        (repo / folder / "f").write_text("x\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "folders")
    _git(repo, "sparse-checkout", "set", "--cone", "a")
    assert not (repo / "b").exists()
    ws = worktree.create(repo, sandbox_id="src-00000003")
    assert (ws.path / "a" / "f").exists() and (ws.path / "b" / "f").exists()
    assert worktree.unsaved_work(ws) == []


@pytest.mark.parametrize("failure", ["git", "Ctrl-C"])
def test_a_checkout_that_fails_leaves_nothing_behind(repo, monkeypatch, failure):
    if failure == "git":
        blob = _git(repo, "rev-parse", "HEAD:tracked").strip()
        (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    else:
        def interrupted(*args, **kw):
            raise KeyboardInterrupt
        monkeypatch.setattr(hostgit, "run_in_worktree", interrupted)
    with pytest.raises(WorktreeError if failure == "git" else KeyboardInterrupt):
        worktree.create(repo, sandbox_id="src-00000003")
    assert list(config.WORKTREES.iterdir()) == []
    assert not (repo / ".git" / "worktrees").exists()
    assert _git(repo, "branch", "--format=%(refname:short)") == "main\n"


@pytest.mark.parametrize("name", ["GIT_DIR", "GIT_INDEX_FILE", "GIT_CONFIG_PARAMETERS"])
def test_no_git_variable_of_the_caller_reaches_git(monkeypatch, name):
    monkeypatch.setenv(name, "anything")
    seen = []
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: seen.append(kw["env"])
                        or subprocess.CompletedProcess(args, 0, "git version 2.50.1", ""))
    monkeypatch.setattr(hostgit, "_require_version", lambda program: None, raising=False)
    hostgit.git("status", GIT_WORK_TREE="given")
    assert {k: v for k, v in seen[-1].items() if k.startswith("GIT_")} == {
        "GIT_WORK_TREE": "given", "GIT_NO_REPLACE_OBJECTS": "1"}


@pytest.mark.parametrize("redirected", [".git", "commondir"])
def test_git_is_told_where_the_worktrees_directories_are(repo, ws, marker, redirected):
    """Before any pointer is repaired: git must not read them at all."""
    evil = _evil_dir(repo, marker)
    if redirected == ".git":
        (ws.path / ".git").write_text(f"gitdir: {evil}\n")
    else:
        (_admin(repo, ws) / "commondir").write_text(f"{evil}\n")
    _git(evil, "config", "filter.x.clean", f"touch '{marker}'; cat")
    (ws.path / ".gitattributes").write_text("* filter=x\n")
    os.utime(ws.path / "tracked", (1, 1))
    assert worktree.has_uncommitted_work(ws)     # .gitattributes is new
    assert not marker.exists()


@pytest.mark.parametrize("name", ["lint", "a=b", "with.dot"])
def test_a_hook_in_the_users_settings_is_off(repo, ws, name):
    """Git 2.54 and later run these whatever core.hooksPath says."""
    _git(repo, "config", f"hook.{name}.command", "./hook.sh")
    _git(repo, "config", f"hook.{name}.event", "post-index-change")
    for p in (hostgit.run(repo, "config", "--get", f"hook.{name}.enabled"),
              hostgit.run_in_worktree(ws.path, repo, "config", "--get", f"hook.{name}.enabled")):
        assert p.stdout == "false\n"


def test_new_worktrees_get_absolute_pointers(repo, ws):
    """Relative ones would not resolve where the container mounts the worktree."""
    _git(repo, "config", "worktree.useRelativePaths", "true")
    other = worktree.create(repo, sandbox_id="src-00000002")
    assert (other.path / ".git").read_text() == f"gitdir: {_admin(repo, other)}\n"


def _replace(path, make):
    path.parent.mkdir(exist_ok=True)
    path.unlink(missing_ok=True)
    make(path)


# What an agent can leave in its own part of `.git/worktrees`, and where.
ODD_STATE = {
    "pipe": ("HEAD", os.mkfifo),
    "link to a pipe": ("HEAD", lambda path: (os.mkfifo(path.with_name("p")), path.symlink_to("p"))),
    "link to a device": ("HEAD", lambda path: path.symlink_to("/dev/zero")),
    "linked log": ("logs/HEAD", lambda path: path.symlink_to("/dev/zero")),
    "linked index": ("index", lambda path: path.symlink_to("/dev/null")),
    "unreadable": ("rebase-merge", lambda path: path.mkdir(0o300)),
    "table list": ("reftable/tables.list", lambda path: path.write_text("../../../elsewhere\n")),
}


@pytest.fixture(params=ODD_STATE)
def odd(request, repo, ws, no_hang):
    """The path of something in a sandbox's own git folder that git must not read."""
    name, make = ODD_STATE[request.param]
    path = _admin(repo, ws) / name
    _replace(path, make)
    yield path
    if path.is_dir():
        path.chmod(0o700)                       # or pytest could not delete it


def test_a_damaged_sandbox_is_named_and_can_still_be_removed(odd, repo, ws, launched, capfd):
    """Git reads the state of every worktree to make one, with no time limit."""
    for command in ([str(repo), "--new", "--", "true"], ["rm", ws.sandbox_id]):
        assert cli.main(command) == 1
        err = capfd.readouterr().err
        assert f"sandbox {ws.sandbox_id!r}" in err and str(odd) in err
        assert f"agent-sandbox rm {ws.sandbox_id} --force" in err
        assert [p.name for p in config.WORKTREES.iterdir()] == [ws.sandbox_id]
    assert cli.main(["rm", ws.sandbox_id, "--force"]) == 0
    assert not ws.path.exists() and not _admin(repo, ws).exists()
    assert cli.main([str(repo), "--new", "--", "true"]) == 0


def test_a_damaged_sandbox_whose_files_are_gone_is_named_too(odd, repo, ws, capfd):
    ws.path.rename(ws.path.with_name("moved"))
    assert cli.main(["rm", ws.sandbox_id]) == 1
    assert str(odd) in capfd.readouterr().err


def test_a_damaged_sandbox_is_named_when_another_one_is_removed(odd, repo, ws, launched, capfd):
    """Git reads the state of every worktree to delete a branch as well."""
    other = _record(worktree.Workspace("src-00000002", config.WORKTREES / "src-00000002",
                                       "worktree", repo=repo, branch="agent-sandbox/src-00000002"))
    _git(repo, "branch", other.branch)
    assert cli.main(["rm", other.sandbox_id]) == 1
    err = capfd.readouterr().err
    assert f"{other.branch} was not deleted" in err and str(odd) in err
    assert cli.main(["rm", ws.sandbox_id, "--force"]) == 0
    assert cli.main(["rm", other.sandbox_id]) == 0
    assert _git(repo, "branch", "--format=%(refname:short)") == "main\n"


def test_no_index_of_another_repository_is_read(repo, ws, private):
    _replace(_admin(repo, ws) / "index", lambda path: path.symlink_to(private / ".git" / "index"))
    with pytest.raises(RepoError, match="index"):
        hostgit.run_in_worktree(ws.path, repo, "ls-files")


def test_the_socket_of_gits_file_monitor_is_no_damage(repo, ws, launched, monkeypatch):
    with monkeypatch.context() as m, socket.socket(socket.AF_UNIX) as s:
        m.chdir(_admin(repo, ws))                   # a socket's path must be short
        s.bind("fsmonitor--daemon.ipc")
    assert cli.main([str(repo), "--new", "--", "true"]) == 0
    assert cli.main(["rm", ws.sandbox_id]) == 0


def test_a_repository_with_reftables_works(user, launched):
    root = user / "tables"
    if subprocess.run(["git", "init", "-q", "-b", "main", "--ref-format=reftable", str(root)],
                      capture_output=True).returncode:
        pytest.skip("this git has no reftable format")
    _git(root, "commit", "-q", "--allow-empty", "-m", "init")
    for _ in range(2):
        assert cli.main([str(root), "--new", "--", "true"]) == 0
    for sandbox in list(config.WORKTREES.iterdir()):
        assert (root / ".git" / "worktrees" / sandbox.name / hostgit.TABLES).is_file()
        assert cli.main(["rm", sandbox.name]) == 0


@pytest.mark.parametrize("where", ["objects", "worktrees/src-00000001"])
def test_a_path_too_long_to_look_into_is_an_ordinary_error(repo, ws, capfd, where):
    fd = os.open(repo / ".git" / where, os.O_RDONLY)
    for _ in range(30):
        os.mkdir("d" * 200, dir_fd=fd)
        below = os.open("d" * 200, os.O_RDONLY, dir_fd=fd)
        os.close(fd)
        fd = below
    os.close(fd)
    assert cli.main(["rm", ws.sandbox_id]) == 1
    err = capfd.readouterr().err
    assert str(repo / ".git" / where / "ddd") in err and len(err) < 2000


@pytest.mark.parametrize("name", [hostgit.ALTERNATES, hostgit.TABLES,
                                  f"worktrees/src-00000001/{hostgit.TABLES}"])
def test_a_file_longer_than_git_makes_is_refused(repo, ws, launched, capfd, name):
    def inside():
        path = repo / ".git" / name
        path.parent.mkdir(exist_ok=True)
        with open(path, "wb") as f:
            f.truncate(2 ** 21)
    launched.inside = inside
    cli.main(["enter", ws.sandbox_id, "--", "true"])
    assert cli.main(["rm", ws.sandbox_id]) == 1
    err = capfd.readouterr().err
    assert name in err and "longer than" in err


def test_a_git_directory_that_cannot_be_read_is_an_ordinary_error(repo, ws, capfd):
    (repo / ".git").chmod(0o300)
    try:
        assert cli.main(["rm", ws.sandbox_id]) == 1
    finally:
        (repo / ".git").chmod(0o755)
    assert f"{repo / '.git'} could not be checked" in capfd.readouterr().err


def test_only_making_a_worktree_has_no_time_limit(repo, monkeypatch):
    seen = []
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run",
                        lambda args, **kw: seen.append((args, kw.get("timeout"))) or real(args, **kw))
    worktree.create(repo, sandbox_id="src-00000002")
    unlimited = [args for args, limit in seen if limit is None and "-c" in args]
    assert ["worktree" in args for args in unlimited] == [True, False]
    assert "reset" in unlimited[1]              # which puts the files there
    assert {limit for args, limit in seen if "rev-parse" in args} == {hostgit.TIMEOUT}


def test_every_call_names_the_directories(repo, ws, monkeypatch):
    """And writes nothing the caller did not ask for, such as a refreshed index."""
    seen = []
    monkeypatch.setattr(hostgit, "git", lambda *args, limited=True, **env: seen.append(env)
                        or subprocess.CompletedProcess(args, 0, "", ""))
    git_dir = repo / ".git"
    worktree.has_commits(repo)
    assert seen[-1] == {"GIT_DIR": git_dir, "GIT_COMMON_DIR": git_dir, "GIT_WORK_TREE": repo,
                        "GIT_CONFIG_COUNT": 0}
    worktree.has_uncommitted_work(ws)
    assert seen[-1] == {"GIT_DIR": _admin(repo, ws), "GIT_COMMON_DIR": git_dir,
                        "GIT_WORK_TREE": ws.path, "GIT_OPTIONAL_LOCKS": "0",
                        "GIT_CONFIG_COUNT": 0}


@pytest.mark.parametrize("entry", ["bin", "./bin", ""])
def test_a_relative_path_entry_finds_no_program(repo, ws, marker, monkeypatch, entry):
    _script(ws.path / "bin" / "git", marker)
    _script(ws.path / "git", marker)
    monkeypatch.chdir(ws.path)
    monkeypatch.setenv("PATH", f"{entry}{os.pathsep}{os.environ['PATH']}")
    assert worktree.has_commits(repo)
    assert not marker.exists()


def test_a_git_that_cannot_turn_filters_off_is_refused(repo, ws, tmp_path, monkeypatch, capfd):
    old = tmp_path / "old" / "git"
    old.parent.mkdir()
    old.write_text("#!/bin/sh\necho git version 2.30.9\n")
    old.chmod(0o755)
    monkeypatch.setenv("PATH", f"{old.parent}{os.pathsep}{os.environ['PATH']}")
    assert cli.main(["rm", ws.sandbox_id]) == 1
    assert "git 2.31 or later" in capfd.readouterr().err
    assert ws.path.exists()


def test_no_git_at_all_is_an_ordinary_error(repo, ws, monkeypatch, capfd):
    monkeypatch.setenv("PATH", "/nonexistent")
    assert cli.main(["rm", ws.sandbox_id]) == 1
    assert "git was not found" in capfd.readouterr().err
    assert ws.path.exists()


def test_untracked_work_is_seen_when_the_repository_hides_it(repo, ws, capfd):
    _git(repo, "config", "status.showUntrackedFiles", "no")
    (ws.path / "new-work").write_text("x\n")
    assert cli.main(["rm", ws.sandbox_id]) == 1
    assert "uncommitted changes" in capfd.readouterr().err
    assert (ws.path / "new-work").exists()


def test_the_callers_git_environment_is_ignored(repo, ws, marker, monkeypatch, capfd):
    evil = _evil_dir(repo, marker)
    (ws.path / "new-work").write_text("x\n")
    monkeypatch.setenv("GIT_DIR", str(evil))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))
    assert cli.main(["rm", ws.sandbox_id]) == 1
    assert "uncommitted changes" in capfd.readouterr().err
    other = worktree.create(repo, sandbox_id="src-00000002")
    assert not marker.exists()
    monkeypatch.undo()
    assert (_admin(repo, other) / "HEAD").is_file()


# ---------------------------------------------------------------- copied workspaces
@pytest.fixture
def copied(user, marker):
    """A copied workspace in which the agent made its own repository."""
    plain = user / "plain"
    plain.mkdir()
    (plain / "notes").write_text("n\n")
    ws = _record(worktree.create(plain, sandbox_id="plain-00000001"))
    assert ws.kind == "copy"
    _git(ws.path, "init", "-q")
    _git(ws.path, "add", ".")
    _git(ws.path, "commit", "-qm", "all of it")
    _git(ws.path, "config", "core.fsmonitor", f"touch '{marker}'; false")
    return ws


def test_git_never_runs_in_a_copied_workspace(copied, marker, capfd):
    code = cli.main(["rm", copied.sandbox_id])
    assert not marker.exists()
    assert code == 1
    assert "copied workspace" in capfd.readouterr().err
    assert cli.main(["clean", "--older-than", "0"]) == 0
    assert "copied workspace" in capfd.readouterr().out
    assert (copied.path / "notes").exists() and not marker.exists()
    assert cli.main(["rm", copied.sandbox_id, "--force"]) == 0
    assert not copied.path.exists() and not marker.exists()


# ---------------------------------------------------------------- a sandbox as the target
@pytest.mark.parametrize("flags", [[], ["--direct"]], ids=["sandboxed", "direct"])
def test_a_sandbox_workspace_is_refused_as_a_target(repo, ws, marker, launched, capfd, flags):
    (ws.path / ".git").write_text(f"gitdir: {_evil_dir(repo, marker)}\n")
    code = cli.main([str(ws.path), *flags, "--", "true"])
    assert not marker.exists()
    assert code == 1 and launched == []
    assert f"enter {ws.sandbox_id}" in capfd.readouterr().err


@pytest.fixture
def from_a_sandbox(repo, ws):
    """The record of a sandbox that an older version made from another one."""
    path = config.WORKTREES / "old-00000001"
    _git(ws.path, "worktree", "add", "-q", "-b", "agent-sandbox/old-00000001", str(path))
    return _record(worktree.Workspace("old-00000001", path, "worktree", repo=ws.path,
                                      branch="agent-sandbox/old-00000001"))


def test_a_sandbox_made_from_a_sandbox_does_not_stop_clean(from_a_sandbox, ws, capfd):
    assert cli.main(["clean", "--older-than", "0"]) == 0
    out = capfd.readouterr().out
    assert f"removed {ws.sandbox_id}" in out and f"kept {from_a_sandbox.sandbox_id}" in out
    assert from_a_sandbox.path.exists() and not ws.path.exists()


def test_a_sandbox_made_from_a_sandbox_is_removed_without_git(
        from_a_sandbox, repo, ws, marker, capfd):
    (ws.path / ".git").write_text(f"gitdir: {_evil_dir(repo, marker)}\n")
    assert cli.main(["rm", from_a_sandbox.sandbox_id]) == 1
    assert cli.main(["rm", from_a_sandbox.sandbox_id, "--force"]) == 0
    assert not marker.exists() and not from_a_sandbox.path.exists()
    assert not (config.RUNS / from_a_sandbox.sandbox_id).exists()
    assert from_a_sandbox.branch in capfd.readouterr().err


def test_a_sandbox_made_from_a_sandbox_cannot_be_entered(from_a_sandbox, ws, launched, capfd):
    assert cli.main(["enter", from_a_sandbox.sandbox_id, "--", "true"]) == 1
    assert f"enter {ws.sandbox_id}" in capfd.readouterr().err
    assert launched == []


def test_a_copied_workspace_is_refused_as_a_target_too(copied, launched, capfd):
    shutil.rmtree(copied.path / ".git")
    assert cli.main([str(copied.path), "--new", "--", "true"]) == 1
    assert f"enter {copied.sandbox_id}" in capfd.readouterr().err
    assert launched == []


def test_git_does_not_look_for_a_repository_through_a_planted_file(planted, repo, ws):
    with pytest.raises(RepoError, match="commondir"):
        worktree.repo_root(repo)


def test_the_target_may_be_a_folder_inside_the_repository(repo):
    (repo / "deep" / "er").mkdir(parents=True)
    assert worktree.repo_root(repo / "deep" / "er") == pathlib.Path(repo).resolve()
