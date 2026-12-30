"""Shared pytest setup. The tests import the installed package: `uv run
pytest` installs it first."""

import json
import os
import sys

import pytest

from agent_sandbox import admission, agent_home, cli, config, credentials, image, plugins


@pytest.fixture
def clean_env(monkeypatch):
    """No AGENT_SANDBOX_* override from the host leaks into a test."""
    for k in list(os.environ):
        if k.startswith("AGENT_SANDBOX_"):
            monkeypatch.delenv(k)


@pytest.fixture
def home(tmp_path, monkeypatch, clean_env):
    """An empty agent-sandbox home under tmp_path: runs/, its lock dir, the
    config file and ROOT all point there. Modules layer extra setup on top
    by overriding `home` and requesting this one."""
    monkeypatch.setattr(config, "RUNS", tmp_path / "runs")
    monkeypatch.setattr(config, "LOCK_DIR", tmp_path / "runs" / ".locks")
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(config, "ROOT", tmp_path)
    return tmp_path


# A stand-in that gives its container the variables Docker would: `-e NAME=value`
# as written, `-e NAME` from its own environment.
FAKE_DOCKER = """#!{python}
import json, os, sys
args = sys.argv[1:]
if args[0] == "info":
    print('rootless "runsc"')
if args[0] == "run":
    given = [value for flag, value in zip(args, args[1:]) if flag == "-e"]
    inside = dict(v.split("=", 1) if "=" in v else (v, os.environ[v]) for v in given)
    with open({seen!r}, "w") as f:
        json.dump({{"argv": args, "inside": inside}}, f)
"""


@pytest.fixture
def launch(home, monkeypatch):
    """Runs the real command line against stand-ins for `docker` and `gh`:
    (the docker command, the container's variables). ~/src is there to run on."""
    token = "fake-github-token-value"
    user, bin_dir, seen = home / "user", home / "bin", home / "docker-run.json"
    for name in ("WORKTREES", "LOGS", "CACHE"):
        monkeypatch.setattr(config, name, home / name.lower())
    monkeypatch.setattr(config, "HOME", user)
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setattr(credentials, "CREDENTIALS_FILE", user / ".claude" / ".credentials.json")
    monkeypatch.setattr(credentials, "CLAUDE_STATE_FILE", user / ".claude.json")
    monkeypatch.setattr(plugins, "HOST_PLUGINS", user / ".claude" / "plugins")
    monkeypatch.setattr(image, "ensure", lambda img, **kw: img)
    monkeypatch.setattr(agent_home, "_extract_pi_template", lambda img, dest: None)
    monkeypatch.setattr(admission, "acquire", lambda *a, **kw: None)
    bin_dir.mkdir()
    for name, text in (("docker", FAKE_DOCKER.format(python=sys.executable, seen=str(seen))),
                       ("gh", f"#!/bin/sh\necho {token}\n")):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(config, "docker_env", lambda: {
        "PATH": str(bin_dir), "DOCKER_HOST": "unix:///nowhere"})
    (user / "src").mkdir(parents=True)          # not a repository: a copied workspace

    def run(*args):
        assert cli.main(list(args)) == 0
        result = json.loads(seen.read_text())
        return result["argv"], result["inside"]
    run.github_token = token
    return run
