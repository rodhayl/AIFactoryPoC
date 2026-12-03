"""F2.5/F1B.6: cancellation must not erase retained delivery uncertainty.

Real temporary SQLite/HTTP/Git, inert Herdr/remote transport. No business task.
"""
import json
import re

import pytest

from orchestrator import scheduling
from test_orchestrator import env  # noqa: F401
from test_workspace import AT, HDR, client, job, schedule
from test_control_delivery import channel  # noqa: F401


def snapshot(db):
    return list(db.conn().iterdump())


def intent(db, jid, state):
    if state is None:
        db.conn().execute("DELETE FROM intents WHERE job_id=? AND kind='send_prompt'", (jid,))
    else:
        db.set_intent(jid, "send_prompt", state, {"commit": "a"*40, "preserved": True})


def csrf(page):
    return re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)


@pytest.mark.parametrize("status", ["queued", "control_blocked"])
@pytest.mark.parametrize("send_state", ["in_flight", "uncertain", "done", None])
def test_uncertain_or_missing_delivery_is_not_cancelled(env, status, send_state):
    j = job(env, "retained", status=status)
    intent(env.db, j["id"], send_state)
    env.db.conn().execute("INSERT INTO reservations VALUES (?,?,?)", ("project:demo", j["id"], AT))
    before = snapshot(env.db)
    assert env.db.cancel(j["id"], "qa") == "not_cancellable"
    assert snapshot(env.db) == before


@pytest.mark.parametrize("sent_at", [0, AT])
def test_retained_send_timestamp_wins_over_queued_planned_label(env, sent_at):
    j = job(env, "sent-before", sent_at=sent_at)
    before = snapshot(env.db)
    assert env.db.cancel(j["id"], "qa") == "not_cancellable"
    assert snapshot(env.db) == before


def test_planned_cancel_and_request_still_work_without_dispatch(env):
    queued = job(env, "untouched")
    assert env.db.cancel(queued["id"], "qa") == "cancelled"
    after = snapshot(env.db)
    assert env.db.cancel(queued["id"], "qa") == "not_cancellable"
    assert snapshot(env.db) == after
    held = job(env, "preparing", status="preparing")
    assert env.db.cancel(held["id"], "qa") == "requested"
    assert env.db.job(held["id"])["cancel_requested"] == 1
    assert env.db.intent(held["id"], "send_prompt")["state"] == "planned"
    assert not env.herdr.prompts


@pytest.mark.parametrize("send_state", ["uncertain", None])
def test_job_view_is_readonly_and_does_not_offer_unproved_cancellation(env, send_state):
    j = job(env, "unsafe-form")
    intent(env.db, j["id"], send_state)
    c, dispatch = client(env)
    before = snapshot(env.db)
    page = c.get("/jobs/"+j["id"], headers=HDR)
    assert page.status_code == 200
    assert 'action="/jobs/'+j["id"]+'/cancel"' not in page.text
    assert snapshot(env.db) == before
    assert not dispatch.wakes and not dispatch.launches and not env.herdr.prompts


def test_stale_cancel_form_revalidates_before_write_and_does_not_assert_sent(env):
    j = job(env, "stale")
    c, dispatch = client(env)
    page = c.get("/jobs/"+j["id"], headers=HDR)
    assert 'action="/jobs/'+j["id"]+'/cancel"' in page.text
    token = csrf(page)
    intent(env.db, j["id"], "in_flight")
    before = snapshot(env.db)
    response = c.post("/jobs/"+j["id"]+"/cancel", headers=HDR, data={"csrf": token})
    assert response.status_code == 409
    assert "No se acredita que siga sin enviar o publicar" in response.text
    assert "Ya se envió al agente" not in response.text
    assert snapshot(env.db) == before and not dispatch.wakes
    assert not dispatch.launches and not env.herdr.prompts


def test_occurrence_with_send_evidence_is_not_offered_or_cancelled(env):
    s = schedule(env)
    scheduling.Scheduler(env.db).tick(AT+3600)
    o = env.db.one("SELECT * FROM occurrences WHERE schedule_id=?", (s["id"],))
    env.db.update_job(o["job_id"], sent_at=AT)
    c, dispatch = client(env)
    before = snapshot(env.db)
    page = c.get("/schedules/"+s["id"], headers=HDR)
    assert page.status_code == 200 and '/occurrences/'+o["id"]+'/cancel' not in page.text
    response = c.post("/occurrences/"+o["id"]+"/cancel", headers=HDR, data={"csrf": csrf(page)})
    assert response.status_code == 409
    assert snapshot(env.db) == before and not dispatch.wakes and not env.herdr.prompts


