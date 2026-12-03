"""Independent UI projection/HTTP regressions. Synthetic state; no Herdr dispatch."""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

from orchestrator import presentation, scheduling
from orchestrator.timing import Spec, parse_local
from orchestrator.web import create_app
from test_orchestrator import env  # noqa: F401

AT = parse_local("2026-11-20T09:00", "Europe/Madrid")
HDR = {"host": "h.example:9443", "tailscale-user-login": "ok@example.com",
       "origin": "https://h.example:9443", "sec-fetch-site": "same-origin"}


class InertDispatcher:
    def __init__(self):
        self.wakes = 0
        self.launches = []

    def wake(self):
        self.wakes += 1

    def launch(self, *args):
        self.launches.append(args)


def client(env):
    dispatch = InertDispatcher()
    app = create_app(env.cfg, env.db, dispatch, env.herdr, b"q" * 32,
                     scheduling.Scheduler(env.db, clock=lambda: AT), clock=lambda: AT)
    return TestClient(app, client=("127.0.0.1", 5000)), dispatch


def job(env, key, *, status="queued", title=None, project="demo", agent="a1", priority=0, task_id=None, **fields):
    jid, _ = env.db.create_job(dedup_key=key * 20, project_id=project, agent_id=agent,
                              title=title or key, instructions="synthetic", criteria=["criterion"],
                              created_by="qa", priority=priority, task_id=task_id,
                              task_revision=1 if task_id else None)
    env.db.update_job(jid, status=status, **fields)
    return dict(env.db.job(jid))


def accepted():
    return json.dumps({"ok": True, "sha256": "synthetic", "data": {
        "criteria": [{"id": 1, "met": True, "evidence": "synthetic"}]}})


def schedule(env, key="s", *, kind="interval", active=True, title="Scheduled task"):
    spec = Spec(kind, "Europe/Madrid", AT + 3600,
                interval_s=86400 if kind == "interval" else None).validate()
    sid, _ = scheduling.create(env.db, create_key=key * 20, project_id="demo", rev={
        "title": title, "objective": "synthetic", "agent_id": "a1", "instructions": "synthetic",
        "criteria": ["criterion"], "depends_on": [], "priority": 0}, spec=spec,
        activate=active, by="qa", at=AT)
    return dict(env.db.one("SELECT * FROM schedules WHERE id=?", (sid,)))


def snap(env, **filters):
    return presentation.snapshot(env.db, env.cfg, filters, AT)


def card(env, task_id):
    return next(c for c in snap(env)["cards"] if c["id"] == task_id)


def test_workspace_one_card_per_recurring_task_and_paused_not_done(env):
    s = schedule(env)
    job(env, "first", status="succeeded", task_id=s["task_id"], result_json=accepted())
    job(env, "second", status="succeeded", task_id=s["task_id"], result_json=accepted())
    state = snap(env)
    assert len(state["cards"]) == 1 and len(state["jobs"]) == 2
    assert state["cards"][0]["column"] == "scheduled"
    env.db.conn().execute("UPDATE schedules SET state='paused',next_fire_utc=NULL WHERE id=?", (s["id"],))
    c = card(env, s["task_id"])
    assert c["column"] == "pending" and c["recurring"]
    assert c["last_job"]["status"] == "succeeded"


def test_finished_once_without_execution_is_not_done(env):
    s = schedule(env, kind="once")
    scheduling.Scheduler(env.db).tick(AT + 5 * 3600)
    assert env.db.one("SELECT state FROM schedules WHERE id=?", (s["id"],))["state"] == "finished"
    assert card(env, s["task_id"])["column"] != "done"
    assert not snap(env)["jobs"]


def test_success_requires_linked_accepted_evidence(env):
    a = job(env, "a", status="succeeded")
    b = job(env, "b", status="succeeded", result_json=accepted())
    assert card(env, a["task_id"])["column"] == "review"
    assert card(env, b["task_id"])["column"] == "done"


def test_old_uncertain_run_remains_visible_after_newer_success(env):
    first = job(env, "old", status="uncertain")
    job(env, "new", status="succeeded", task_id=first["task_id"], result_json=accepted())
    c = card(env, first["task_id"])
    assert c["column"] == "blocked" and c["job"]["id"] == first["id"]
    assert c["last_job"]["status"] == "succeeded"
    assert snap(env)["metrics"]["uncertain"] == 1


