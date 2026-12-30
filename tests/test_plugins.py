"""plugins.sync: the host's plugin registries reach the sandbox, and nothing an
agent leaves in its home turns that copy into a write somewhere else."""

import json
import os
import signal

import pytest

from agent_sandbox import agent_home, plugins

VICTIM = '{"mine": true}\n'


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A host with one plugin installed and enabled."""
    claude = tmp_path / "user" / ".claude"
    monkeypatch.setattr(plugins, "HOST_PLUGINS", claude / "plugins")
    monkeypatch.setattr(plugins, "HOST_SETTINGS", claude / "settings.json")
    (claude / "plugins").mkdir(parents=True)
    (claude / "plugins" / "installed_plugins.json").write_text('{"plugins": {"a@m": []}}\n')
    (claude / "plugins" / "known_marketplaces.json").write_text('{"m": {}}\n')
    (claude / "settings.json").write_text('{"enabledPlugins": {"a@m": true}}\n')
    return claude


@pytest.fixture
def claude(tmp_path):
    """The sandbox's own ~/.claude, which its agent can write."""
    path = tmp_path / "runs" / "x-1" / "agent-home" / "claude"
    path.mkdir(parents=True)
    (path / "settings.json").write_text(
        '{"permissions": {"deny": ["x"]}, "enabledPlugins": {"own@m": true, "off@m": false}}\n')
    return path


@pytest.fixture
def no_hang():
    """Waiting on a pipe fails the test instead of stopping the suite."""
    def hung(signum, frame):
        pytest.fail("still waiting after 10 s")
    before = signal.signal(signal.SIGALRM, hung)
    signal.alarm(10)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, before)


def sync(claude):
    return plugins.sync(agent_home.AgentHome("x-1", claude.parent), {})


def tree(top):
    return {str(p.relative_to(top)): p.read_bytes() for p in top.rglob("*") if p.is_file()}


def test_syncing_twice_gives_the_same_result(host, claude, capfd):
    assert sync(claude) == ["a@m", "own@m"]
    first = tree(claude)
    assert sync(claude) == ["a@m", "own@m"]
    assert tree(claude) == first
    assert sorted(first) == ["plugins/installed_plugins.json", "plugins/known_marketplaces.json",
                             "settings.json"]
    for name in plugins.REGISTRIES:
        assert first[f"plugins/{name}"] == (host / "plugins" / name).read_bytes()
    assert json.loads(first["settings.json"]) == {
        "permissions": {"deny": ["x"]},
        "enabledPlugins": {"own@m": True, "off@m": False, "a@m": True}}
    assert capfd.readouterr().err == ""


def test_permissions_are_kept(host, claude):
    (host / "plugins" / "installed_plugins.json").chmod(0o600)
    (claude / "settings.json").chmod(0o640)
    sync(claude)
    assert (claude / "plugins").stat().st_mode & 0o777 == 0o700
    assert (claude / "plugins" / "installed_plugins.json").stat().st_mode & 0o777 == 0o600
    assert (claude / "settings.json").stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize("linked", ["settings.json", "plugins/installed_plugins.json",
                                    "plugins/known_marketplaces.json", "plugins"])
def test_a_link_left_by_the_agent_is_not_followed(host, claude, tmp_path, capfd, linked):
    victim = tmp_path / "victim"
    if linked == "plugins":
        victim.mkdir()
        (victim / "installed_plugins.json").write_text(VICTIM)
    else:
        victim.write_text(VICTIM)
        (claude / "plugins").mkdir()
        (claude / linked).unlink(missing_ok=True)
    (claude / linked).symlink_to(victim)
    before = tree(claude)
    enabled = sync(claude)
    if linked == "plugins":
        assert tree(victim) == {"installed_plugins.json": VICTIM.encode()}
    else:
        assert victim.read_text() == VICTIM
    assert enabled == []
    (warning,) = capfd.readouterr().err.splitlines()
    assert "warning" in warning and str(claude / linked) in warning
    assert tree(claude) == before and (claude / linked).is_symlink()


def test_a_pipe_in_place_of_the_settings_does_not_stop_the_start(host, claude, capfd, no_hang):
    (claude / "settings.json").unlink()
    os.mkfifo(claude / "settings.json")
    assert sync(claude) == []
    (warning,) = capfd.readouterr().err.splitlines()
    assert "warning" in warning and str(claude / "settings.json") in warning


@pytest.mark.parametrize("text", ["[]", "null", '"x"', "1", '{"enabledPlugins": ["a@m"]}',
                                  '{"x": "' + "x" * (1 << 20) + '"}'],
                         ids=["list", "null", "string", "number", "list of plugins", "huge"])
def test_settings_that_are_no_object_are_named_and_left_alone(host, claude, capfd, text):
    (claude / "settings.json").write_text(text)
    before = tree(claude)
    assert sync(claude) == []
    (warning,) = capfd.readouterr().err.splitlines()
    assert "warning" in warning and str(claude / "settings.json") in warning
    assert tree(claude) == before


def test_host_settings_that_are_no_object_enable_nothing(host, claude):
    (host / "settings.json").write_text("[]")
    assert sync(claude) == ["own@m"]
