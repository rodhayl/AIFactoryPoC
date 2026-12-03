"""The Kanban controls operate on the same versioned tasks and queue, without dispatch."""
from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlparse

import pytest

from orchestrator import scheduling, task_actions
from orchestrator.config import Project
from test_orchestrator import env  # noqa: F401
from test_workspace import AT, HDR, accepted, card, client, job, schedule, snap


def change(env, tid, priority=5, revision=1):
    return task_actions.reprioritize(env.db, tid, expected_revision=revision, priority=priority, by="qa")


def token(response):
    return re.search(r'name="csrf" value="([^"]+)"', response.text)[1]


def test_priority_revises_only_order_and_the_same_queued_job(env):
    first = job(env, "first", priority=1)
    second = job(env, "second", priority=0)
    before = dict(env.db.job(second["id"]))
    intents = [dict(i) for i in env.db.intents(second["id"])]
    revision = scheduling.rev_dict(env.db.task_revision(second["task_id"]))
    result = change(env, second["task_id"])
    assert result == {"revision": 2, "changed": True}
    after = dict(env.db.job(second["id"]))
    assert set(k for k in after if after[k] != before[k]) <= {"priority", "task_revision", "updated_at"}
    assert after["priority"] == 5 and after["task_revision"] == 2
    assert [dict(i) for i in env.db.intents(second["id"])] == intents
    revision["priority"] = 5
    assert scheduling.rev_dict(env.db.task_revision(second["task_id"])) == revision
    assert env.db.task_revision(second["task_id"], 1)["priority"] == 0
    assert len(env.db.jobs()) == 2
    assert [t["id"] for t in snap(env)["cards"]] == [second["task_id"], first["task_id"]]
    assert env.db.reserve_next() == second["id"]
    assert any(e["kind"] == "priority_changed" for e in env.db.events(second["id"]))


def test_priority_updates_occurrence_revision_but_never_timing_or_history(env):
    s = schedule(env)
    old = job(env, "old", status="succeeded", task_id=s["task_id"], result_json=accepted())
    scheduling.Scheduler(env.db).tick(AT + 3601)
    occurrence = dict(env.db.one("SELECT * FROM occurrences WHERE schedule_id=?", (s["id"],)))
    before_schedule = dict(env.db.one("SELECT * FROM schedules WHERE id=?", (s["id"],)))
    before_old = dict(env.db.job(old["id"]))
    assert change(env, s["task_id"]) == {"revision": 2, "changed": True}
    new_occurrence = dict(env.db.one("SELECT * FROM occurrences WHERE id=?", (occurrence["id"],)))
    assert new_occurrence == {**occurrence, "task_revision": 2}
    assert dict(env.db.job(old["id"])) == before_old
    assert dict(env.db.one("SELECT * FROM schedules WHERE id=?", (s["id"],))) == before_schedule
    assert env.db.job(occurrence["job_id"])["task_revision"] == 2
    assert card(env, s["task_id"])["recurring"]


@pytest.mark.parametrize("status", ["reserved", "preparing", "waiting_agent", "sending", "running",
                                   "uncertain", "needs_decision", "resuming", "error", "blocked"])
def test_priority_rejects_any_active_or_uncertain_execution_without_mutation(env, status):
    j = job(env, "active", status=status)
    job(env, "later", task_id=j["task_id"])
    before = list(env.db.conn().iterdump())
    assert change(env, j["task_id"]) == {"error": "not_queued"}
    assert list(env.db.conn().iterdump()) == before
    assert not card(env, j["task_id"])["priority_editable"]


@pytest.mark.parametrize("condition", ["intent", "reserved", "sent", "cancel", "old_revision"])
def test_priority_rejects_stale_or_inconsistent_queued_state(env, condition):
    j = job(env, "queued")
    if condition == "intent":
        env.db.set_intent(j["id"], "send_prompt", "uncertain")
    elif condition == "reserved":
        env.db.conn().execute("INSERT INTO reservations(resource,job_id,at) VALUES (?,?,?)", ("agent:a1", j["id"], AT))
    elif condition == "sent":
        env.db.update_job(j["id"], sent_at=AT)
    elif condition == "cancel":
        env.db.update_job(j["id"], cancel_requested=1)
    else:
        env.db.update_job(j["id"], task_revision=99)
    before = list(env.db.conn().iterdump())
    assert change(env, j["task_id"]) == {"error": "not_queued"}
    assert list(env.db.conn().iterdump()) == before
    assert not card(env, j["task_id"])["priority_editable"]


def test_priority_does_not_bypass_dependencies_pause_or_send_work(env):
    dep = job(env, "dependency", status="failed")
    j = job(env, "waiting")
    env.db.conn().execute("UPDATE task_revisions SET depends_on_json=? WHERE task_id=?",
                          (json.dumps([dep["task_id"]]), j["task_id"]))
    env.db.set_paused(True, "qa")
    assert change(env, j["task_id"])["changed"]
    assert env.db.paused() and env.db.reserve_next() is None
    env.db.set_paused(False, "qa")
    assert env.db.reserve_next() is None
    assert card(env, j["task_id"])["column"] == "pending"
    assert env.herdr.prompts == []


def test_priority_noop_and_stale_edit_are_safe(env):
    j = job(env, "once")
    before = list(env.db.conn().iterdump())
    assert change(env, j["task_id"], priority=0) == {"revision": 1, "changed": False}
    assert list(env.db.conn().iterdump()) == before
    assert change(env, j["task_id"])["changed"]
    after = list(env.db.conn().iterdump())
    assert change(env, j["task_id"], priority=-5) == {"error": "stale"}
    assert list(env.db.conn().iterdump()) == after