def test_no_result_is_review_but_uncertain_decision_is_blocked(env):
    a = job(env, "a", status="needs_decision", decision_json=json.dumps({"kind": "no_result"}))
    b = job(env, "b", status="needs_decision", decision_json=json.dumps({"kind": "uncertain_send"}))
    assert card(env, a["task_id"])["column"] == "review"
    assert card(env, b["task_id"])["column"] == "blocked"
    assert snap(env)["metrics"]["uncertain"] == 1


def test_pending_dependencies_do_not_appear_ready(env):
    dep = job(env, "dep", status="queued")
    blocked = job(env, "wait", status="queued")
    env.db.conn().execute("UPDATE task_revisions SET depends_on_json=? WHERE task_id=?",
                          (json.dumps([dep["task_id"]]), blocked["task_id"]))
    assert card(env, blocked["task_id"])["column"] == "pending"
    env.db.update_job(dep["id"], status="succeeded", result_json=accepted())
    assert card(env, blocked["task_id"])["column"] == "ready"


def test_live_counts_and_cards_are_not_truncated_at_100_or_200(env):
    old = job(env, "old", status="running")
    for n in range(205):
        job(env, f"k{n}", status="succeeded", result_json=accepted())
    state = snap(env)
    assert len(state["cards"]) == 206 and state["metrics"]["running"] == 1
    assert card(env, old["task_id"])["column"] == "running"


def test_filters_compose_and_links_preserve_exact_search(env):
    wanted = job(env, "a", title="Revisión & + prueba", priority=5)
    job(env, "b", title="Revisión & + prueba", project="other", priority=5)
    job(env, "c", title="Revisión & + prueba", agent="a2", priority=5)
    job(env, "d", title="Revisión & + prueba", priority=2)
    state = snap(env, project="demo", agent="a1", priority="5", q="REVISIÓN & +")
    assert [c["id"] for c in state["cards"]] == [wanted["task_id"]]
    assert sum(state["counts"].values()) == 1
    q = parse_qs(urlparse(state["view_link"](view="list")).query)
    assert q == {"project": ["demo"], "agent": ["a1"], "priority": ["5"],
                 "q": ["REVISIÓN & +"], "view": ["list"]}


def test_read_projection_never_mutates_sqlite(env):
    schedule(env)
    job(env, "ready")
    before = list(env.db.conn().iterdump())
    state = snap(env)
    presentation.agenda(env.db, state["cards"], state["schedules"], {}, AT, "Europe/Madrid")
    assert list(env.db.conn().iterdump()) == before


def test_agenda_retains_planned_vs_actual_and_no_duplicate_occurrence(env):
    s = schedule(env, kind="once")
    scheduling.Scheduler(env.db).tick(AT + 3601)
    occ = env.db.one("SELECT * FROM occurrences WHERE schedule_id=?", (s["id"],))
    env.db.update_job(occ["job_id"], status="running", sent_at=AT + 3900)
    state = snap(env)
    agenda = presentation.agenda(env.db, state["cards"], state["schedules"], {}, AT, "Europe/Madrid")
    assert len(agenda["entries"]) == 1
    entry = agenda["entries"][0]
    assert entry["kind"] == "recorded" and entry["at"] == AT + 3600 and entry["sent_at"] == AT + 3900
    assert entry["href"] == f"/jobs/{occ['job_id']}"


@pytest.mark.parametrize("path", ["/", "/tasks", "/tasks?view=list", "/tasks?view=agenda", "/agenda",
                                  "/projects", "/agents", "/evidence", "/operation", "/evolution", "/jobs/new"])
def test_ui_routes_render_without_writes_or_dispatch(env, path):
    job(env, "safe", title='<img src=x onerror="alert(1)">')
    c, dispatch = client(env)
    before = list(env.db.conn().iterdump())
    r = c.get(path, headers=HDR)
    assert r.status_code == 200, (path, r.text[:500])
    assert '<img src=x onerror="alert(1)">' not in r.text
    assert r.headers["content-security-policy"].startswith("default-src 'none'")
    assert list(env.db.conn().iterdump()) == before
    assert dispatch.wakes == 0 and dispatch.launches == [] and env.herdr.prompts == []


