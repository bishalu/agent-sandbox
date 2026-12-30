"""`run` and `enter` are one launch: what a start gives the container, prints
and records, a resume does too. Docker and `gh` are the stand-ins of `launch`."""

import json
import os
import stat
import subprocess
import sys

import pytest

from agent_sandbox import cli, config, hostgit, image, worktree

ensure_image = image.ensure             # the `launch` fixture replaces it


@pytest.fixture
def repo(launch):
    root = config.HOME / "src"
    for args in (["init", "-q"], ["config", "user.email", "t@example.com"],
                 ["config", "user.name", "Tester"], ["commit", "-q", "--allow-empty", "-m", "init"]):
        subprocess.run(["git", "-C", str(root), *args], check=True)
    return root


@pytest.fixture(params=["run", "enter"])
def start(request, launch, repo, capfd):
    """Launch with these flags: in a new sandbox, or in one that exists. Only
    this launch is left in `capfd`."""
    def start(*flags):
        target = ["run", str(repo), "--new"]
        if request.param == "enter":
            launch(*target, "--", "true")
            target = ["enter", record()["sandbox_id"]]
            capfd.readouterr()
        return launch(*target, *flags, "--", "true")
    return start


def record():
    (path,) = config.RUNS.glob("*/run.json")
    return json.loads(path.read_text())


def test_run_and_enter_are_the_same_launch(launch, repo, capfd, monkeypatch):
    # Making a sandbox warns about the filters this machine has, such as git-lfs.
    monkeypatch.setattr(hostgit, "filters", lambda root: [])
    (repo / ".gitignore").write_text(".env\n")
    (repo / ".env").write_text("A=1\n")
    config.CONFIG_FILE.write_text(json.dumps(
        {"worktree_seed": [".env"], "container_env": {"TOOLS_HOME": "/opt/tools"}}))
    flags = ["--with-github-auth", "--memory", "2g", "--network", "none", "--read-only-root",
             "--mode", "fast", "--tag", "unit=a", "--", "make", "test"]

    def outcome(*target):
        capfd.readouterr()
        argv, _ = launch(*target, *flags)
        name = argv.index("--name") + 1
        assert argv[name].startswith("agent-sandbox-src-")
        kept = {k: v for k, v in record().items()
                if k not in ("containers", "started_at", "finished_at")}
        return argv[:name] + argv[name + 1:], capfd.readouterr().err, kept

    first = outcome("run", str(repo), "--new")
    assert record()["command"] == ["make", "test"]
    # A launch in between, so that nothing below is only left over from the first.
    launch("enter", record()["sandbox_id"], "--experimental-gvisor", "--", "true")
    assert (record()["command"], record()["runtime"]) == (["true"], "runsc")
    assert outcome("enter", record()["sandbox_id"]) == first


def test_the_credentials_passed_are_printed_without_their_values(start, launch, capfd):
    start("--with-github-auth")
    printed = capfd.readouterr()
    assert "credentials: GH_TOKEN / GITHUB_TOKEN" in printed.err
    assert launch.github_token not in printed.out + printed.err


def test_a_configured_variable_reaches_the_container(start, capfd):
    config.CONFIG_FILE.write_text(json.dumps({"container_env": {"TOOLS_HOME": "/opt/a=b c"}}))
    argv, inside = start()
    assert inside["TOOLS_HOME"] == "/opt/a=b c"
    assert "TOOLS_HOME=/opt/a=b c" in argv
    printed = capfd.readouterr().err
    assert "environment: TOOLS_HOME" in printed
    assert "/opt/a=b c" not in printed + json.dumps(record())


@pytest.mark.parametrize("value", ["A=1", {"A": 1}, {"A=B": "1"}, {"": "1"}])
def test_a_bad_variable_setting_stops_a_run_before_anything_exists(launch, repo, value, capfd):
    config.CONFIG_FILE.write_text(json.dumps({"container_env": value}))
    assert cli.main(["run", str(repo), "--", "true"]) == 1
    assert "container_env" in capfd.readouterr().err
    assert list(config.WORKTREES.iterdir()) == []


