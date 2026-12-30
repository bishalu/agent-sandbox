"""The container command: what a run may do and see. The default command is
compared whole, so an added flag fails as surely as a missing one."""

import json
import os
import pathlib
import subprocess
import sys

import pytest

from agent_sandbox import (
    admission,
    agent_home,
    cli,
    config,
    credentials,
    docker_backend,
    image,
    mounts,
    plugins,
    resources,
    worktree,
)
from agent_sandbox.backend import SandboxResult, SandboxSpec
from agent_sandbox.docker_backend import LocalDockerBackend
from agent_sandbox.errors import DockerUnavailable, NotImplementedYet, RootfulDockerRefused

REPO = pathlib.Path(__file__).resolve().parent.parent


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)


@pytest.fixture
def user(tmp_path, monkeypatch, clean_env):
    """A fake user home: a repository, a Claude login, an SSH key, a Docker
    socket path, and the tool's own state in ~/agent-sandbox."""
    home = tmp_path / "user"
    root = home / "agent-sandbox"
    for name, path in (("HOME", home), ("ROOT", root), ("WORKTREES", root / "worktrees"),
                       ("RUNS", root / "runs"), ("LOGS", root / "logs"),
                       ("LOCK_DIR", root / "runs" / ".locks"), ("CACHE", root / "cache"),
                       ("CONFIG_FILE", root / "config.json")):
        monkeypatch.setattr(config, name, path)
    monkeypatch.setattr(config, "docker_env", lambda: {"DOCKER_HOST": "unix:///nowhere"})
    monkeypatch.setitem(config.DEFAULTS, "cpus", "8")       # whatever this machine has
    monkeypatch.setattr(plugins, "HOST_PLUGINS", home / ".claude" / "plugins")
    monkeypatch.setattr(credentials, "CREDENTIALS_FILE", home / ".claude" / ".credentials.json")
    monkeypatch.setattr(credentials, "CLAUDE_STATE_FILE", home / ".claude.json")
    for name in ("ANTHROPIC_API_KEY", "CLAUDE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / ".credentials.json").write_text("{}\n")
    (home / ".ssh").mkdir()
    (home / ".ssh" / "id_ed25519").write_text("not a real key\n")
    repo = home / "src"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "init")
    config.ensure_dirs()
    return home


@pytest.fixture
def default_spec(user):
    """What `agent-sandbox <repo> -- true` hands the backend, with no settings."""
    ws = worktree.create(user / "src", sandbox_id="src-00000001")
    home = agent_home.AgentHome(ws.sandbox_id, agent_home.home_path(ws.sandbox_id))
    home.claude.mkdir(parents=True)
    home.pi.mkdir()
    res = resources.ResourceConfig(cfg={})
    plan = mounts.plan_for(ws, {}, home, resources=res)
    return SandboxSpec(ws.sandbox_id, ws, ["true"], resources=res,
                       credentials=credentials.resolve(agent_home=home),
                       mounts=plan.mounts, env=plan.env)


def minimal_spec(tmp_path, **kw):
    ws = worktree.Workspace("x-1", tmp_path, "copy")
    return SandboxSpec("x-1", ws, ["true"], resources=resources.ResourceConfig(cfg={}), **kw)


def binds(argv):
    """Every host path an argv mounts, as (host, container, mode)."""
    out = []
    for flag, value in zip(argv, argv[1:]):
        if flag == "-v":
            host, container, *mode = value.split(":")
            out.append((host, container, mode[0] if mode else "rw"))
        elif flag == "--mount":
            fields = value.split(",")
            pairs = dict(f.split("=", 1) for f in fields if "=" in f)
            out.append((pairs["src"], pairs["dst"], "ro" if "ro" in fields else "rw"))
    return out


