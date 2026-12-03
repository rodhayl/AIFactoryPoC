"""Independent receipt-to-terminal races. All Herdr operations are in-memory fakes."""
import json
import time
import pytest
from test_orchestrator import env, submit, write_result  # noqa: F401
from orchestrator import engine as engine_mod


@pytest.fixture(autouse=True)
def virtual_capture_time(env, monkeypatch):
    clock=[0.0]
    monkeypatch.setattr(engine_mod.time, "monotonic", lambda:clock[0])
    monkeypatch.setattr(engine_mod, "FINAL_OUTPUT_WAIT_S", 4.0, raising=False)
    monkeypatch.setattr(engine_mod, "FINAL_OUTPUT_QUIET_S", 0.02, raising=False)
    def advance(seconds): clock[0]+=seconds
    env.engine.sleep=advance


def setup_running(e):
    jid,_=submit(e)
    assert e.db.reserve_next()==jid
    name=e.cfg.agents['a1'].herdr_name('demo')
    info={'name':name,'pane_id':'w1:p1','terminal_id':'terminal-original','workspace_id':'w1','agent_status':'working'}
    e.herdr.agents[name]=info
    e.herdr.conversations['w1:p1']={'id':'conversation-original','source':'synthetic'}
    e.db.set_intent(jid,'send_prompt','done',{'at':time.time(),'herdr_socket':e.herdr.socket,'herdr_name':name,
        'pane_id':'w1:p1','terminal_id':'terminal-original','conversation':{'id':'conversation-original','source':'synthetic'},'attempt':1})
    e.db.update_job(jid,status='running',sent_at=time.time(),attempts=1,output_text='EARLIER_SAFE_CAPTURE')
    write_result(e,jid)
    return jid,name


def finish(e,jid):
    outcome=e.engine.n_monitor({'job_id':jid})
    assert outcome['route']=='finalize' and outcome['outcome']=='succeeded'
    e.engine.n_finalize({'job_id':jid,**outcome})
    result=e.db.job(jid)
    assert result['status']=='succeeded' and json.loads(result['result_json'])['ok'] is True
    assert not e.herdr.prompts
    return result


def test_late_output_is_collected_before_releasing_reservation_to_next_job(env):
    jid,name=setup_running(env)
    next_id,_=submit(env,key='second'*5)
    original_get=env.herdr.agent_get
    polls=0
    reads=[]
    def get(name,**kwargs):
        nonlocal polls
        polls+=1
        assert env.db.reserve_next() is None
        if polls>=3: env.herdr.agents[name]['agent_status']='done'
        return original_get(name)
    def read(name,*args,**kwargs):
        assert env.db.reserve_next() is None
        text='FINAL_LITERAL_SUM=5' if polls>=3 else 'EARLY_WORKING_SCREEN'
        reads.append(text)
        return text
    env.herdr.agent_get=get;env.herdr.agent_read=read
    result=finish(env,jid)
    assert result['output_text']=='FINAL_LITERAL_SUM=5'
    assert env.db.reserve_next()==next_id
    assert len(reads)>=2


@pytest.mark.parametrize('change',['terminal','conversation','reservation'])
def test_destination_or_reservation_change_during_read_never_persists_foreign_text(env,change):
    jid,name=setup_running(env)
    env.herdr.agents[name]['agent_status']='done'
    next_id,_=submit(env,key='other'*5)
    def read(name,*args,**kwargs):
        if change=='terminal': env.herdr.agents[name]['terminal_id']='terminal-replaced'
        elif change=='conversation': env.herdr.conversations['w1:p1']={'id':'conversation-replaced','source':'synthetic'}
        else:
            with env.db.tx() as c: env.db.release(jid,c)
            env.db.reserve_next()
        return 'FOREIGN_RESPONSE_MUST_NOT_BECOME_EVIDENCE'
    env.herdr.agent_read=read
    result=finish(env,jid)
    assert result['output_text']=='EARLIER_SAFE_CAPTURE'
    assert 'FOREIGN_RESPONSE' not in (result['output_text'] or '')
    assert json.loads(result['result_json'])['ok'] is True


def test_already_terminal_checkpoint_is_not_recaptured_from_reused_agent(env):
    jid,name=setup_running(env)
    env.db.update_job(jid,status='succeeded',result_json='{"ok":true}',finished_at=time.time())
    with env.db.tx() as c: env.db.release(jid,c)
    env.herdr.agents[name]['terminal_id']='reused'
    def forbidden(*args,**kwargs): raise AssertionError('terminal job must not read live agent')
    env.herdr.agent_get=forbidden;env.herdr.agent_read=forbidden
    before=dict(env.db.job(jid))
    env.engine.n_finalize({'job_id':jid,'outcome':'succeeded','reason':'recover'})
    assert dict(env.db.job(jid))==before
