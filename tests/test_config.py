"""The settings file: a mistake in it stops the tool and is never replaced by
the defaults, because the mistake may be in a setting that protects the user."""

import json

import pytest

from agent_sandbox import cli, config, memlog, plugins

BROKEN = '{"network": "none", "worktree_seed": [".env"],}'


def unreadable(path):
    path.write_text("{}")
    path.chmod(0)


# name: (what makes the file bad, what the error must say)
BAD_FILES = {
    "syntax error": (lambda path: path.write_text(BROKEN), "line 1 column 4"),
    "not an object": (lambda path: path.write_text('["network"]'), "JSON object"),
    "unreadable": (unreadable, "Permission denied"),
    "dangling link": (lambda path: path.symlink_to("gone.json"), "No such file"),
}


@pytest.fixture(params=BAD_FILES)
def bad_file(request, launch):
    make, says = BAD_FILES[request.param]
    make(config.CONFIG_FILE)
    return says


def test_a_bad_file_stops_a_run_before_anything_exists(bad_file, capfd):
    assert cli.main([str(config.HOME / "src"), "--", "true"]) == 1
    err = capfd.readouterr().err
    assert str(config.CONFIG_FILE) in err and bad_file in err
    assert list(config.WORKTREES.iterdir()) == []


def test_config_set_leaves_a_file_it_could_not_read_as_it_was(bad_file, capfd):
    path = config.CONFIG_FILE

    def state():
        s = path.lstat()
        return s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns
    before = state()
    assert cli.main(["config", "set", "memory", "8g"]) == 1
    assert str(path) in capfd.readouterr().err
    assert state() == before


def test_doctor_reports_a_bad_file_as_a_failed_check(bad_file, capfd):
    assert cli.main(["doctor", "--quick", "--json"]) == 1
    checks = {c["name"]: c for c in json.loads(capfd.readouterr().out)["checks"]}
    assert checks["settings"]["status"] == "FAIL"
    assert str(config.CONFIG_FILE) in checks["settings"]["detail"]
    assert checks["rootless daemon"]["status"] == "PASS"    # the machine is still checked


BAD_SETTINGS = [
    ("cpus", "two"), ("cpus", True), ("cpus", [4]), ("pids", "lots"), ("pids", 10.5),
    ("cpus", 0), ("cpus", -2), ("pids", 0), ("pids", -1), ("memory", "0"), ("memory", 8),
    ("timeout", 0), ("memory_swap", "0"), ("memory_swap", "1g"), ("agent_home_template", "/nope"),
    ("worktree_seed", ["/etc/x"]), ("worktree_seed", ["../x"]), ("container_env", {"A": 1}),
    ("memory", "lots"), ("memory_swap", "lots"), ("timeout", "soon"), ("mode", "fsat"),
    ("network", "nnoe"), ("network", False), ("image", ""), ("image", 5),
    ("disk_warn_gb", "lots"), ("mirror_plugins", "maybe"), ("agent_home_template", 1),
    ("skill_mounts", "~/skills"), ("worktree_seed", ".env"), ("worktree_seed", [1]),
    ("container_env", "A=1"), ("admission_enabled", "maybe"),
    ("admission_memory_budget", "lots"), ("admission_wait_timeout_s", "soon"),
]


@pytest.mark.parametrize("key, value", BAD_SETTINGS)
def test_a_bad_value_is_an_error_naming_the_setting_and_the_file(launch, key, value, capfd):
    config.CONFIG_FILE.write_text(json.dumps({key: value}))
    assert cli.main([str(config.HOME / "src"), "--", "true"]) == 1
    err = capfd.readouterr().err
    assert key in err and (str(config.CONFIG_FILE) in err or value in ("1g", "/nope"))
    assert list(config.WORKTREES.iterdir()) == []


@pytest.mark.parametrize("flag, variable, name", [
    ("--cpus", "AGENT_SANDBOX_CPUS", "cpus"), ("--pids-limit", "AGENT_SANDBOX_PIDS", "pids")])
def test_a_bad_flag_or_variable_is_an_error_too(launch, monkeypatch, flag, variable, name, capfd):
    run = [str(config.HOME / "src")]
    assert cli.main([*run, flag, "lots", "--", "true"]) == 1
    assert f"bad {name}" in capfd.readouterr().err
    monkeypatch.setenv(variable, "lots")
    assert cli.main([*run, "--", "true"]) == 1
    assert variable in capfd.readouterr().err
    assert cli.main(["doctor", "--quick"]) == 1
    assert "[FAIL] settings" in capfd.readouterr().out


def test_a_misspelled_variable_is_an_error_naming_the_right_one(launch, monkeypatch, capfd):
    monkeypatch.setenv("AGENT_SANDBOX_NETWROK", "none")
    assert cli.main([str(config.HOME / "src"), "--", "true"]) == 1
    err = capfd.readouterr().err
    assert "AGENT_SANDBOX_NETWROK" in err and "'AGENT_SANDBOX_NETWORK'" in err


def test_a_bad_variable_for_the_container_is_not_printed(launch, capfd):
    config.CONFIG_FILE.write_text('{"container_env": {"MY-KEY": "private-value"}}')
    assert cli.main([str(config.HOME / "src"), "--", "true"]) == 1
    assert "private-value" not in "".join(capfd.readouterr())


def test_doctor_fails_on_a_network_no_run_accepts(launch, capfd):
    config.CONFIG_FILE.write_text('{"network": "restricted"}')
    assert cli.main(["doctor", "--quick"]) == 1
    assert "[FAIL] settings" in capfd.readouterr().out


def test_config_show_gives_the_default_for_null(home, capfd):
    config.CONFIG_FILE.write_text('{"memory": null}')
    assert cli.main(["config", "show"]) == 0
    assert json.loads(capfd.readouterr().out)["memory"] == config.DEFAULTS["memory"]


def test_settings_given_as_text_mean_what_they_say(home):
    assert plugins.enabled({"mirror_plugins": "false"}) is False
    assert memlog.max_age_s({"admission_memlog_max_age_s": "90.5"}) == 90


def test_a_misspelled_setting_is_an_error_naming_the_right_one(launch, capfd):
    config.CONFIG_FILE.write_text('{"netwrok": "none"}')
    assert cli.main([str(config.HOME / "src"), "--", "true"]) == 1
    err = capfd.readouterr().err
    assert "'netwrok'" in err and "'network'" in err


def test_config_set_refuses_what_a_run_would_refuse(home):
    for key, value in (("netwrok", "none"), ("pids", "lots"), ("skill_mounts", "~/skills")):
        assert cli.main(["config", "set", key, value]) == 1
    assert not config.CONFIG_FILE.exists()


def test_config_set_can_repair_a_bad_setting(home):
    config.CONFIG_FILE.write_text('{"netwrok": "none", "pids": "lots", "cpus": "two"}')
    for key, value in (("netwrok", "null"), ("pids", "512"), ("cpus", "2")):
        assert cli.main(["config", "set", key, value]) == 0
    assert config.load_config() == {"pids": 512, "cpus": 2}


def test_every_default_and_the_readme_example_are_accepted(home):
    config.save_config(config.DEFAULTS)
    assert config.load_config() == json.loads(json.dumps(config.DEFAULTS))
    config.save_config({"cpus": 1.5, "memory_swap": "-1", "timeout": 2, "pids": "512",
                        "mirror_plugins": "false", "admission_vhdx_path": "/mnt/d/ext4.vhdx",
                        "memory": "8g", "worktree_seed": [".env"],
                        "skill_mounts": ["~/.claude/skills"], "container_env": {"TZ": "UTC"}})
    config.load_config()
