"""Real graph recovery of unsafe pre-upgrade cancellation; inert recipient."""
import json
import re

import pytest
from langgraph.types import interrupt

from orchestrator.dispatcher import Dispatcher
from orchestrator.engine import Engine
from orchestrator.herdr import HerdrError
from test_orchestrator import env, submit, SimulatedCrash, write_result  # noqa: F401
from test_workspace import client, HDR


def uncertain(env, monkeypatch):
    jid, _ = submit(env)
    assert env.db.reserve_next() == jid
    env.faults.path.write_text(json.dumps({"crash_after_send": True}))
    with pytest.raises(SimulatedCrash):
        env.engine.run(jid, "new")
    assert len(env.herdr.prompts) == 1
    original_read = env.herdr.agent_read
    def unavailable(*a, **kw):
        raise HerdrError("read_unavailable", "inert lost ACK and evidence")
    monkeypatch.setattr(env.herdr, "agent_read", unavailable)
    eng = env.new_engine()
    outcome, iid, value = eng.run(jid, "recover")
    assert outcome == "interrupted" and value["kind"] == "uncertain_send"
    Dispatcher(env.db, eng, 1)._park(jid, iid, value)
    return jid, eng, iid, value, original_read


def held(env):
    return [dict(x) for x in env.db.reservations()]


def test_uncertain_cancel_hidden_and_rejected_even_in_retained_old_choice(env, monkeypatch):
    jid, eng, iid, value, _ = uncertain(env, monkeypatch)
    assert "cancel" not in value["choices"]
    # Old parked decision is kept as evidence, not trusted as current authority.
    value["choices"].append("cancel")
    Dispatcher(env.db, eng, 1)._park(jid, iid, value)
    before = list(env.db.conn().iterdump())
    c, inert = client(env)
    page = c.get("/jobs/"+jid, headers=HDR)
    assert page.status_code == 200 and 'value="cancel"' not in page.text
    assert env.db.record_decision(decision_id="old-form", job_id=jid, interrupt_id=iid,
                                  choice="cancel", by="qa") == "invalid"
    token = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    response = c.post("/jobs/"+jid+"/decide", headers=HDR,
                      data={"csrf": token, "decision_key": "legacy-cancel-post-12345", "interrupt_id": iid, "choice": "cancel"})
    assert response.status_code == 409
    assert list(env.db.conn().iterdump()) == before and not inert.launches
    assert len(env.herdr.prompts) == 1 and held(env)


def test_preupgrade_persisted_cancel_becomes_real_interrupt_and_recheck_recovers(env, monkeypatch):
    jid, eng, iid, value, original_read = uncertain(env, monkeypatch)
    env.db.conn().execute("INSERT INTO decisions(id,job_id,interrupt_id,choice,decided_by,at) VALUES (?,?,?,?,?,?)",
                          ("legacy", jid, iid, "cancel", "qa", 1))
    env.db.update_job(jid, status="resuming")
    before = held(env)
    d = Dispatcher(env.db, eng, 1)
    d._run(jid, "answer", {"choice": "cancel", "by": "qa", "decision_id": "legacy"})
    assert env.db.job(jid)["status"] == "needs_decision"
    assert eng.state(jid).interrupts[0].value["kind"] == "cancellation_unverified"
    assert env.db.pending_decision(jid) is None  # consumed, not replayed forever
    assert held(env) == before and len(env.herdr.prompts) == 1
    # Restart parks the actual new interrupt, with the same owner.
    restarted = env.new_engine()
    Dispatcher(env.db, restarted, 1)._recover_job(env.db.job(jid))
    assert env.db.job(jid)["status"] == "needs_decision" and held(env) == before
    monkeypatch.setattr(env.herdr, "agent_read", original_read)
    write_result(env, jid)
    d = Dispatcher(env.db, restarted, 1)
    d._run(jid, "answer", {"choice": "recheck", "by": "qa"})
    assert env.db.job(jid)["status"] == "succeeded"
    assert len(env.herdr.prompts) == 1 and not held(env)