def test_workspace_rejects_bad_views_dates_and_unauthorized_identity(env):
    c, _ = client(env)
    for path in ("/tasks?view=invalid", "/agenda?date=not-a-date", "/agenda?tz=not-a-zone"):
        assert c.get(path, headers=HDR).status_code == 400
    assert c.get("/tasks", headers={**HDR, "tailscale-user-login": "bad@example.com"}).status_code == 403
    assert c.post("/queue/pause", headers=HDR, data={"csrf": "bad"}).status_code == 403
    assert not env.db.paused()


def test_cards_and_list_share_task_identity(env):
    j = job(env, "card", title="One stable task")
    c, _ = client(env)
    board = c.get("/tasks?view=board", headers=HDR)
    listing = c.get("/tasks?view=list", headers=HDR)
    assert board.status_code == listing.status_code == 200
    assert board.text.count(f'data-task-id="{j["task_id"]}"') == 1
    assert j["task_id"] in listing.text
    assert set(re.findall(r'data-column="([^"]+)"', board.text)) == {k for k, _ in presentation.COLUMNS}


def test_new_task_revision_does_not_inherit_done_from_old_evidence(env):
    s = schedule(env, kind="once")
    scheduling.Scheduler(env.db).tick(AT + 3601)
    j = env.db.one("SELECT * FROM jobs WHERE task_id=?", (s["task_id"],))
    env.db.update_job(j["id"], status="succeeded", result_json=accepted())
    assert card(env, s["task_id"])["column"] == "done"
    revision = scheduling.rev_dict(env.db.task_revision(s["task_id"]))
    revision["title"] = "New work, different acceptance criteria"
    revision["criteria"] = ["A criterion never verified by the old execution"]
    out = scheduling.edit(env.db, s["id"], expected_revision="1.1", rev=revision,
                          spec=Spec.from_json(s["spec_json"]), by="qa", at=AT + 7200)
    assert out["task_revision"] == 2
    c = card(env, s["task_id"])
    assert c["last_job"]["task_revision"] == 1
    assert c["column"] != "done", "Old evidence must not claim the current task revision is done"


def test_e2e_submit_helper_uses_new_form_and_deduplicates(env, monkeypatch):
    helper_path = Path(__file__).resolve().parents[1] / "scripts" / "e2e_client.py"
    spec = importlib.util.spec_from_file_location("workspace_e2e_client", helper_path)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    c, dispatch = client(env)
    gets, posts, form_keys = [], [], []

    def get(path):
        gets.append(path)
        response = c.get(path, headers=HDR)
        assert response.status_code == 200
        form_keys.append(helper.field(response.text, "request_key"))
        return response.status_code, response.text

    def post(path, data):
        posts.append((path, dict(data)))
        response = c.post(path, data=data, headers=HDR, follow_redirects=False)
        return response.status_code, response.headers.get("location"), response.text

    monkeypatch.setattr(helper, "get", get)
    monkeypatch.setattr(helper, "post", post)
    args = ("demo", "a1", "Synthetic helper submission", "No real dispatch", ["Criterion one", "Criterion two"])
    first = helper.submit(*args)
    second = helper.submit(*args, key=first["key"])

    assert gets == ["/jobs/new", "/jobs/new"]
    assert first["key"] == form_keys[0] == second["key"]
    assert first["code"] == second["code"] == 303
    assert second["location"] == first["location"] + "?dup=1"
    assert [path for path, _ in posts] == ["/jobs/preview", "/jobs", "/jobs/preview", "/jobs"]
    assert posts[0][1]["request_key"] == posts[1][1]["request_key"] == first["key"]
    assert posts[0][1]["criteria"] == "Criterion one\nCriterion two"
    assert env.db.one("SELECT COUNT(*) AS n FROM jobs")["n"] == 1
    created = env.db.job(first["location"].rsplit("/", 1)[-1])
    assert created["title"] == args[2] and created["dedup_key"] == first["key"]
    assert dispatch.wakes == 1 and dispatch.launches == [] and env.herdr.prompts == []
