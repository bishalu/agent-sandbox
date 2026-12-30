"""agent_home: what the user is told when a home and the image do not match.
Docker is a stand-in."""

import json
import subprocess

import pytest

from agent_sandbox import agent_home, config, doctor, image
from agent_sandbox.errors import MountError
from agent_sandbox.metadata import RunRecord


@pytest.fixture
def old_home(home, monkeypatch):
    """A used home, made when the image files were different."""
    monkeypatch.setattr(image, "fingerprint", lambda: "now")
    RunRecord("demo-0001").save()
    h = agent_home.AgentHome("demo-0001", agent_home.home_path("demo-0001"))
    h.claude.mkdir(parents=True)
    h.pi.mkdir()
    h.seed_file.write_text(json.dumps({"image_fingerprint": "then", "seeded_at": "2026-01-01"}))
    return h


def test_an_older_home_is_reported_without_advice_that_deletes_it(old_home):
    (check,) = doctor._drift_checks()
    assert check.status == doctor.WARN and check.detail == "demo-0001"
    for text in (old_home.drift(), check.remedy):
        assert "agent-sandbox rm" not in text
        assert "keep using" in text and "--new" in text


def test_a_home_made_from_the_current_image_is_not_reported(old_home):
    old_home.seed_file.write_text(json.dumps({"image_fingerprint": "now"}))
    assert old_home.drift() is None
    assert doctor._drift_checks() == []


@pytest.mark.parametrize("failing", ["create", "cp"])
@pytest.mark.parametrize("img, built_here", [(config.IMAGE_NAME, True), ("my/custom:1", False)])
def test_only_the_tools_own_image_is_fixed_by_build(tmp_path, monkeypatch, failing, img, built_here):
    monkeypatch.setattr(agent_home.subprocess, "run", lambda argv, **kw:
                        subprocess.CompletedProcess(argv, int(argv[1] == failing), "id", "no"))
    with pytest.raises(MountError) as e:
        agent_home._extract_pi_template(img, tmp_path)
    assert ("Run `agent-sandbox build`" in e.value.remedy) == built_here
    if not built_here:
        assert img in e.value.remedy
