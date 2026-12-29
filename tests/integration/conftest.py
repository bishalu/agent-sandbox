"""Real containers on a real rootless daemon. Without one these tests skip on
a developer's machine and fail in CI, where a skip would prove nothing."""

import json
import os
import pathlib
import subprocess
import sys

import pytest

from agent_sandbox import config
from agent_sandbox.docker_backend import LocalDockerBackend
from agent_sandbox.errors import SandboxError

IMAGE = "agent-sandbox-test:latest"


@pytest.fixture(scope="session")
def test_image():
    try:
        LocalDockerBackend().preflight()
    except (SandboxError, OSError) as e:
        reason = f"needs a rootless Docker daemon: {e}"
        if os.environ.get("CI"):
            pytest.fail(reason)
        pytest.skip(reason)
    subprocess.run(["docker", "build", "-t", IMAGE, str(pathlib.Path(__file__).parent / "image")],
                   env=config.docker_env(), check=True)
    return IMAGE


class Host:
    """A throwaway user home with a repository, a Claude login and an SSH key,
    and the command line tool pointed at it."""

    def __init__(self, home, image):
        self.home = home
        self.image = image
        self.repo = home / "src"
        (home / ".claude").mkdir(parents=True)
        (home / ".claude" / ".credentials.json").write_text('{"fake": true}\n')
        (home / ".ssh").mkdir()
        (home / ".ssh" / "host-only-key").write_text("not a real key\n")
        (home / "host-only-file").write_text("private\n")
        self.repo.mkdir()
        (self.repo / "visible-file").write_text("tracked\n")
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "Tester")
        self.git("add", ".")
        self.git("commit", "-qm", "init")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True).stdout

    def start(self, *args, **env):
        """Start the command line tool against this home, with `env` added."""
        env = {"PATH": os.environ["PATH"], "HOME": str(self.home), **env}
        if "DOCKER_HOST" in os.environ:
            env["DOCKER_HOST"] = os.environ["DOCKER_HOST"]
        return subprocess.Popen([sys.executable, "-m", "agent_sandbox", *args], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def tool(self, *args):
        """Run the command line tool against this home and wait for it."""
        p = self.start(*args)
        out, err = p.communicate()
        return subprocess.CompletedProcess(p.args, p.returncode, out, err)

    def run(self, script, *flags):
        """Run a bash script in a new sandbox: (result, everything it printed)."""
        p = self.tool("run", str(self.repo), "--new", "--json", "--image", self.image,
                      "--cpus", "1", "--memory", "512m", "--timeout", "2m",
                      *flags, "--", "bash", "-c", script)
        assert p.stdout, p.stderr
        result = json.loads(p.stdout)
        logs = [pathlib.Path(result["logs"][name]) for name in ("stdout", "stderr")]
        return result, "".join(log.read_text() for log in logs if log.exists())


@pytest.fixture
def host(tmp_path, test_image):
    return Host(tmp_path / "user", test_image)
