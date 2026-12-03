"""Scheduling with a controlled clock: timing policy, durability, exclusion and web flow."""
from __future__ import annotations

import json
import sqlite3
import threading

import pytest

from orchestrator import scheduling
from orchestrator.db import DB, SCHEMA_V0, SCHEMA_VERSION
from orchestrator.dispatcher import Dispatcher
from orchestrator.scheduling import Scheduler
from orchestrator.timing import Spec, candidates, parse_local, preview

from test_orchestrator import FakeHerdr, SimulatedCrash, env, until, write_result  # noqa: F401

TZ = "Europe/Madrid"
H = 3600


def L(s):  # local wall time -> UTC instant
    return parse_local(s, TZ)


def rev(**kw):
    r = {"title": "tarea", "objective": "obj", "agent_id": "a1", "target": {"mode": "managed"}, "priority": 0,
         "depends_on": [], "instructions": "haz algo", "criteria": ["c1"]}
    r.update(kw)
    return r


def mk(env, spec, at, key="k" * 20, activate=True, **revkw):
    sid, created = scheduling.create(env.db, create_key=key, project_id="demo", rev=rev(**revkw), spec=spec,
                                     activate=activate, by="ok@example.com", at=at)
    assert created
    return sid


def occs(env, sid):
    return env.db.rows("SELECT * FROM occurrences WHERE schedule_id=? ORDER BY scheduled_for", (sid,))


def sched(env, sid):
    return env.db.one("SELECT * FROM schedules WHERE id=?", (sid,))


# ---------------------------------------------------------------- pure timing
def test_once_interval_daily_candidates():
    once = Spec("once", TZ, L("2026-11-20T10:00")).validate()
    assert [c.local for c in candidates(once, 0)] == ["2026-11-20 10:00 CET"]
    iv = Spec("interval", TZ, L("2026-11-20T10:00"), interval_s=2 * H).validate()
    assert [c.local for c, _ in zip(candidates(iv, L("2026-11-20T10:30")), range(2))] == [
        "2026-11-20 12:00 CET", "2026-11-20 14:00 CET"]
    daily = Spec("daily", TZ, L("2026-11-20T00:00"), times=("18:30", "09:00"), weekdays=(4,)).validate()  # Fridays
    assert [c.local for c, _ in zip(candidates(daily, 0), range(3))] == [
        "2026-11-20 09:00 CET", "2026-11-20 18:30 CET", "2026-11-27 09:00 CET"]


def test_every_24h_differs_from_daily_0900_across_dst():
    iv = Spec("interval", TZ, L("2026-10-24T09:00"), interval_s=24 * H).validate()
    daily = Spec("daily", TZ, L("2026-10-24T00:00"), times=("09:00",)).validate()
    assert [c.local for c, _ in zip(candidates(iv, 0), range(3))] == [
        "2026-10-24 09:00 CEST", "2026-10-25 08:00 CET", "2026-10-26 08:00 CET"]
    assert [c.local for c, _ in zip(candidates(daily, 0), range(3))] == [
        "2026-10-24 09:00 CEST", "2026-10-25 09:00 CET", "2026-10-26 09:00 CET"]


def test_preview_flags_missing_hour():
    daily = Spec("daily", TZ, L("2026-03-28T00:00"), times=("02:30",)).validate()
    p = preview(daily, L("2026-03-28T00:00"), 3)
    assert [x["exists"] for x in p] == [True, False, True]


# ------------------------------------------------------------- tick behaviour
def test_repeated_dst_hour_fires_once_at_first_appearance(env):
    spec = Spec("daily", TZ, L("2026-10-24T12:00"), times=("02:30",), grace_s=600).validate()
    sid = mk(env, spec, L("2026-10-24T12:00"))
    s = Scheduler(env.db)
    t = L("2026-10-25T00:00")
    while t < L("2026-10-25T05:00"):  # the night with 02:00-03:00 twice, minute by minute
        s.tick(t)
        t += 60
    o = occs(env, sid)
    assert len(o) == 1 and o[0]["status"] == "queued" and "CEST" in o[0]["local_label"]
    assert o[0]["scheduled_for"] == L("2026-10-25T02:30")  # first appearance (fold=0)
    assert len(env.db.jobs()) == 1


def test_missing_dst_hour_is_skipped_and_logged(env):
    spec = Spec("daily", TZ, L("2026-03-28T12:00"), times=("02:30", "09:00"), grace_s=600).validate()
    sid = mk(env, spec, L("2026-03-28T12:00"))
    s = Scheduler(env.db)
    t = L("2026-03-29T00:00")
    while t < L("2026-03-29T09:05"):
        s.tick(t)
        t += 60
    o = occs(env, sid)
    assert [x["status"] for x in o] == ["skipped", "queued"]
    assert "inexistente" in o[0]["local_label"] and o[0]["job_id"] is None
    assert env.db.one("SELECT count(*) n FROM events WHERE schedule_id=? AND kind='dst_gap'", (sid,))["n"] == 1
    assert len(env.db.jobs()) == 1


