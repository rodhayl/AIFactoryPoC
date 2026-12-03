"""Task detail routes return safe 404s without changing state or dispatching work."""
import json

import pytest

from test_orchestrator import env  # noqa: F401
from test_workspace import HDR, client, job


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("task_id", ["new", "nonexistent-task"])
def test_missing_task_returns_404_before_loading_its_revision(env, monkeypatch, method, task_id):
    c, dispatch = client(env)
    before = list(env.db.conn().iterdump())
    revision_reads = []
    original = env.db.task_revision

    def read_revision(*args, **kwargs):
        revision_reads.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(env.db, "task_revision", read_revision)
    response = c.request(method, f"/tasks/{task_id}", headers=HDR)

    assert response.status_code == 404
    assert response.text == ("No existe" if method == "GET" else "")
    assert response.headers["content-security-policy"].startswith("default-src 'none'")
    assert response.headers["cache-control"] == "no-store"
    assert not revision_reads
    assert list(env.db.conn().iterdump()) == before
    assert dispatch.wakes == 0 and dispatch.launches == [] and env.herdr.prompts == []


def test_existing_local_task_and_new_job_form_still_render(env):
    task = job(env, "local", title="Existing local task")
    c, dispatch = client(env)
    before = list(env.db.conn().iterdump())

    response = c.get(f"/tasks/{task['task_id']}", headers=HDR)
    assert response.status_code == 200 and "Existing local task" in response.text
    assert c.get("/jobs/new", headers=HDR).status_code == 200
    assert list(env.db.conn().iterdump()) == before
    assert dispatch.wakes == 0 and dispatch.launches == [] and env.herdr.prompts == []


def test_existing_remote_task_keeps_its_machine_redirect(env):
    task = job(env, "remote")
    env.db.conn().execute("UPDATE task_revisions SET target_json=? WHERE task_id=?",
                          (json.dumps({"mode": "remote_machine", "machine_id": "linux"}), task["task_id"]))
    c, dispatch = client(env)
    before = list(env.db.conn().iterdump())

    response = c.get(f"/tasks/{task['task_id']}", headers=HDR, follow_redirects=False)
    assert response.status_code == 303
    # The remote detail now retains the task anchor instead of dropping
    # correlation at the machine's jobs list.
    assert response.headers["location"] == f"/machines/linux/jobs#task-{task['task_id']}"
    assert list(env.db.conn().iterdump()) == before
    assert dispatch.wakes == 0 and dispatch.launches == [] and env.herdr.prompts == []


def test_missing_task_still_requires_authorized_identity(env):
    c, dispatch = client(env)
    before = list(env.db.conn().iterdump())

    response = c.get("/tasks/new", headers={**HDR, "tailscale-user-login": "bad@example.com"})
    assert response.status_code == 403
    assert list(env.db.conn().iterdump()) == before
    assert dispatch.wakes == 0 and dispatch.launches == [] and env.herdr.prompts == []
