"""Synthetic clock and Herdr double: receipt arrival is not final terminal output."""
import json
from types import SimpleNamespace
import pytest

from orchestrator import engine as engine_mod
from orchestrator.engine import check_result
from orchestrator.herdr import Herdr, HerdrError, HerdrTimeout
from orchestrator.reviews import source_identity
from test_orchestrator import env, submit, write_result
from test_workspace import client, HDR


@pytest.fixture
def capture(env,monkeypatch):
    jid,_=submit(env);assert env.db.reserve_next()==jid
    name='orq-a1-demo'
    info={'name':name,'agent_status':'working','pane_id':'p','terminal_id':'t'}
    env.herdr.agents[name]=info;env.herdr.conversations['p']={'id':'conversation-1'}
    detail={'herdr_name':name,'herdr_socket':env.herdr.socket,'pane_id':'p','terminal_id':'t','conversation':{'id':'conversation-1'}}
    env.db.set_intent(jid,'send_prompt','done',detail)
    env.db.update_job(jid,status='running',output_text='previous own output',output_at=1)
    write_result(env,jid)
    env.db.update_job(jid,result_json=json.dumps(check_result(env.db.job(jid),env.cfg.projects['demo'])))
    state=SimpleNamespace(env=env,jid=jid,name=name,info=info,clock=0,reads=[],gets=[],on_get=None,on_read=None)
    monkeypatch.setattr(engine_mod,'FINAL_OUTPUT_WAIT_S',20)
    monkeypatch.setattr(engine_mod,'FINAL_OUTPUT_QUIET_S',1)
    monkeypatch.setattr(engine_mod.time,'monotonic',lambda:state.clock)
    monkeypatch.setattr(engine_mod,'now',lambda:1000+state.clock)
    def sleep(seconds):state.clock+=seconds
    env.engine.sleep=sleep
    def get(name,*,timeout=None):
        assert 0<timeout<=20
        state.gets.append((state.clock,timeout))
        if state.on_get:return state.on_get(name)
        return dict(state.info)
    def read(name,lines=200,*,timeout=None):
        assert 0<timeout<=20 and lines==200
        state.reads.append((state.clock,timeout))
        return state.on_read(name) if state.on_read else 'final own output'
    monkeypatch.setattr(env.herdr,'agent_get',get);monkeypatch.setattr(env.herdr,'agent_read',read)
    return state


def run(c):
    c.env.engine.n_finalize({'job_id':c.jid,'outcome':'succeeded','reason':'technical receipt'})
    return c.env.db.intent(c.jid,'send_prompt')['detail']['final_output_capture']


def test_receipt_before_final_text_waits_under_reservation(capture):
    c=capture;receipt=c.env.db.job(c.jid)['result_json']
    def get(_):
        assert {r['job_id'] for r in c.env.db.reservations()}=={c.jid}
        return {**c.info,'agent_status':'idle' if c.clock>=.3 else 'working'}
    c.on_get=get;c.on_read=lambda _: 'FINAL ANSWER' if c.clock>=.3 else 'Added .orq/results/... Working'
    result=run(c)
    assert result['state']=='settled' and c.clock>=1.3 and result['samples']>=2
    job=c.env.db.job(c.jid)
    assert job['output_text']=='FINAL ANSWER' and job['result_json']==receipt and job['status']=='succeeded'
    assert c.env.db.reservations()==[] and c.env.herdr.prompts==[]


def test_ready_but_text_still_changing_resets_quiet_window(capture):
    c=capture;c.info['agent_status']='done';c.on_read=lambda _:str(int(c.clock*2)) if c.clock<2 else 'stable tail'
    assert run(c)['state']=='settled' and c.clock>=3
    assert c.env.db.job(c.jid)['output_text']=='stable tail'


def test_working_forever_bounded_and_not_false_failure(capture):
    c=capture;result=run(c)
    assert result['state']=='timeout' and 19.9<=c.clock<=20.01
    assert c.env.db.job(c.jid)['status']=='succeeded' and c.env.db.job(c.jid)['output_text']=='final own output'
    assert c.env.db.reservations()==[]


@pytest.mark.parametrize('change',['pane','terminal','conversation','gone','blocked','missing_binding','socket'])
def test_changed_or_unverified_target_never_reads(capture,change):
    c=capture
    if change=='pane':c.info['pane_id']='other'
    elif change=='terminal':c.info['terminal_id']='other'
    elif change=='conversation':c.env.herdr.conversations['p']={'id':'other'}
    elif change=='gone':c.on_get=lambda _:None
    elif change=='blocked':c.info['agent_status']='blocked'
    else:
        i=c.env.db.intent(c.jid,'send_prompt');i['detail']['terminal_id' if change=='missing_binding' else 'herdr_socket']=''
        c.env.db.set_intent(c.jid,'send_prompt','done',i['detail'])
    result=run(c)
    assert result['state'] in ('target_changed','identity_unverified','blocked')
    assert not c.reads and c.env.db.job(c.jid)['output_text']=='previous own output'
    assert c.env.db.job(c.jid)['status']=='succeeded'