class LegacyFinalizeCrash(Engine):
    def n_resolve_uncertain(self, s):
        answer = interrupt({"kind": "uncertain_send", "job_id": s["job_id"],
                            "question": "Legacy fixture", "choices": ["recheck", "cancel"]})
        return {"route": "finalize", "outcome": "cancelled", "reason": "Legacy cancel"}
    def n_finalize(self, s):
        raise SimulatedCrash("checkpoint before old finalizer")


@pytest.mark.parametrize("retained", ["uncertain", "done", "missing", "planned_with_sent_at"])
def test_retained_finalize_checkpoint_cannot_cancel_sent_or_unknown_job(env, monkeypatch, retained):
    jid, eng, iid, value, _ = uncertain(env, monkeypatch)
    legacy = LegacyFinalizeCrash(env.cfg, env.db, env.herdr, env.faults, eng.graph.checkpointer, sleep=env.engine.sleep)
    with pytest.raises(SimulatedCrash):
        legacy.run(jid, "answer", {"choice": "cancel", "by": "qa"})
    assert legacy.state(jid).next == ("finalize",)
    if retained == "missing":
        env.db.conn().execute("DELETE FROM intents WHERE job_id=? AND kind='send_prompt'", (jid,))
    else:
        env.db.set_intent(jid, "send_prompt", "planned" if retained == "planned_with_sent_at" else retained, {"preserve": True})
    before = held(env)
    saved_intents = [dict(x) for x in env.db.intents(jid)]
    saved_at = env.db.job(jid)["sent_at"]
    restarted = env.new_engine()
    outcome, iid2, value2 = restarted.run(jid, "recover")
    assert outcome == "interrupted" and value2["kind"] == "cancellation_unverified"
    Dispatcher(env.db, restarted, 1)._park(jid, iid2, value2)
    assert env.db.job(jid)["status"] == "needs_decision"
    assert env.db.job(jid)["sent_at"] == saved_at
    assert [dict(x) for x in env.db.intents(jid)] == saved_intents
    assert held(env) == before and len(env.herdr.prompts) == 1
    assert not env.db.rows("SELECT * FROM events WHERE job_id=? AND kind='cancelled'", (jid,))
    if retained in ("missing", "planned_with_sent_at"):
        outcome, _, again = restarted.run(jid, "answer", {"choice": "recheck", "by": "qa"})
        assert outcome == "interrupted" and again["kind"] == "cancellation_unverified"
        assert held(env) == before and len(env.herdr.prompts) == 1


def test_legitimate_target_cancel_remains_available_and_finalizes(env):
    jid, _ = submit(env)
    env.db.update_job(jid, target_json=json.dumps({"mode": "pinned", "herdr_name": "orq-a1-demo", "terminal_id": "gone",
                                                 "conversation_id": "old", "herdr_socket": env.herdr.socket}))
    assert env.db.reserve_next() == jid
    eng = env.new_engine()
    outcome, iid, value = eng.run(jid, "new")
    assert outcome == "interrupted" and value["kind"] == "target_changed"
    assert "cancel" in value["choices"]
    Dispatcher(env.db, eng, 1)._park(jid, iid, value)
    assert env.db.record_decision(decision_id="valid-target-cancel", job_id=jid, interrupt_id=iid,
                                  choice="cancel", by="qa") == "ok"
    eng.run(jid, "answer", {"choice": "cancel", "by": "qa"})
    assert env.db.job(jid)["status"] == "cancelled" and not held(env)
    assert env.db.intent(jid, "send_prompt")["state"] == "planned"
    assert not env.herdr.prompts