def test_once_late_within_tolerance_runs_beyond_is_missed(env):
    at = L("2026-11-20T09:00")
    a = mk(env, Spec("once", TZ, L("2026-11-20T10:00"), grace_s=900), at, key="a" * 20)
    b = mk(env, Spec("once", TZ, L("2026-11-20T10:00"), grace_s=900), at, key="b" * 20)
    s = Scheduler(env.db)
    s.tick(L("2026-11-20T10:10"))           # 10 min late, tolerance 15 → runs
    assert occs(env, a)[0]["status"] == "queued"
    assert sched(env, a)["state"] == "finished"
    env.db.conn().execute("UPDATE occurrences SET status='queued' WHERE 0")
    # b: pretend the controller was down until 10:40 → beyond tolerance, recorded and never run
    env.db.conn().execute("UPDATE schedules SET state='active', next_fire_utc=? WHERE id=?", (L("2026-11-20T10:00"), b))
    o = occs(env, b)
    assert len(o) == 1  # already fired with a at 10:10
    c = mk(env, Spec("once", TZ, L("2026-11-20T10:00"), grace_s=900), at, key="c" * 20)
    s.tick(L("2026-11-20T10:40"))
    oc = occs(env, c)
    assert oc[0]["status"] == "missed" and oc[0]["job_id"] is None and sched(env, c)["state"] == "finished"
    s.tick(L("2026-11-20T23:00"))
    assert len(occs(env, c)) == 1  # never runs late later


def test_overdue_recurring_consolidates_into_one_occurrence(env):
    spec = Spec("interval", TZ, L("2026-11-20T08:00"), interval_s=H, grace_s=1800).validate()
    sid = mk(env, spec, L("2026-11-20T07:59"))
    s = Scheduler(env.db)
    s.tick(L("2026-11-20T13:10"))  # controller was down since before 08:00: 08..13 are due
    o = occs(env, sid)
    assert len(o) == 1 and o[0]["status"] == "queued" and o[0]["coalesced"] == 5
    assert o[0]["scheduled_for"] == L("2026-11-20T13:00")
    assert sched(env, sid)["next_fire_utc"] == L("2026-11-20T14:00")


def test_busy_agent_keeps_one_pending_occurrence(env):
    blocker, _ = env.db.create_job(dedup_key="x" * 20, project_id="demo", agent_id="a1", title="otro",
                                   instructions="i", criteria=["c"], created_by="ok@example.com")
    assert env.db.reserve_next() == blocker  # agent a1 is busy with other work
    spec = Spec("interval", TZ, L("2026-11-20T10:00"), interval_s=600, grace_s=300).validate()
    sid = mk(env, spec, L("2026-11-20T09:59"))
    s = Scheduler(env.db)
    for m in ("10:00", "10:10", "10:20"):
        s.tick(L(f"2026-11-20T{m}"))
        assert env.db.reserve_next() is None
    o = occs(env, sid)
    assert len(o) == 1 and o[0]["coalesced"] == 2
    assert len(env.db.jobs(("queued",))) == 1 and env.herdr.prompts == []


