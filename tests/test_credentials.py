"""credentials: what each login option exposes. Every value here is fake."""

import json
import subprocess

import pytest

from agent_sandbox import config, credentials, mounts
from agent_sandbox.errors import CredentialError

FAKE_KEY = "fake-api-key-value"
FAKE_TOKEN = "fake-github-token-value"
LOGIN = "/root/.claude/.credentials.json"


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A host with nothing to share, and a `gh` that must not be called."""
    monkeypatch.setattr(credentials, "CREDENTIALS_FILE", tmp_path / ".credentials.json")
    monkeypatch.setattr(credentials, "CLAUDE_STATE_FILE", tmp_path / ".claude.json")
    for name in ("ANTHROPIC_API_KEY", "CLAUDE_API_KEY", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: pytest.fail(f"ran {argv}"))
    return tmp_path


def gh_prints(monkeypatch, returncode, stdout):
    def run(argv, **kw):
        assert argv == ["gh", "auth", "token"]
        return subprocess.CompletedProcess(argv, returncode, stdout, "")
    monkeypatch.setattr(subprocess, "run", run)


def test_nothing_on_the_host_means_nothing_exposed(host):
    c = credentials.resolve()
    assert (c.mounts, c.env, c.claude_available) == ([], {}, False)
    assert c.describe() == ["nothing from the host is exposed"]


def test_the_login_file_is_mounted_alone_and_read_only(host, monkeypatch):
    (host / ".credentials.json").write_text("{}\n")
    (host / ".claude.json").write_text("{}\n")
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    c = credentials.resolve()
    assert mounts.render(c.mounts) == ["-v", f"{host}/.credentials.json:{LOGIN}:ro"]
    assert c.env == {}


def test_the_generated_config_carries_no_project_data(host):
    (host / ".credentials.json").write_text("{}\n")
    (host / ".claude.json").write_text(json.dumps({
        "theme": "dark", "projects": {"/private/project": {}},
        "mcpServers": {"internal": {}}, "userID": "fake-id"}))
    c = credentials.resolve(sandbox_dir=host / "run")
    _, generated = c.mounts
    assert generated.container == "/root/.claude.json" and generated.read_only
    assert generated.host == host / "run" / "claude.json"
    assert json.loads(generated.host.read_text()) == {
        "theme": "dark", "hasCompletedOnboarding": True}


def test_full_claude_state_is_mounted_read_only_and_only_on_request(host):
    (host / ".credentials.json").write_text("{}\n")
    (host / ".claude.json").write_text("{}\n")
    assert host / ".claude.json" not in [m.host for m in credentials.resolve().mounts]
    c = credentials.resolve(with_full_claude_state=True)
    assert [(m.host, m.read_only) for m in c.mounts] == [
        (host / ".credentials.json", True), (host / ".claude.json", True)]


def test_an_api_key_is_a_variable_and_never_recorded(host, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    c = credentials.resolve()
    assert c.mounts == [] and c.env == {"ANTHROPIC_API_KEY": FAKE_KEY}
    assert c.to_dict()["env_names"] == ["ANTHROPIC_API_KEY"]
    assert FAKE_KEY not in json.dumps([c.to_dict(), c.describe()])


def test_github_access_is_off_even_when_the_host_has_a_token(host, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", FAKE_TOKEN)
    monkeypatch.setenv("GITHUB_TOKEN", FAKE_TOKEN)
    c = credentials.resolve()
    assert c.github is False
    assert c.docker_args() == [] and c.mounts == []


def test_github_token_is_injected_on_request_and_never_recorded(host, monkeypatch):
    gh_prints(monkeypatch, 0, FAKE_TOKEN + "\n")
    c = credentials.resolve(with_github=True)
    assert c.env == {"GH_TOKEN": FAKE_TOKEN, "GITHUB_TOKEN": FAKE_TOKEN}
    assert c.to_dict()["env_names"] == ["GH_TOKEN", "GITHUB_TOKEN"]
    assert FAKE_TOKEN not in json.dumps([c.to_dict(), c.describe()])


def test_a_failed_github_login_stops_the_run(host, monkeypatch):
    gh_prints(monkeypatch, 1, "")
    with pytest.raises(CredentialError):
        credentials.resolve(with_github=True)


# ---------------------------------------------------------------- the launch
# With no command the terminal is handed to the container, a separate launch.
@pytest.mark.parametrize("command", [["true"], []])
def test_secrets_reach_the_container_but_not_the_command_the_record_or_the_output(
        launch, monkeypatch, capfd, command):
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    argv, inside = launch(str(config.HOME / "src"), "--with-github-auth", "--", *command)
    assert inside["ANTHROPIC_API_KEY"] == FAKE_KEY
    assert inside["GH_TOKEN"] == inside["GITHUB_TOKEN"] == launch.github_token
    assert inside["AGENT_SANDBOX"] == "1"
    (record,) = config.RUNS.glob("*/run.json")
    printed = capfd.readouterr()
    for text in (*argv, record.read_text(), printed.out, printed.err):
        assert FAKE_KEY not in text and launch.github_token not in text
