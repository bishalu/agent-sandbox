"""packaging: the wheel, installed into a clean venv and run from / with its
own HOME, carries everything the tool needs; ~/agent-sandbox holds only state.
hatchling comes from the test environment, so nothing is downloaded here."""

import json
import os
import pathlib
import subprocess
import sys

import pytest

from agent_sandbox import config, image

REPO = pathlib.Path(__file__).resolve().parent.parent


def run(argv, home):
    env = {"PATH": os.environ["PATH"], "HOME": str(home)}
    return subprocess.run([str(a) for a in argv], cwd="/", env=env,
                          capture_output=True, text=True)


@pytest.fixture(scope="module")
def venv_bin(tmp_path_factory):
    """bin/ of a clean venv holding only the wheel built from this checkout."""
    tmp = tmp_path_factory.mktemp("wheel")
    subprocess.run([sys.executable, "-m", "hatchling", "build", "-t", "wheel",
                    "-d", str(tmp / "dist")], cwd=REPO, check=True)
    (wheel,) = (tmp / "dist").glob("*.whl")
    subprocess.run([sys.executable, "-m", "venv", str(tmp / "venv")], check=True)
    bin_dir = tmp / "venv" / "bin"
    subprocess.run([str(bin_dir / "python"), "-m", "pip", "install", "--quiet",
                    "--no-index", "--no-deps", str(wheel)], check=True)
    return bin_dir


@pytest.mark.parametrize("args", [["config", "show"], ["list"]])
def test_installed_command_runs_from_anywhere_with_an_empty_home(venv_bin, tmp_path, args):
    p = run([venv_bin / "agent-sandbox", *args], tmp_path)
    assert p.returncode == 0, p.stderr


def test_python_dash_m_runs_the_cli(venv_bin, tmp_path):
    p = run([venv_bin / "python", "-m", "agent_sandbox", "list"], tmp_path)
    assert (p.returncode, p.stdout) == (0, "no sandboxes\n"), p.stderr


def test_checkout_shim_runs_through_a_symlink(tmp_path):
    link = tmp_path / "agent-sandbox"
    link.symlink_to(REPO / "bin" / "agent-sandbox")
    p = run([link, "list"], tmp_path)
    assert (p.returncode, p.stdout) == (0, "no sandboxes\n"), p.stderr


def test_existing_state_folder_is_still_used(venv_bin, tmp_path):
    root = tmp_path / "agent-sandbox"
    workspace = root / "worktrees" / "demo-0001"
    workspace.mkdir(parents=True)
    run_dir = root / "runs" / "demo-0001"
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps({
        "sandbox_id": "demo-0001", "created_at": "2026-01-01T00:00:00+00:00",
        "workspace": str(workspace), "workspace_kind": "worktree",
        "status": "completed"}))
    (root / "config.json").write_text(json.dumps({"memory": "3g"}))

    listed = run([venv_bin / "agent-sandbox", "list"], tmp_path)
    assert listed.returncode == 0, listed.stderr
    assert "demo-0001" in listed.stdout and str(workspace) in listed.stdout
    assert "(gone)" not in listed.stdout
    shown = run([venv_bin / "agent-sandbox", "config", "show"], tmp_path)
    assert json.loads(shown.stdout)["memory"] == "3g"


def test_wheel_carries_the_image_templates_and_a_real_service_command(
        venv_bin, tmp_path, monkeypatch):
    p = run([venv_bin / "python", "-c", """if True:
        import json
        from agent_sandbox import agent_home, image, memlog
        print(json.dumps({
            "fingerprint": image.fingerprint(),
            "bin": str(memlog.BIN),
            "home_template": str(agent_home._template_dir({})),
            "units": sorted(p.name for p in memlog.TEMPLATE_DIR.iterdir())}))
        """], tmp_path)
    assert p.returncode == 0, p.stderr
    got = json.loads(p.stdout)
    source = REPO / "agent_sandbox" / "image"
    monkeypatch.setattr(config, "IMAGE_DIR", source)
    monkeypatch.setattr(config, "DOCKERFILE", source / "Dockerfile")
    assert got["fingerprint"] == image.fingerprint()
    assert got["bin"] == str(venv_bin / "agent-sandbox")
    assert got["units"] == ["agent-sandbox-memlog.service", "agent-sandbox-memlog.timer"]
    assert (pathlib.Path(got["home_template"]) / "claude" / "settings.json").is_file()