def test_concurrent_and_repeated_ticks_do_not_duplicate(env):
    spec = Spec("interval", TZ, L("2026-11-20T10:00"), interval_s=H, grace_s=600).validate()
    sid = mk(env, spec, L("2026-11-20T09:00"))
    at = L("2026-11-20T10:00:30")
    errs = []

    def run():
        try:
            Scheduler(DB(env.db.path)).tick(at)  # separate connections, like a second scheduler
        except Exception as e:  # pragma: no cover
            errs.append(e)
    ts = [threading.Thread(target=run) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    Scheduler(env.db).tick(at)
    assert not errs and len(occs(env, sid)) == 1 and len(env.db.jobs()) == 1
    with pytest.raises(sqlite3.IntegrityError):
        env.db.conn().execute("INSERT INTO occurrences(id, schedule_id, task_id, task_revision, schedule_revision,"
                              " scheduled_for, local_label, status, created_at) SELECT 'odup', schedule_id, task_id,"
                              " 1, 1, scheduled_for, 'x', 'queued', 0 FROM occurrences")


def test_restart_resumes_from_persisted_schedule(env):
    spec = Spec("interval", TZ, L("2026-11-20T10:00"), interval_s=H, grace_s=600).validate()
    sid = mk(env, spec, L("2026-11-20T09:00"))
    Scheduler(env.db).tick(L("2026-11-20T10:00:05"))
    db2 = DB(env.db.path)  # controller restart: fresh store connection and scheduler
    s2 = Scheduler(db2)
    s2.tick(L("2026-11-20T10:00:05"))
    s2.tick(L("2026-11-20T10:30"))
    assert len(occs(env, sid)) == 1 and len(env.db.jobs()) == 1
    # 11:00 arrives while the 10:00 work is still unsent in the queue: it is consolidated, not duplicated
    s2.tick(L("2026-11-20T11:00:01"))
    o = occs(env, sid)
    assert len(o) == 1 and o[0]["coalesced"] == 1 and len(env.db.jobs()) == 1
    assert sched(env, sid)["next_fire_utc"] == L("2026-11-20T12:00")


def test_next_occurrence_after_previous_left_queue(env):
    spec = Spec("interval", TZ, L("2026-11-20T10:00"), interval_s=H, grace_s=600).validate()
    sid = mk(env, spec, L("2026-11-20T09:00"))
    Scheduler(env.db).tick(L("2026-11-20T10:00:05"))
    first = occs(env, sid)[0]["job_id"]
    assert env.db.reserve_next() == first
    _mark_sent(env, first)
    Scheduler(DB(env.db.path)).tick(L("2026-11-20T11:00:01"))  # after restart
    o = occs(env, sid)
    assert [x["status"] for x in o] == ["queued", "queued"] and o[1]["coalesced"] == 0
    assert env.db.job(o[1]["job_id"])["status"] == "queued" and len(env.db.jobs()) == 2


def test_dst_gap_does_not_swallow_real_time_mapped_to_same_instant(env):
    # 02:30 does not exist on 2026-03-29; fold=0 maps it onto 03:30 CEST, which is also scheduled.
    spec = Spec("daily", TZ, L("2026-03-28T12:00"), times=("02:30", "03:30"), grace_s=600).validate()
    assert [c.local for c, _ in zip(candidates(spec, L("2026-03-29T00:00")), range(2))] == [
        "2026-03-29 03:30 CEST", "2026-03-30 02:30 CEST"]
    sid = mk(env, spec, L("2026-03-28T12:00"))
    s = Scheduler(env.db)
    t = L("2026-03-29T00:00")
    while t < L("2026-03-29T04:00"):
        s.tick(t)
        t += 60
    o = occs(env, sid)
    assert [x["status"] for x in o] == ["queued"] and o[0]["scheduled_for"] == L("2026-03-29T03:30")
    # out-of-order mapping: a gap time sorts by its real instant
    spec2 = Spec("daily", TZ, L("2026-03-28T12:00"), times=("02:30", "03:15"), grace_s=600).validate()
    got = [c for c, _ in zip(candidates(spec2, L("2026-03-29T00:00")), range(2))]
    assert [c.local for c in got] == ["2026-03-29 03:15 CEST", "2026-03-29 02:30 (inexistente)"]
    assert got[0].utc < got[1].utc


def test_timing_edit_does_not_refire_instant_already_fired(env):
    spec = Spec("interval", TZ, L("2026-11-20T10:00"), interval_s=H, grace_s=600).validate()
    sid = mk(env, spec, L("2026-11-20T09:00"))
    s = Scheduler(env.db)
    s.tick(L("2026-11-20T10:00:01"))
    jid = occs(env, sid)[0]["job_id"]
    env.db.reserve_next()
    _mark_sent(env, jid)
    longer = Spec("interval", TZ, L("2026-11-20T10:00"), interval_s=H, grace_s=1200).validate()
    scheduling.edit(env.db, sid, expected_revision="1.1", rev=rev(), spec=longer, by="ok@example.com",
                    at=L("2026-11-20T10:00:30"))
    assert sched(env, sid)["next_fire_utc"] == L("2026-11-20T11:00")
    s.tick(L("2026-11-20T10:01"))
    assert len(occs(env, sid)) == 1 and occs(env, sid)[0]["coalesced"] == 0


def test_tick_failure_rolls_back_occurrence_job_and_next_fire(env, monkeypatch):
    spec = Spec("interval", TZ, L("2026-11-20T10:00"), interval_s=H, grace_s=600).validate()
    sid = mk(env, spec, L("2026-11-20T09:00"))
    real = env.db.create_job

    def boom(**kw):
        real(**kw)
        raise RuntimeError("crash in the middle of materialising")
    monkeypatch.setattr(env.db, "create_job", boom)
    s = Scheduler(env.db)
    with pytest.raises(RuntimeError):
        s.tick(L("2026-11-20T10:00:05"))
    assert occs(env, sid) == [] and env.db.jobs() == []
    assert sched(env, sid)["next_fire_utc"] == L("2026-11-20T10:00")
    monkeypatch.setattr(env.db, "create_job", real)
    s.tick(L("2026-11-20T10:00:06"))
    assert len(occs(env, sid)) == 1 and len(env.db.jobs()) == 1


def test_cancel_between_prepare_and_send_wins(env):
    jid, _ = env.db.create_job(dedup_key="r" * 20, project_id="demo", agent_id="a1", title="t", instructions="i",
                               criteria=["c"], created_by="ok@example.com")
    env.db.reserve_next()
    orig = env.engine._target_problem
    calls = []

    def hook(job, project, agent):
        calls.append(1)
        if len(calls) == 2:  # the re-check inside send, right before the effect
            assert env.db.cancel(jid, "ok@example.com") == "requested"
        return orig(job, project, agent)
    env.engine._target_problem = hook
    assert env.engine.run(jid, "new")[0] == "done"
    assert env.herdr.prompts == [] and env.db.job(jid)["status"] == "cancelled"
    assert env.db.intent(jid, "send_prompt")["state"] == "planned" and env.db.reservations() == []


def test_real_apscheduler_clock_enqueues_only(env):
    import time as _t
    spec = Spec("once", TZ, _t.time() - 5, grace_s=600).validate()
    sid = mk(env, spec, _t.time())
    woke = []
    s = Scheduler(env.db, on_enqueue=lambda: woke.append(1), tick_s=0.2)
    s.start()
    try:
        assert s.running and until(lambda: len(occs(env, sid)) == 1)
        _t.sleep(0.6)
        assert len(occs(env, sid)) == 1 and len(env.db.jobs()) == 1 and woke == [1]
        assert s.last_error is None and env.herdr.prompts == []  # the clock never talks to Herdr
        jobs = s._aps.get_jobs()
        assert [j.id for j in jobs] == ["orq-tick"]
    finally:
        s.shutdown()


def test_pause_resume_skip_and_cancel(env):
    spec = Spec("interval", TZ, L("2026-11-20T10:00"), interval_s=H, grace_s=600).validate()
    sid = mk(env, spec, L("2026-11-20T09:00"))
    s = Scheduler(env.db)
    s.tick(L("2026-11-20T10:00:01"))
    job1 = occs(env, sid)[0]["job_id"]
    assert scheduling.pause(env.db, sid, "ok@example.com") == "ok"
    s.tick(L("2026-11-20T11:00:01"))
    s.tick(L("2026-11-20T12:00:01"))
    assert len(occs(env, sid)) == 1
    assert env.db.job(job1)["status"] == "queued"  # pausing did not touch the existing work
    assert scheduling.resume(env.db, sid, "ok@example.com", L("2026-11-20T12:30")) == "ok"
    assert sched(env, sid)["next_fire_utc"] == L("2026-11-20T13:00")
    assert scheduling.skip_next(env.db, sid, "ok@example.com") == "ok"
    assert sched(env, sid)["next_fire_utc"] == L("2026-11-20T14:00")
    s.tick(L("2026-11-20T13:00:01"))
    assert [o["status"] for o in occs(env, sid)] == ["queued", "skipped"]
    o1 = occs(env, sid)[0]["id"]
    assert scheduling.cancel_occurrence(env.db, o1, "ok@example.com") == "cancelled"
    assert env.db.job(job1)["status"] == "cancelled"
    s.tick(L("2026-11-20T14:00:01"))
    assert len(occs(env, sid)) == 3 and len(env.db.jobs(("queued",))) == 1


def _mark_sent(env, jid):
    env.db.set_intent(jid, "send_prompt", "done", {"at": 1})
    env.db.update_job(jid, status="running")


def test_edit_supersedes_unsent_pending_keeps_sent_and_uses_new_revision(env):
    spec = Spec("interval", TZ, L("2026-11-20T10:00"), interval_s=H, grace_s=600).validate()
    sid = mk(env, spec, L("2026-11-20T09:00"), instructions="versión 1")
    s = Scheduler(env.db)
    s.tick(L("2026-11-20T10:00:01"))
    sent = occs(env, sid)[0]["job_id"]
    env.db.reserve_next()
    _mark_sent(env, sent)                  # first occurrence is already with the agent
    s.tick(L("2026-11-20T11:00:01"))       # second one waits (agent reserved)
    pending = occs(env, sid)[1]["job_id"]
    assert env.db.job(pending)["status"] == "queued"
    exp = f"1.{sched(env, sid)['revision']}"
    res = scheduling.edit(env.db, sid, expected_revision=exp, rev=rev(instructions="versión 2"), spec=spec,
                          by="ok@example.com", at=L("2026-11-20T11:10"))
    assert res["task_revision"] == 2 and len(res["superseded"]) == 1
    assert env.db.job(sent)["status"] == "running" and env.db.job(sent)["instructions"] == "versión 1"
    assert env.db.job(pending)["status"] == "cancelled"
    assert occs(env, sid)[1]["status"] == "superseded"
    assert scheduling.edit(env.db, sid, expected_revision=exp, rev=rev(instructions="versión 3"), spec=spec,
                           by="ok@example.com", at=L("2026-11-20T11:11")) == {"error": "stale"}
    env.db.release(sent)
    s.tick(L("2026-11-20T12:00:01"))
    new = occs(env, sid)[2]
    assert new["task_revision"] == 2 and env.db.job(new["job_id"])["instructions"] == "versión 2"
    assert env.db.job(sent)["instructions"] == "versión 1"  # the past is not rewritten


def test_timing_edit_keeps_materialised_pending(env):
    spec = Spec("interval", TZ, L("2026-11-20T10:00"), interval_s=H, grace_s=600).validate()
    sid = mk(env, spec, L("2026-11-20T09:00"))
    s = Scheduler(env.db)
    s.tick(L("2026-11-20T10:00:01"))
    pending = occs(env, sid)[0]["job_id"]
    new = Spec("daily", TZ, L("2026-11-20T00:00"), times=("18:00",), grace_s=600).validate()
    res = scheduling.edit(env.db, sid, expected_revision="1.1", rev=rev(), spec=new, by="ok@example.com",
                          at=L("2026-11-20T10:05"))
    assert res["schedule_revision"] == 2 and res["superseded"] == []
    assert env.db.job(pending)["status"] == "queued"
    assert sched(env, sid)["next_fire_utc"] == L("2026-11-20T18:00")


def test_priority_and_dependencies(env):
    dep_job, _ = env.db.create_job(dedup_key="d" * 20, project_id="other", agent_id="a2", title="dep",
                                   instructions="i", criteria=["c"], created_by="ok@example.com")
    dep_task = env.db.job(dep_job)["task_id"]
    env.db.update_job(dep_job, status="failed")
    low = mk(env, Spec("once", TZ, L("2026-11-20T10:00"), grace_s=600), L("2026-11-20T09:00"), key="l" * 20,
             priority=-1)
    high = mk(env, Spec("once", TZ, L("2026-11-20T10:00"), grace_s=600), L("2026-11-20T09:00"), key="h" * 20,
              priority=3, depends_on=[dep_task])
    Scheduler(env.db).tick(L("2026-11-20T10:00:01"))
    jl, jh = occs(env, low)[0]["job_id"], occs(env, high)[0]["job_id"]
    assert env.db.reserve_next() == jl  # high priority is blocked by its failed dependency
    assert "dependencias" in env.db.job(jh)["status_detail"]
    env.db.release(jl)
    env.db.update_job(jl, status="succeeded")
    env.db.update_job(dep_job, status="succeeded")
    assert env.db.reserve_next() == jh


def test_scheduled_job_runs_through_dispatcher_engine(env):
    sid = mk(env, Spec("once", TZ, L("2026-11-20T10:00"), grace_s=600), L("2026-11-20T09:00"))
    Scheduler(env.db).tick(L("2026-11-20T10:00:01"))
    jid = occs(env, sid)[0]["job_id"]
    env.herdr.on_prompt = lambda n, t: write_result(env, jid, met=(True,))
    d = Dispatcher(env.db, env.engine, 0.01)
    d.start()
    assert until(lambda: env.db.job(jid)["status"] == "succeeded")
    d.stop()
    j = env.db.job(jid)
    assert len(env.herdr.prompts) == 1 and j["attempts"] == 1 and j["occurrence_id"] == occs(env, sid)[0]["id"]
    assert env.db.intent(jid, "send_prompt")["detail"]["herdr_socket"] == FakeHerdr.socket


def _pinned(env, conv="conv-1"):
    env.herdr.agents["orq-a1-demo"] = {"name": "orq-a1-demo", "agent_status": "idle", "pane_id": "w1:p1",
                                       "terminal_id": "t1", "workspace_id": "w1"}
    env.herdr.conversations["w1:p1"] = {"id": conv, "source": "codex-rollout"}
    return {"mode": "pinned", "herdr_socket": FakeHerdr.socket, "herdr_name": "orq-a1-demo", "pane_id": "w1:p1",
            "terminal_id": "t1", "conversation_id": "conv-1"}


def test_conversation_change_blocks_without_sending_then_recheck(env):
    target = _pinned(env, conv="conv-2")  # agent now has another conversation
    sid = mk(env, Spec("once", TZ, L("2026-11-20T10:00"), grace_s=600), L("2026-11-20T09:00"), target=target)
    Scheduler(env.db).tick(L("2026-11-20T10:00:01"))
    jid = occs(env, sid)[0]["job_id"]
    env.db.reserve_next()
    outcome, iid, value = env.engine.run(jid, "new")
    assert outcome == "interrupted" and value["kind"] == "target_changed" and "conversación" in value["question"]
    assert env.herdr.prompts == [] and env.herdr.created == []
    assert env.db.job(jid)["status"] == "needs_decision"
    env.herdr.conversations["w1:p1"] = {"id": "conv-1", "source": "codex-rollout"}
    env.herdr.on_prompt = lambda n, t: write_result(env, jid, met=(True,))
    env.engine.run(jid, "answer", {"choice": "recheck", "by": "ok@example.com"})
    assert env.db.job(jid)["status"] == "succeeded" and len(env.herdr.prompts) == 1


def test_pinned_destination_gone_or_changed_terminal_blocks(env):
    target = _pinned(env)
    env.herdr.agents.pop("orq-a1-demo")
    jid, _ = env.db.create_job(dedup_key="p" * 20, project_id="demo", agent_id="a1", title="t", instructions="i",
                               criteria=["c"], created_by="ok@example.com", target=target)
    env.db.reserve_next()
    outcome, _, value = env.engine.run(jid, "new")
    assert outcome == "interrupted" and "ya no existe" in value["question"]
    assert env.herdr.created == [] and env.herdr.prompts == []  # no silent new session
    _pinned(env)
    env.herdr.agents["orq-a1-demo"]["terminal_id"] = "t9"
    outcome, _, value = env.engine.run(jid, "answer", {"choice": "recheck", "by": "ok@example.com"})
    assert outcome == "interrupted" and "terminal" in value["question"]
    env.engine.run(jid, "answer", {"choice": "cancel", "by": "ok@example.com"})
    assert env.db.job(jid)["status"] == "cancelled" and env.db.reservations() == []


def test_scheduled_uncertain_send_stays_visible_after_restart(env):
    sid = mk(env, Spec("once", TZ, L("2026-11-20T10:00"), grace_s=600), L("2026-11-20T09:00"))
    Scheduler(env.db).tick(L("2026-11-20T10:00:01"))
    jid = occs(env, sid)[0]["job_id"]
    env.db.reserve_next()
    env.faults.path.write_text(json.dumps({"crash_before_send": True}))
    with pytest.raises(SimulatedCrash):
        env.engine.run(jid, "new")
    d = Dispatcher(env.db, env.new_engine(), 0.01)
    d.recover()
    assert until(lambda: env.db.job(jid)["status"] == "needs_decision" and not d.busy(jid))
    assert json.loads(env.db.job(jid)["decision_json"])["kind"] == "uncertain_send"
    assert env.herdr.prompts == [] and env.db.intent(jid, "send_prompt")["state"] == "uncertain"
    Scheduler(DB(env.db.path)).tick(L("2026-11-20T10:05"))
    assert len(occs(env, sid)) == 1  # the restart does not re-materialise the occurrence


def test_migration_from_v0_keeps_data_and_backs_up(tmp_path):
    p = tmp_path / "app.sqlite"
    c = sqlite3.connect(p)
    c.executescript(SCHEMA_V0)
    c.execute("INSERT INTO jobs(id, dedup_key, project_id, agent_id, title, instructions, criteria_json, nonce,"
              " status, created_by, created_at, updated_at) VALUES ('jabcdef0123','k','demo','a1','t','i','[\"c\"]',"
              "'n','succeeded','u@x',1,1)")
    c.commit()
    c.close()
    db = DB(p)
    assert db.one("PRAGMA user_version")[0] == SCHEMA_VERSION
    j = db.job("jabcdef0123")
    assert j["status"] == "succeeded" and j["task_id"] == "tabcdef0123" and j["task_revision"] == 1
    assert db.task_revision("tabcdef0123")["instructions"] == "i"
    assert list((tmp_path / "backups").glob("app-v0-*.sqlite"))
    DB(p)  # idempotent
    assert db.one("SELECT count(*) n FROM tasks")["n"] == 1


# ------------------------------------------------------------------- web flow
from starlette.testclient import TestClient  # noqa: E402

from orchestrator.web import create_app  # noqa: E402

HDR = {"host": "h.example:9443", "tailscale-user-login": "ok@example.com", "origin": "https://h.example:9443"}


def test_web_preview_create_pause_edit(env):
    clock = [L("2026-11-20T09:00")]
    sch = Scheduler(env.db, clock=lambda: clock[0])
    app = create_app(env.cfg, env.db, Dispatcher(env.db, env.engine, 0.01), env.herdr, b"s" * 32, sch,
                     clock=lambda: clock[0])
    c = TestClient(app, client=("127.0.0.1", 5000))
    page = c.get("/schedules/new", headers=HDR).text
    tok = page.split('name="csrf" value="')[1].split('"')[0]
    key = page.split('name="request_key" value="')[1].split('"')[0]
    data = {"csrf": tok, "request_key": key, "title": "Diario", "project": "demo", "agent": "a1",
            "target_mode": "managed", "priority": "0", "instructions": "escribe x", "criteria": "c1\nc2",
            "kind": "daily", "tz": TZ, "times": "09:30", "start": "", "end": "", "grace_min": "15"}
    r = c.post("/schedules/preview", headers=HDR, data=data)
    assert r.status_code == 200 and "2026-11-20 09:30 CET" in r.text and "08:30 UTC" in r.text
    assert c.post("/schedules", headers=HDR, data={**data, "csrf": "bad", "activate": "1"}).status_code == 403
    r = c.post("/schedules", headers=HDR, data={**data, "activate": "1"}, follow_redirects=False)
    assert r.status_code == 303
    sid = r.headers["location"].split("/")[-1]
    r2 = c.post("/schedules", headers=HDR, data={**data, "activate": "1"}, follow_redirects=False)
    assert r2.headers["location"] == f"/schedules/{sid}?dup=1"
    assert env.db.one("SELECT count(*) n FROM schedules")["n"] == 1
    assert json.loads(env.db.task_revision(sched(env, sid)["task_id"])["criteria_json"]) == ["c1", "c2"]
    detail = c.get(f"/schedules/{sid}", headers=HDR).text
    assert "Europe/Madrid" in detail and "2026-11-20 09:30 CET" in detail
    assert c.post(f"/schedules/{sid}/action/pause", headers=HDR, data={"csrf": tok},
                  follow_redirects=False).status_code == 303
    assert sched(env, sid)["state"] == "paused"
    clock[0] = L("2026-11-20T09:31")
    sch.tick()
    assert occs(env, sid) == []
    edit = {**data, "sid": sid, "times": "10:00", "expected_revision": "1.1"}
    r = c.post(f"/schedules/{sid}/edit", headers=HDR, data=edit, follow_redirects=False)
    assert r.status_code == 303 and sched(env, sid)["revision"] == 2
    assert c.post(f"/schedules/{sid}/edit", headers=HDR, data=edit).status_code == 409
    assert c.post(f"/schedules/{sid}/action/resume", headers=HDR, data={"csrf": tok},
                  follow_redirects=False).status_code == 303
    clock[0] = L("2026-11-20T10:00:02")
    sch.tick()
    assert [o["status"] for o in occs(env, sid)] == ["queued"]
    assert c.get("/schedules", headers=HDR).status_code == 200
    jid = occs(env, sid)[0]["job_id"]
    assert sid in c.get(f"/jobs/{jid}", headers=HDR).text

def test_conversation_prefers_herdr_agent_session_then_proc():
    from orchestrator.herdr import Herdr
    h = Herdr("/nonexistent/herdr", "/nonexistent.sock", 1)
    info = {"pane_id": "w0:p0", "agent_session": {"kind": "id", "source": "herdr:droid", "value": "abc-1"}}
    assert h.conversation_of("w0:p0", info) == {"id": "abc-1", "source": "herdr:droid"}
    # no session reported (Codex on Herdr 0.9.5) and no process with that pane: unidentified
    assert h.conversation_of("zz:none", {"pane_id": "zz:none", "agent_session": None}) is None


# ------------------------------------------------- edit identity / form restore
import html as _html  # noqa: E402
import re as _re  # noqa: E402


def _fields(page):
    """What a browser would submit from the first POST form of a page: (action, [(name, value)])."""
    m = _re.search(r'<form method="post" action="(/schedules[^"]*)"[^>]*>(.*?)</form>', page, _re.S)
    body, out = m.group(2), []
    for a in _re.findall(r"<input([^>]*)>", body):
        name = _re.search(r'name="([^"]+)"', a)
        if not name:
            continue
        typ = (_re.search(r'type="([^"]+)"', a) or [None, "text"])[1]
        val = _re.search(r'value="([^"]*)"', a)
        if typ in ("radio", "checkbox") and " checked" not in a:
            continue
        out.append((name.group(1), val.group(1) if val else ""))
    out += _re.findall(r'<textarea[^>]*name="([^"]+)"[^>]*>(.*?)</textarea>', body, _re.S)
    for name, attrs, opts in _re.findall(r'<select[^>]*name="([^"]+)"([^>]*)>(.*?)</select>', body, _re.S):
        if "disabled" not in attrs:
            options = _re.findall(r'<option value="([^"]*)"([^>]*)>', opts)
            chosen = [v for v, o in options if "selected" in o]
            if not chosen and options and "multiple" not in attrs:
                chosen = [options[0][0]]  # a single select submits its first option
            out += [(name, v) for v in chosen]
    return m.group(1), [(k, _html.unescape(v)) for k, v in out]


def _d(pairs):
    out = {}
    for k, v in pairs:
        out.setdefault(k, []).append(v)
    return out


def _set(fields, key, value):
    return [(k, value if k == key else v) for k, v in fields]


def _client(env, at):
    clock = [at]
    app = create_app(env.cfg, env.db, Dispatcher(env.db, env.engine, 0.01), env.herdr, b"s" * 32,
                     Scheduler(env.db, clock=lambda: clock[0]), clock=lambda: clock[0])
    return TestClient(app, client=("127.0.0.1", 5000)), clock


def _snapshot(env, sid):
    s = sched(env, sid)
    t = env.db.task(s["task_id"])
    return {"task_rev": t["revision"], "sched_rev": s["revision"], "state": s["state"], "next": s["next_fire_utc"],
            "spec": s["spec_json"], "title": env.db.task_revision(s["task_id"])["title"],
            "occ": [(o["id"], o["status"], o["job_id"]) for o in occs(env, sid)],
            "jobs": [(j["id"], j["status"]) for j in env.db.jobs()],
            "events": env.db.one("SELECT count(*) n FROM events WHERE schedule_id=?", (sid,))["n"]}


def _sched_with_pending(env):
    spec = Spec("interval", TZ, L("2026-11-20T10:00"), interval_s=H, grace_s=600).validate()
    sid = mk(env, spec, L("2026-11-20T09:00"), title="base")
    Scheduler(env.db).tick(L("2026-11-20T10:00:01"))  # one unsent pending occurrence that a stale edit must not touch
    return sid


def test_two_tabs_stale_edit_is_rejected_at_preview_and_save(env):
    sid = _sched_with_pending(env)
    c, _ = _client(env, L("2026-11-20T10:05"))
    _, tab_a = _fields(c.get(f"/schedules/{sid}/edit", headers=HDR).text)
    _, tab_b = _fields(c.get(f"/schedules/{sid}/edit", headers=HDR).text)
    assert dict(tab_a)["base_revision"] == dict(tab_b)["base_revision"] == "1.1"
    # tab B previews before A saves: its confirmation form keeps B's base, not whatever is current later
    pb = c.post("/schedules/preview", headers=HDR, data=_d(_set(tab_b, "title", "B")))
    assert pb.status_code == 200 and pb.headers["cache-control"] == "private, no-cache"
    _, save_b = _fields(pb.text)
    assert dict(save_b)["expected_revision"] == "1.1"
    # tab A previews and saves normally
    act, save_a = _fields(c.post("/schedules/preview", headers=HDR, data=_d(_set(tab_a, "title", "A"))).text)
    assert act == f"/schedules/{sid}/edit"
    r = c.post(act, headers=HDR, data=_d(save_a), follow_redirects=False)
    assert r.status_code == 303
    after_a = _snapshot(env, sid)
    assert after_a["title"] == "A" and after_a["task_rev"] == 2
    assert [o[1] for o in after_a["occ"]] == ["superseded"]  # A's revision replaced the unsent pending one
    # B's stale confirmation is rejected and changes nothing
    r = c.post(f"/schedules/{sid}/edit", headers=HDR, data=_d(save_b))
    assert r.status_code == 409 and "revisión anterior" in r.text and "Versión vigente: 2.1" in r.text
    assert _snapshot(env, sid) == after_a
    # B previewing again with the form it opened is rejected too: the conflict is shown, nothing saved
    r = c.post("/schedules/preview", headers=HDR, data=_d(_set(tab_b, "title", "B2")))
    assert r.status_code == 409 and 'value="B2"' in r.text and "Abrir la versión actual" in r.text
    assert _snapshot(env, sid) == after_a
    # a preview without a base revision is never "upgraded" to the current one
    r = c.post("/schedules/preview", headers=HDR, data=_d([(k, v) for k, v in tab_b if k != "base_revision"]))
    assert r.status_code == 409 and _snapshot(env, sid) == after_a


def test_stale_edit_with_timing_change_keeps_pending_occurrences(env):
    sid = _sched_with_pending(env)
    before = _snapshot(env, sid)
    new = Spec("daily", TZ, L("2026-11-20T00:00"), times=("18:00",), grace_s=600).validate()
    assert scheduling.edit(env.db, sid, expected_revision="0.1", rev=rev(title="x"), spec=new, by="u@x",
                           at=L("2026-11-20T10:05")) == {"error": "stale"}
    assert _snapshot(env, sid) == before


def test_concurrent_edits_from_same_base_only_one_wins(env):
    sid = _sched_with_pending(env)
    spec = Spec.from_json(sched(env, sid)["spec_json"])
    results, barrier = [], threading.Barrier(4)

    def run(i):
        db = DB(env.db.path)
        barrier.wait()
        results.append(scheduling.edit(db, sid, expected_revision="1.1", rev=rev(title=f"t{i}"), spec=spec,
                                       by="u@x", at=L("2026-11-20T10:05")))
    ts = [threading.Thread(target=run, args=(i,)) for i in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sum(1 for r in results if "error" not in r) == 1 and sum(r.get("error") == "stale" for r in results) == 3
    assert env.db.task(sched(env, sid)["task_id"])["revision"] == 2


def test_normal_edit_and_back_to_form_keep_values_and_identity(env):
    sid = _sched_with_pending(env)
    c, _ = _client(env, L("2026-11-20T10:05"))
    page = c.get(f"/schedules/{sid}/edit", headers=HDR)
    assert page.headers["cache-control"] == "private, no-cache"
    assert 'data-draft="edit:' + sid + '"' in page.text and 'data-base="1.1"' in page.text
    _, f = _fields(page.text)
    f = _set(_set(f, "instructions", "nuevas\ninstrucciones"), "times", "")
    p = c.post("/schedules/preview", headers=HDR, data=_d(f))
    _, conf = _fields(p.text)
    # "Volver a editar" (formaction=/schedules/form) brings back the same values, base and request key
    back = c.post("/schedules/form", headers=HDR, data=_d(conf))
    assert back.status_code == 200 and back.headers["cache-control"] == "private, no-cache"
    _, again = _fields(back.text)
    d, d0 = dict(again), dict(f)
    for k in ("title", "instructions", "criteria", "kind", "interval_n", "interval_unit", "tz", "grace_min",
              "request_key", "base_revision", "agent", "project"):
        assert d[k] == d0[k], k
    act, conf2 = _fields(c.post("/schedules/preview", headers=HDR, data=_d(again)).text)
    r = c.post(act, headers=HDR, data=_d(conf2), follow_redirects=False)
    assert r.status_code == 303
    assert env.db.task_revision(sched(env, sid)["task_id"])["instructions"] == "nuevas\ninstrucciones"
    # replaying that confirmation (Back/Forward then submit again) is a stale edit, not a second revision
    assert c.post(act, headers=HDR, data=_d(conf2)).status_code == 409
    assert env.db.task(sched(env, sid)["task_id"])["revision"] == 2
    detail = c.get(f"/schedules/{sid}", headers=HDR)
    assert detail.headers["cache-control"] == "no-store" and 'data-saved-revision="2.1"' in detail.text


def test_create_back_to_form_keeps_request_key_and_replay_is_deduplicated(env):
    c, _ = _client(env, L("2026-11-20T09:00"))
    page = c.get("/schedules/new", headers=HDR)
    assert page.headers["cache-control"] == "private, no-cache" and 'data-draft="new"' in page.text
    _, f = _fields(page.text)
    f = _set(_set(_set(_set(f, "title", "Nueva"), "instructions", "x"), "criteria", "c1"), "run_at", "2026-11-20T12:00")
    _, conf = _fields(c.post("/schedules/preview", headers=HDR, data=_d(f)).text)
    _, again = _fields(c.post("/schedules/form", headers=HDR, data=_d(conf)).text)
    assert dict(again)["request_key"] == dict(f)["request_key"] and dict(again)["run_at"] == "2026-11-20T12:00"
    act, conf = _fields(c.post("/schedules/preview", headers=HDR, data=_d(again)).text)
    conf = [*conf, ("activate", "0")]
    r1 = c.post(act, headers=HDR, data=_d(conf), follow_redirects=False)
    r2 = c.post(act, headers=HDR, data=_d(conf), follow_redirects=False)  # restored page submitted again
    sid = r1.headers["location"].split("/")[-1]
    assert r2.headers["location"] == f"/schedules/{sid}?dup=1"
    assert env.db.one("SELECT count(*) n FROM schedules")["n"] == 1
    assert f'data-saved-key="{dict(f)["request_key"]}"' in c.get(f"/schedules/{sid}", headers=HDR).text
