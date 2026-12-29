"""hostgit: nothing an agent leaves behind runs when the tool uses git on the host.

Each test plays the agent by hand, planting a command that would create a
marker file, then drives the real command line and looks for the marker.
"""

import os
import pathlib
import subprocess

import pytest

from agent_sandbox import agent_home, cli, config, hostgit, image, plugins, worktree
from agent_sandbox.backend import SandboxResult
from agent_sandbox.docker_backend import LocalDockerBackend
from agent_sandbox.metadata import RunRecord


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


# ---------------------------------------------------------------- links in the shared directory
# Git follows these when it writes, so a branch made or deleted on the host
# would make, delete or rewrite a file wherever the agent pointed them.
LINKS = ["refs/heads/agent-sandbox", "logs/refs/heads/agent-sandbox", "logs", "packed-refs"]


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


@pytest.mark.parametrize("command, unsafe", [
    ("git-lfs clean -- %f", []), ('"/opt/bin/git-crypt" smudge', []),
    ("bin/git-lfs clean", ["x"]), ("git-lfs clean; ./tool", ["x"]), ("python tool.py", ["x"])])
def test_only_installed_filter_programs_are_kept(repo, command, unsafe):
    _git(repo, "config", "filter.x.clean", command)
    assert hostgit.unsafe_filters(repo) == unsafe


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


def test_the_target_may_be_a_folder_inside_the_repository(repo):
    (repo / "deep" / "er").mkdir(parents=True)
    assert worktree.repo_root(repo / "deep" / "er") == pathlib.Path(repo).resolve()