def test_edit_preserves_old_occurrence_if_send_evidence_requires_reconciliation(env):
    s = schedule(env)
    scheduling.Scheduler(env.db).tick(AT+3600)
    o = env.db.one("SELECT * FROM occurrences WHERE schedule_id=?", (s["id"],))
    env.db.update_job(o["job_id"], sent_at=AT)
    old_job = dict(env.db.job(o["job_id"]))
    old_intents = [dict(x) for x in env.db.intents(o["job_id"])]
    rev = scheduling.rev_dict(env.db.task_revision(s["task_id"], 1))
    rev["title"] = "Future revision, not a withdrawal"
    from orchestrator.timing import Spec
    result = scheduling.edit(env.db, s["id"], expected_revision="1.1", rev=rev,
                             spec=Spec.from_json(s["spec_json"]), by="qa", at=AT+3601)
    assert result["superseded"] == []
    assert dict(env.db.job(o["job_id"])) == old_job
    assert [dict(x) for x in env.db.intents(o["job_id"])] == old_intents
    assert env.db.one("SELECT status FROM occurrences WHERE id=?", (o["id"],))["status"] == "queued"


def test_remote_queue_view_preserves_uncertain_attempt_and_no_cancel_form(env):
    from test_remote_web_service import setup
    c, manager, transport, dispatch = setup(env)
    target = {"mode": "remote_machine", "machine_id": "linux", "project_id": "demo",
              "agent_id": "a1", "thread_id": "thread-existing", "remote_dependencies": []}
    jid, _ = env.db.create_job(dedup_key="remote-uncertain-fixture", project_id="demo", agent_id="a1",
                              title="Retained fixture", instructions="No dispatch", criteria=["Preserve"],
                              created_by="qa", target=target)
    intent(env.db, jid, "uncertain")
    before = snapshot(env.db)
    page = c.get("/machines/linux/jobs", headers=HDR)
    assert page.status_code == 200 and '/jobs/'+jid+'/cancel' not in page.text
    assert manager._queued_view(env.db.job(jid))["can_cancel"] is False
    assert snapshot(env.db) == before
    assert not transport.calls and not dispatch.wakes and not env.herdr.prompts


def test_published_control_keeps_identity_and_gives_owner_withdrawal_guidance(channel):
    from orchestrator.control_delivery import deliver
    from test_control_delivery import job as control_job, git, BRANCH
    e = channel.env
    jid = control_job(channel)
    assert e.db.reserve_next() == jid
    deliver(e.db, channel.project, jid)
    assert e.db.job(jid)["status"] == "control_published"
    remote_tip = git(channel.remote, "rev-parse", BRANCH)
    c, dispatch = client(e)
    before = snapshot(e.db)
    page = c.get("/jobs/"+jid, headers=HDR)
    assert page.status_code == 200 and "data-control-withdrawal" in page.text
    assert "no retira lo publicado" in page.text
    assert 'action="/jobs/'+jid+'/cancel"' not in page.text
    assert e.db.cancel(jid, "qa") == "not_cancellable"
    assert snapshot(e.db) == before
    assert git(channel.remote, "rev-parse", BRANCH) == remote_tip
    assert not dispatch.wakes and not dispatch.launches and not e.herdr.prompts


def test_planned_after_unknown_attempt_does_not_offer_or_accept_cancel(env):
    j = job(env, 'planned-after-unknown')
    c, dispatch = client(env)
    token = csrf(c.get('/jobs/'+j['id'], headers=HDR))
    env.db.update_job(j['id'], attempts=1)
    before = snapshot(env.db)
    page = c.get('/jobs/'+j['id'], headers=HDR)
    assert page.status_code == 200
    assert 'action="/jobs/'+j['id']+'/cancel"' not in page.text
    response = c.post('/jobs/'+j['id']+'/cancel', headers=HDR, data={'csrf': token})
    assert response.status_code == 409 and snapshot(env.db) == before
    env.db.update_job(j['id'], status='needs_decision', decision_json=json.dumps({
        'kind': 'target_changed', 'interrupt_id': 'legacy-target', 'choices': ['recheck','cancel']}))
    before = snapshot(env.db)
    page = c.get('/jobs/'+j['id'], headers=HDR)
    assert page.status_code == 200 and 'value="cancel"' not in page.text
    assert env.db.record_decision(decision_id='legacy-target-attempt', job_id=j['id'],
                                  interrupt_id='legacy-target', choice='cancel', by='qa') == 'invalid'
    assert snapshot(env.db) == before and not dispatch.wakes and not env.herdr.prompts
