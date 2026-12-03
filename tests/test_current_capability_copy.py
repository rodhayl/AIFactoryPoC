"""Capability copy never claims activation and never dispatches from a GET."""
import pytest
from orchestrator.config import Project
from test_orchestrator import env
from test_workspace import HDR, client


def test_control_project_badge_does_not_mislabel_whole_project_read_only(env):
    env.cfg.projects["control"] = Project("control", "Control fixture", env.proj, "control", env.proj / "missing-state.json")
    c, dispatch = client(env)
    response = c.get("/projects", headers=HDR)
    assert response.status_code == 200
    assert "CONTROL · lector y programación" in response.text
    assert "CONTROL · solo lectura" not in response.text
    assert not dispatch.wakes and not dispatch.launches


@pytest.mark.parametrize("path", ["/", "/evolution"])
def test_available_channels_not_future_work_or_implied_active(env, path):
    c, dispatch = client(env)
    response = c.get(path, headers=HDR)
    assert response.status_code == 200
    assert "Git y CONTROL automático" not in response.text
    assert "configuración y habilitación explícitas" in response.text
    assert 'href="/bridges"' in response.text and 'href="/inbox"' in response.text
    assert not dispatch.wakes and not dispatch.launches