def test_concurrent_priority_and_reservation_never_mutate_reserved_snapshot(env):
    j = job(env, "race")
    with ThreadPoolExecutor(max_workers=2) as pool:
        edit = pool.submit(change, env, j["task_id"])
        reserve = pool.submit(env.db.reserve_next)
        result, reserved = edit.result(), reserve.result()
    actual = env.db.job(j["id"])
    assert reserved == j["id"] and actual["status"] == "reserved"
    if result.get("changed"):
        assert actual["priority"] == 5 and actual["task_revision"] == 2
    else:
        assert result == {"error": "not_queued"}
        assert actual["priority"] == 0 and actual["task_revision"] == 1
    assert len(env.db.jobs()) == 1


def test_priority_http_shared_forms_return_filters_csrf_conflict_and_no_dispatch(env):
    j = job(env, "http", title="Priority & actions")
    c, dispatcher = client(env)
    for path in ("/tasks?view=board", "/tasks?view=list", f"/tasks/{j['task_id']}"):
        response = c.get(path, headers=HDR)
        assert f'action="/tasks/{j["task_id"]}/priority"' in response.text
    data = {"csrf": token(response), "base_revision": "1", "priority": "4", "return_view": "board",
            "return_project": "demo", "return_agent": "a1", "return_q": "Priority & actions"}
    url = f"/tasks/{j['task_id']}/priority"
    assert c.post(url, headers=HDR, data={**data, "csrf": "bad"}).status_code == 403
    assert c.post(url, headers=HDR, data={**data, "priority": "6"}).status_code == 400
    r = c.post(url, headers=HDR, data=data, follow_redirects=False)
    assert r.status_code == 303
    assert urlparse(r.headers["location"]).path == "/tasks"
    assert parse_qs(urlparse(r.headers["location"]).query) == {
        "view": ["board"], "project": ["demo"], "agent": ["a1"], "q": ["Priority & actions"],
        "notice": ["priority_saved"]}
    assert "Prioridad guardada" in c.get(r.headers["location"], headers=HDR).text
    assert c.post(url, headers=HDR, data=data).status_code == 409
    assert env.db.job(j["id"])["priority"] == 4
    assert dispatcher.wakes == 0 and dispatcher.launches == [] and env.herdr.prompts == []


@pytest.mark.parametrize("configured", [True, False])
def test_priority_refuses_control_project_and_external_redirect(env, configured):
    if configured:
        env.cfg.projects["trading"] = Project("trading", "CONTROL", env.cfg.projects["demo"].path, "control")
    j = job(env, "control", project="trading")
    c, _ = client(env)
    board = c.get("/tasks", headers=HDR)
    assert board.status_code == 200 and f'action="/tasks/{j["task_id"]}/priority"' not in board.text
    response = c.get("/jobs/new", headers=HDR)
    data = {"csrf": token(response), "base_revision": "1", "priority": "1"}
    assert c.post(f"/tasks/{j['task_id']}/priority", headers=HDR, data=data).status_code == 403
    j2 = job(env, "private")
    r = c.post(f"/tasks/{j2['task_id']}/priority", headers=HDR,
               data={**data, "return_view": "https://example.com"}, follow_redirects=False)
    assert r.headers["location"] == f"/tasks/{j2['task_id']}?notice=priority_saved"


def test_equal_priority_board_matches_oldest_queued_execution(env):
    first, second = job(env, "first"), job(env, "second")
    env.db.update_job(first["id"], created_at=AT)
    env.db.update_job(second["id"], created_at=AT)
    assert [t["id"] for t in snap(env)["cards"]] == [first["task_id"], second["task_id"]]
    assert env.db.reserve_next() == first["id"]


@pytest.mark.parametrize("path", ["/projects", "/agents", "/evidence", "/agenda"])
def test_filter_reset_keeps_current_section(env, path):
    c, _ = client(env)
    r = c.get(path + "?project=demo&q=x", headers=HDR)
    target = re.search(r'class="reset" href="([^"]+)"', r.text)[1]
    assert urlparse(target).path == path
    assert "project=" not in target and "q=" not in target


@pytest.mark.parametrize("choice,expected_status", [("confirm_sent", "running"), ("resend", "preparing"),
                                                    ("recheck", "running")])
def test_resolved_uncertainty_does_not_leave_false_blocked_card(env, monkeypatch, choice, expected_status):
    # The real engine retains decision_json until its graph run finishes. That historical
    # prompt must not override the live state after the user resolves it.
    from orchestrator import engine
    j = job(env, "resolved", status="needs_decision", decision_json=json.dumps({"kind": "uncertain_send"}))
    env.db.set_intent(j["id"], "send_prompt", "uncertain")
    monkeypatch.setattr(engine, "interrupt", lambda _: {"choice": choice, "by": "qa"})
    result = env.engine.n_resolve_uncertain({"job_id": j["id"]})
    if choice == "recheck":
        assert result["route"] == "send"
        monkeypatch.setattr(env.engine, "_reconcile_send", lambda *args: ("sent", {"source": "test"}))
        result = env.engine.n_send({"job_id": j["id"]})
    assert env.db.job(j["id"])["status"] == expected_status
    assert json.loads(env.db.job(j["id"])["decision_json"])["kind"] == "uncertain_send"
    current = card(env, j["task_id"])
    assert current["column"] == "running" and not current["job"]["uncertain"]
    assert snap(env)["metrics"]["uncertain"] == 0
    assert env.herdr.prompts == []