# ---------------------------------------------------------------- the command
def test_default_command_is_exactly_this(user, default_spec):
    state = user / "agent-sandbox"
    ws = state / "worktrees" / "src-00000001"
    run = state / "runs" / "src-00000001"
    git = user / "src" / ".git"
    admin = git / "worktrees" / "src-00000001"
    empty = run / "git-overlays"

    def mount(src, dst, *ro):
        return ["--mount", ",".join([f"type=bind,src={src},dst={dst}", *ro])]

    assert LocalDockerBackend().build_args(default_spec, "box") == [
        "run", "--rm", "--name", "box",
        "--security-opt", "no-new-privileges",
        "--cap-drop", "ALL",
        "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE", "--cap-add", "FOWNER",
        "--cap-add", "FSETID", "--cap-add", "SETGID", "--cap-add", "SETUID",
        "--cpus", "8", "--memory", "16g", "--memory-swap", "16g", "--pids-limit", "2048",
        "--label", "agent-sandbox.managed=true",
        "--label", "agent-sandbox.id=src-00000001",
        "-w", "/workspace",
        "-v", f"{ws}:/workspace",
        "-v", f"{state}/cache/npm:/root/.npm",
        "-v", f"{state}/cache/pnpm:/root/.local/share/pnpm/store",
        "-v", f"{state}/cache/pip:/root/.cache/pip",
        "-v", f"{state}/cache/uv:/root/.cache/uv",
        *mount(run / "agent-home" / "claude", "/root/.claude"),
        *mount(run / "agent-home" / "pi-agent", "/root/.pi/agent"),
        *mount(git, git),
        *mount(ws, ws),
        *mount(admin, admin),
        *mount(git / "config", git / "config", "ro"),
        *mount(empty / "config.worktree", git / "config.worktree", "ro"),
        *mount(git / "HEAD", git / "HEAD", "ro"),
        *mount(git / "index", git / "index", "ro"),
        *mount(git / "hooks", git / "hooks", "ro"),
        *mount(git / "info", git / "info", "ro"),
        *mount(empty / "modules", git / "modules", "ro"),
        *mount(git / "worktrees", git / "worktrees", "ro"),
        *mount(git / "COMMIT_EDITMSG", git / "COMMIT_EDITMSG", "ro"),
        *mount(git / "description", git / "description", "ro"),
        *mount(empty / "config.worktree", admin / "config.worktree", "ro"),
        *mount(admin / "commondir", admin / "commondir", "ro"),
        *mount(admin / "gitdir", admin / "gitdir", "ro"),
        *mount(ws / ".git", "/workspace/.git", "ro"),
        *mount(ws / ".git", ws / ".git", "ro"),
        "-v", f"{user}/.claude/.credentials.json:/root/.claude/.credentials.json:ro",
        "-e", "AGENT_SANDBOX=1",
        "-e", "AGENT_SANDBOX_ID=src-00000001",
        "-e", "HOME=/root",
        "-e", "IS_SANDBOX=1",
        "-e", "BASH_ENV=/etc/profile.d/agent-sandbox-dotenv.sh",
        "-e", "CLAUDE_CONFIG_DIR=/root/.claude",
        "-e", "GIT_CONFIG_COUNT=1", "-e", "GIT_CONFIG_KEY_0=repack.updateServerInfo",
        "-e", "GIT_CONFIG_VALUE_0=false",
        "-e", "GIT_AUTHOR_NAME=Tester", "-e", "GIT_AUTHOR_EMAIL=t@example.com",
        "-e", "GIT_COMMITTER_NAME=Tester", "-e", "GIT_COMMITTER_EMAIL=t@example.com",
        "-e", "OMP_NUM_THREADS=4", "-e", "OPENBLAS_NUM_THREADS=4",
        "-e", "MKL_NUM_THREADS=4", "-e", "AGENT_SANDBOX_THREADS=4",
        "agent-sandbox:base", "true",
    ]


def test_strict_caps_adds_no_capability_back(home, tmp_path):
    argv = LocalDockerBackend(strict_caps=True).build_args(minimal_spec(tmp_path), "box")
    assert argv[argv.index("--cap-drop") + 1] == "ALL"
    assert "--cap-add" not in argv


def test_network_none_reaches_docker(home, tmp_path):
    argv = LocalDockerBackend().build_args(minimal_spec(tmp_path, network="none"), "box")
    assert argv[argv.index("--network") + 1] == "none"


@pytest.mark.parametrize("policy", ["restricted", "host"])
def test_unsupported_network_policy_is_refused_not_downgraded(home, tmp_path, policy):
    with pytest.raises(NotImplementedYet):
        LocalDockerBackend().build_args(minimal_spec(tmp_path, network=policy), "box")


def test_no_mount_exposes_the_home_directory_ssh_keys_or_a_docker_socket(user, default_spec):
    sockets = [pathlib.Path("/var/run/docker.sock"),
               pathlib.Path(f"/run/user/{config.UID}/docker.sock")]
    hosts = [pathlib.Path(h) for h, _, _ in
             binds(LocalDockerBackend().build_args(default_spec, "box"))]
    assert hosts
    for host in hosts:
        assert host != user and host not in user.parents, f"{host} exposes the home directory"
        assert user / ".ssh" not in (host, *host.parents), f"{host} exposes SSH keys"
        for socket in sockets:
            assert host not in (socket, *socket.parents), f"{host} exposes {socket}"