def test_target_change_cancel_revalidated_if_send_evidence_appears(env):
    jid, _ = submit(env)
    env.db.update_job(jid, target_json=json.dumps({"mode": "pinned", "herdr_name": "missing", "terminal_id": "gone"}))
    assert env.db.reserve_next() == jid
    eng = env.new_engine()
    outcome, iid, value = eng.run(jid, "new")
    assert outcome == "interrupted" and value["kind"] == "target_changed"
    Dispatcher(env.db, eng, 1)._park(jid, iid, value)
    env.db.set_intent(jid, "send_prompt", "uncertain", {"at": 1, "preserve": True})
    env.db.update_job(jid, sent_at=1)
    before = list(env.db.conn().iterdump())
    assert env.db.record_decision(decision_id="changed-target-cancel", job_id=jid, interrupt_id=iid,
                                  choice="cancel", by="qa") == "invalid"
    assert list(env.db.conn().iterdump()) == before
    reserved = held(env)
    # A response persisted before upgrade cannot bypass the finalizer either.
    outcome, _, pending = eng.run(jid, "answer", {"choice": "cancel", "by": "qa"})
    assert outcome == "interrupted" and pending["kind"] == "cancellation_unverified"
    assert held(env) == reserved and not env.herdr.prompts


class CancelAfterAttempt(Engine):
    cancel_at = 1

    def n_prepare(self, s):
        jid = s['job_id']
        if self.db.job(jid)['attempts'] == self.cancel_at:
            self.cancel_result = self.db.cancel(jid, 'qa')
            # Also exercise a stale pre-upgrade transition, even if the public
            # cancellation was rejected: finalizer must independently retain it.
            return {'route': 'finalize', 'outcome': 'cancelled', 'reason': 'Legacy cancellation after retry'}
        return super().n_prepare(s)


@pytest.mark.parametrize('reject_new_attempt', [False, True])
def test_resend_authorization_does_not_erase_previous_uncertain_attempt(env, monkeypatch, reject_new_attempt):
    jid, eng, _, _, _ = uncertain(env, monkeypatch)
    before = held(env)
    replacement = CancelAfterAttempt(env.cfg, env.db, env.herdr, env.faults, eng.graph.checkpointer, sleep=env.engine.sleep)
    if reject_new_attempt:
        replacement.cancel_at = 2
        env.faults.path.write_text('{}')
        env.herdr.agents['orq-a1-demo']['agent_status'] = 'idle'
        def reject(*args, **kwargs):
            raise HerdrError('agent_blocked', 'inert rejection before writing')
        monkeypatch.setattr(env.herdr, 'agent_prompt', reject)
    outcome, iid, value = replacement.run(jid, 'answer', {'choice': 'resend', 'by': 'qa'})
    assert outcome == 'interrupted' and value['kind'] == 'cancellation_unverified'
    Dispatcher(env.db, replacement, 1)._park(jid, iid, value)
    assert replacement.cancel_result == 'not_cancellable'
    assert env.db.job(jid)['attempts'] == (2 if reject_new_attempt else 1)
    assert env.db.rejected_attempts(jid) == (1 if reject_new_attempt else 0)
    assert env.db.intent(jid, 'send_prompt')['state'] == 'planned'
    assert env.db.job(jid)['sent_at'] is None
    assert held(env) == before and len(env.herdr.prompts) == 1
    outcome, _, again = replacement.run(jid, 'answer', {'choice': 'recheck', 'by': 'qa'})
    assert outcome == 'interrupted' and again['kind'] == 'cancellation_unverified'
    assert held(env) == before and len(env.herdr.prompts) == 1


@pytest.mark.parametrize('rejections', [1, 2])
def test_proved_prewrite_rejections_remain_cancellable(env, monkeypatch, rejections):
    jid, _ = submit(env)
    assert env.db.reserve_next() == jid
    def reject(*args, **kwargs):
        raise HerdrError('agent_blocked', 'inert rejection before writing')
    monkeypatch.setattr(env.herdr, 'agent_prompt', reject)
    eng = CancelAfterAttempt(env.cfg, env.db, env.herdr, env.faults, env.engine.graph.checkpointer, sleep=env.engine.sleep)
    eng.cancel_at = rejections
    outcome, _, _ = eng.run(jid, 'new')
    assert outcome == 'done' and eng.cancel_result == 'requested'
    assert env.db.job(jid)['status'] == 'cancelled'
    assert env.db.job(jid)['attempts'] == env.db.rejected_attempts(jid) == rejections
    assert not held(env) and not env.herdr.prompts