@pytest.mark.parametrize('change',['terminal','conversation','reservation'])
def test_change_during_read_discards_foreign_output(capture,change):
    c=capture
    other,_=submit(c.env,'other-job-key-123456789')
    def changed(_):
        if change=='terminal':c.info['terminal_id']='other'
        elif change=='conversation':c.env.herdr.conversations['p']={'id':'other'}
        else:
            c.env.db.release(c.jid);assert c.env.db.reserve_next()==other
        return 'FOREIGN NEXT JOB SECRET'
    c.on_read=changed
    result=run(c)
    assert result['state'] in ('target_changed','ownership_lost')
    assert c.env.db.job(c.jid)['output_text']=='previous own output'
    assert 'FOREIGN' not in '\n'.join(c.env.db.conn().iterdump())
    if change=='reservation':assert {r['job_id'] for r in c.env.db.reservations()}=={other}


def test_no_reads_after_release_or_replayed_finalize(capture):
    c=capture;c.info['agent_status']='idle'
    run(c);before=list(c.env.db.conn().iterdump());count=len(c.reads)
    c.on_read=lambda _:'NEXT JOB OUTPUT'
    c.env.engine.n_finalize({'job_id':c.jid,'outcome':'succeeded','reason':'duplicate'})
    assert len(c.reads)==count and list(c.env.db.conn().iterdump())==before


def test_capture_marker_survives_checkpoint_replay_before_terminal(capture):
    c=capture;c.info['agent_status']='idle'
    c.env.engine._final_output(c.env.db.job(c.jid),c.name)
    count=len(c.reads);c.on_read=lambda _:'LATER OUTPUT'
    assert run(c)['state']=='settled' and len(c.reads)==count
    assert c.env.db.job(c.jid)['output_text']=='final own output'


def test_recovery_does_not_reset_persisted_budget(capture):
    c=capture;i=c.env.db.intent(c.jid,'send_prompt')
    i['detail']['final_output_capture']={'state':'waiting','started_at':979}
    c.env.db.set_intent(c.jid,'send_prompt','done',i['detail'])
    assert run(c)['state']=='timeout' and not c.reads and not c.gets and c.clock==0


@pytest.mark.parametrize('stage',['get','read'])
def test_over_budget_or_failed_read_preserves_previous_output(capture,stage):
    c=capture
    def delayed(_):c.clock+=21;return dict(c.info) if stage=='get' else 'late foreign tail'
    if stage=='get':c.on_get=delayed
    else:c.on_read=delayed
    assert run(c)['state']=='timeout'
    assert c.env.db.job(c.jid)['output_text']=='previous own output'
    assert len(c.gets)==1


def test_cli_error_is_diagnostic_not_receipt_failure(capture):
    c=capture
    def fail(_):raise HerdrError('synthetic','DO NOT PROPAGATE RAW ERROR')
    c.on_read=fail
    assert run(c)['state']=='read_error' and c.env.db.job(c.jid)['status']=='succeeded'
    assert 'DO NOT PROPAGATE' not in '\n'.join(c.env.db.conn().iterdump())


def test_capture_metadata_does_not_change_review_source_or_receipt(capture):
    c=capture;c.info['agent_status']='idle';before=source_identity(c.env.db,c.jid)
    c.env.engine._final_output(c.env.db.job(c.jid),c.name)
    assert source_identity(c.env.db,c.jid)==before


def test_result_detection_routes_without_reading_unverified_terminal(capture):
    c=capture
    assert c.env.engine.n_monitor({'job_id':c.jid})['route']=='finalize'
    assert not c.reads and not c.gets


def test_legacy_terminal_http_is_read_only_and_labels_limit(capture):
    c=capture;c.env.db.update_job(c.jid,status='succeeded');c.env.db.release(c.jid)
    web,dispatch=client(c.env);before=list(c.env.db.conn().iterdump())
    response=web.get('/jobs/'+c.jid,headers=HDR)
    assert response.status_code==200 and 'Captura histórica sin comprobación' in response.text
    assert 'distinta del recibo' in response.text and not c.reads and not c.gets
    assert list(c.env.db.conn().iterdump())==before and not dispatch.wakes


def test_herdr_timeout_is_forwarded_and_fallback_uses_remaining_budget(monkeypatch):
    h=Herdr('unused','/fake',30);clock=[0];calls=[]
    monkeypatch.setattr(engine_mod.time,'monotonic',lambda:clock[0])
    def call(*args,**kw):
        calls.append((args,kw))
        if args[1]=='get':return {'result':{'agent':{'terminal_id':'t'}}}
        if 'recent-unwrapped' in args:clock[0]+=2;raise HerdrError('agent_not_idle','working')
        return 'visible'
    monkeypatch.setattr(h,'call',call)
    assert h.agent_get('a',timeout=5)['terminal_id']=='t'
    assert h.agent_read('a',timeout=5)=='visible'
    assert [k['timeout'] for a,k in calls]==[5,5,3]
    calls.clear();clock[0]=0
    with pytest.raises(HerdrTimeout):h.agent_read('a',timeout=1)
    assert len(calls)==1


def test_empty_viewport_does_not_erase_last_capture_or_claim_settled(capture):
    c=capture;c.info['agent_status']='idle';c.on_read=lambda _:'\n\x1b[31m\x1b[0m'
    assert run(c)['state']=='timeout'
    assert c.env.db.job(c.jid)['output_text']=='previous own output'


def test_terminal_only_identity_is_explicitly_limited(capture):
    c=capture;c.info['agent_status']='idle';i=c.env.db.intent(c.jid,'send_prompt')
    i['detail']['conversation']=None;c.env.db.set_intent(c.jid,'send_prompt','done',i['detail'])
    result=run(c)
    assert result['state']=='settled' and result['binding']=='terminal_only'
    web,_=client(c.env);page=web.get('/jobs/'+c.jid,headers=HDR)
    assert 'Vínculo limitado al terminal' in page.text