def test_skills_and_plugins_are_mounted_read_only(user, default_spec):
    skill = user / "skills" / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("demo\n")
    cache = user / ".claude" / "plugins" / "cache"
    cache.mkdir(parents=True)
    (cache.parent / "installed_plugins.json").write_text("{}\n")
    home = agent_home.AgentHome("src-00000001", agent_home.home_path("src-00000001"))
    plan = mounts.plan_for(default_spec.workspace, {"skill_mounts": [str(skill)]}, home)
    mounted = binds(mounts.render(plan.mounts))
    assert (str(skill), "/root/.claude/skills/demo", "ro") in mounted
    assert (str(cache), str(cache), "ro") in mounted


def test_the_seeded_claude_settings_deny_push():
    settings = json.loads((agent_home.DEFAULT_TEMPLATE / "claude" / "settings.json").read_text())
    assert "Bash(git push*)" in settings["permissions"]["deny"]


# ---------------------------------------------------------------- the daemon
def test_a_rootful_daemon_is_refused_before_any_container_starts(home, tmp_path, monkeypatch):
    calls = []

    def docker(argv, **kw):
        calls.append(argv[1])
        return subprocess.CompletedProcess(argv, 0, '["name=seccomp,profile=builtin"]\n', "")

    monkeypatch.setattr(docker_backend.shutil, "which", lambda name, path: "/usr/bin/docker")
    monkeypatch.setattr(subprocess, "run", docker)
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kw: pytest.fail(f"started {argv}"))
    monkeypatch.setattr(admission, "acquire", lambda *a, **kw: None)
    with pytest.raises(RootfulDockerRefused):
        LocalDockerBackend().run(minimal_spec(tmp_path))
    assert calls == ["info"]


def test_a_docker_outside_the_tools_path_is_an_error_with_a_remedy(home, tmp_path, monkeypatch):
    """The user's PATH has a docker, but the tool runs it with a PATH of its own."""
    theirs, ours = tmp_path / "homebrew", tmp_path / "usr-bin"
    theirs.mkdir()
    ours.mkdir()
    (theirs / "docker").write_text("#!/bin/sh\nexit 0\n")
    (theirs / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", str(theirs))
    monkeypatch.setattr(config, "docker_env", lambda: {
        "PATH": str(ours), "DOCKER_HOST": "unix:///nowhere"})
    with pytest.raises(DockerUnavailable) as e:
        LocalDockerBackend().preflight()
    assert str(ours) in e.value.message
    assert "rootless Docker" in e.value.remedy and "README" in e.value.remedy


# ---------------------------------------------------------------- disclosure
def test_run_and_enter_print_and_record_every_mount_docker_is_given(user, monkeypatch, capfd):
    ran = []

    def run(self, spec):
        ran.append(binds(self.build_args(spec, "box")))
        return SandboxResult(spec.sandbox_id, 0, "completed", record=spec.record)

    monkeypatch.setattr(LocalDockerBackend, "preflight", lambda self: True)
    monkeypatch.setattr(LocalDockerBackend, "run", run)
    monkeypatch.setattr(image, "ensure", lambda img, **kw: img)
    monkeypatch.setattr(agent_home, "_extract_pi_template", lambda img, dest: None)

    # The first launch creates the sandbox, the second re-enters it.
    for _ in range(2):
        assert cli.main([str(user / "src"), "--", "true"]) == 0
        mounted = ran[-1]
        assert "/workspace" in [container for _, container, _ in mounted]
        (record,) = config.RUNS.glob("*/run.json")
        recorded = json.loads(record.read_text())["mounts"]
        assert [(m["host"], m["container"], m["mode"]) for m in recorded] == mounted
        printed = [line for line in capfd.readouterr().err.splitlines() if "] mount: " in line]
        assert len(printed) == len(mounted)
        for line, (host, container, mode) in zip(printed, mounted):
            assert f"mount: {host} → {container} ({mode}, " in line
    assert len(ran) == 2


# ---------------------------------------------------------------- the container tests
@pytest.mark.parametrize("ci, outcome", [("true", "error"), ("", "skipped")])
def test_container_tests_without_docker_fail_in_ci_and_skip_locally(tmp_path, ci, outcome):
    p = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider",
         "tests/integration"],
        cwd=REPO, capture_output=True, text=True,
        env={**os.environ, "CI": ci, "DOCKER_HOST": f"unix://{tmp_path}/no-daemon.sock"})
    assert outcome in p.stdout.splitlines()[-1], p.stdout
    assert "passed" not in p.stdout.splitlines()[-1]
    assert (p.returncode != 0) == bool(ci)
    assert "docker" in p.stdout.lower()