def test_the_note_of_the_shared_git_directory_ends_with_the_run(start, repo):
    start()
    assert not list(config.RUNS.glob(f"*/{hostgit.ENTRIES}"))


def test_rm_removes_the_workspace_after_a_clean_exit(start):
    start("--rm")
    assert list(config.WORKTREES.iterdir()) == []


def test_entering_a_direct_sandbox_takes_the_checkouts_lock(launch, repo, capfd):
    launch("run", str(repo), "--direct", "--", "true")
    enter = ["enter", record()["sandbox_id"], "--", "true"]
    lock = worktree.DirectLock(repo).path
    lock.write_text(f"{os.getppid()} someone else\n")
    assert cli.main(enter) == 1
    assert str(lock) in capfd.readouterr().err
    assert len(record()["containers"]) == 1
    lock.unlink()
    launch(*enter)
    assert not lock.exists()


@pytest.fixture
def terminal(monkeypatch):
    """Makes these standard streams terminals, and the others not."""
    def terminal(*names):
        for name in ("stdin", "stdout", "stderr"):
            monkeypatch.setattr(getattr(sys, name), "isatty", lambda on=name in names: on)
    return terminal


@pytest.mark.parametrize("command", [["claude"], ["claude", "--resume"]])
def test_a_command_run_from_a_terminal_gets_it(launch, repo, terminal, command):
    terminal("stdin", "stdout", "stderr")
    for target in (["run", str(repo), "--new"], None):
        argv, _ = launch(*(target or ["enter", record()["sandbox_id"]]), "--", *command)
        assert argv[argv.index("agent-sandbox:base") - 1:] == ["-it", "agent-sandbox:base", *command]


@pytest.mark.parametrize("terminals, flags", [
    (("stdin", "stdout", "stderr"), ["--json"]),
    (("stdout", "stderr"), []), (("stdin", "stderr"), []), (("stdin", "stdout"), []), ((), []),
])
def test_a_piped_or_json_command_has_no_terminal_and_is_logged(launch, repo, terminal,
                                                               terminals, flags):
    terminal(*terminals)
    argv, _ = launch(str(repo), *flags, "--", "claude")
    assert not {"-i", "-t", "-it"} & set(argv)
    assert os.path.exists(record()["logs"]["stdout"])


@pytest.mark.parametrize("flags, says", [
    (["--network", "restricted"], "restricted"), (["--image", "my/missing:1"], "my/missing:1")])
def test_a_bad_network_or_image_stops_a_run_before_anything_exists(
        launch, repo, monkeypatch, flags, says, capfd):
    monkeypatch.setattr(image, "ensure", ensure_image)
    monkeypatch.setattr(image, "exists", lambda image=None: False)
    assert cli.main([str(repo), *flags, "--", "true"]) == 1
    assert says in capfd.readouterr().err
    assert list(config.WORKTREES.iterdir()) == list(config.RUNS.glob("*/run.json")) == []
    branches = subprocess.run(["git", "-C", str(repo), "branch", "--list", "agent-sandbox/*"],
                              capture_output=True, text=True, check=True).stdout
    assert branches == ""


def test_the_folder_with_the_logs_is_private(launch, repo):
    old = os.umask(0o022)
    try:
        launch(str(repo), "--", "true")
        folder = config.RUNS / record()["sandbox_id"]
        assert (folder / "stdout.log").exists()
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
        folder.chmod(0o755)                 # as an earlier version left it
        launch(str(repo), "--", "true")
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    finally:
        os.umask(old)


@pytest.mark.parametrize("command", [
    ["build"], ["clean", "--docker"], ["clean", "--docker", "--dry-run"], ["admission", "show"]])
def test_a_command_that_needs_docker_says_how_to_get_it(launch, command, capfd):
    (config.ROOT / "bin" / "docker").unlink()
    assert cli.main(command) == 1
    err = capfd.readouterr().err
    assert "no docker program" in err and "Install rootless Docker" in err
