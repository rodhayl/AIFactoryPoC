"""Only the recovered idle Herdr client closes; native server/jobs survive."""
import json
import threading

import pytest
from starlette.testclient import TestClient

from orchestrator.herdr import HerdrTimeout
from orchestrator.web import create_app
from test_orchestrator import env
from test_session_recovery import recovery, snapshot
from test_workspace import HDR, InertDispatcher
from test_remote_web import fields, Forms


@pytest.fixture
def closable(recovery,monkeypatch):
    x=recovery;x.h.closed=[];x.h.close_lost=False;x.h.keep_pane=False
    def close(pane):
        assert pane==x.h.physical['pane_id'];x.h.closed.append(pane)
        if x.h.close_lost:raise HerdrTimeout('timeout','sensitive operation context')
        if not x.h.keep_pane:x.h.open=False;x.h.pane_exists=False;x.h.created=[]
        return {}
    monkeypatch.setattr(x.h,'pane_close',close,raising=False)
    assert x.s.recover('recover-before-close',auto_open=True)['code']=='available'
    return x


def test_close_one_idle_client_disables_auto_and_preserves_every_job(closable):
    x=closable;before=snapshot(x)
    result=x.s.close('close-session-00001')
    assert result['code']=='closed' and not result['auto_open'] and not result['can_close']
    assert x.h.closed==['wOwn:p1'] and snapshot(x)==before
    assert x.r.ready()==(True,'')  # native server remains available


def test_duplicate_concurrent_close_is_one_call(closable):
    x=closable;out=[]
    threads=[threading.Thread(target=lambda:out.append(x.s.close('close-session-00001'))) for _ in range(2)]
    for t in threads:t.start()
    for t in threads:t.join()
    assert len(out)==2 and all(v['code']=='closed' for v in out) and len(x.h.closed)==1
    assert x.s.close('close-session-00002')['code']=='closed' and len(x.h.closed)==1


def test_stop_then_recover_same_thread(closable):
    x=closable;assert x.s.close('close-session-00001')['code']=='closed'
    assert x.s.recover('recover-after-close')['code']=='available'
    assert len(x.h.starts)==1 and not x.s.view()['auto_open']


@pytest.mark.parametrize('guard',['native_working','herdr_working','foreign_thread','foreign_terminal','active_job','reservation','uncertain_intent','new_native_turn'])
def test_guards_never_close_busy_or_foreign_owner(closable,guard,monkeypatch):
    x=closable
    if guard=='native_working':x.n.status='working'
    elif guard=='herdr_working':
        original=x.h.info;monkeypatch.setattr(x.h,'info',lambda:{**original(),'agent_status':'working'})
    elif guard=='foreign_thread':x.h.wrong_thread=True
    elif guard=='foreign_terminal':x.h.physical['terminal_id']='other'
    elif guard=='new_native_turn':
        calls=[0];original=x.n.identity
        def changed(*a):
            calls[0]+=1
            return {'agent_status':'working'} if calls[0]>1 else original(*a)
        monkeypatch.setattr(x.n,'identity',changed)
    else:
        from test_local_agent_bridge import enqueue
        jid=enqueue(x)
        with x.db.tx() as c:
            if guard=='active_job':c.execute("update jobs set status='running',attempts=1 where id=?",(jid,))
            elif guard=='reservation':c.execute('insert into reservations values(?,?,?)',('project:aio',jid,0))
            else:c.execute("update intents set state='uncertain' where job_id=? and kind='send_prompt'",(jid,))
    before=snapshot(x);result=x.s.close('close-session-00001')
    assert result['code'] in ('working','identity') and not x.h.closed and snapshot(x)==before


def test_lost_close_ack_cannot_repeat_or_reopen(closable):
    x=closable;x.h.close_lost=True
    assert x.s.close('close-session-00001')['code']=='close_uncertain'
    assert x.s.close('close-session-00002')['code']=='close_uncertain'
    assert x.s.recover('recover-after-close')['code']=='close_uncertain'
    assert len(x.h.closed)==1 and not x.h.starts and not x.s.view()['auto_open']
    assert 'sensitive' not in json.dumps(x.s.view())
    x.h.open=False;x.h.pane_exists=False;x.h.created=[]
    assert x.s.recover('recover-after-observed-close')['code']=='available'
    assert len(x.h.starts)==1


def test_ack_without_pane_disappearing_stays_uncertain(closable):
    x=closable;x.h.keep_pane=True
    assert x.s.close('close-session-00001')['code']=='close_uncertain'
    assert len(x.h.closed)==1


def test_native_unavailable_no_close(closable):
    x=closable;x.n.failure=True
    assert x.s.close('close-session-00001')['code']=='native_unavailable' and not x.h.closed


def test_close_without_recovered_physical_reference_refused(recovery,monkeypatch):
    monkeypatch.setattr(recovery.h,'pane_close',lambda *a:pytest.fail('Unknown target must not close'),raising=False)
    assert recovery.s.close('close-session-00001')['code']=='identity'


def test_http_csrf_revision_and_no_get_effects(closable):
    x=closable;app=create_app(x.cfg,x.db,InertDispatcher(),x.h,b'q'*32,remotes=x.m)
    with TestClient(app,client=('127.0.0.1',5000)) as client:
        page=client.get('/machines/local-primary',headers=HDR);assert page.status_code==200
        assert 'Cerrar sesión en Herdr' in page.text and not x.h.closed
        form=next(f for f in Forms(page.text).forms if f['action'].endswith('/session/close'))
        assert not form['disabled'];data=form['fields']
        assert client.get('/machines/local-primary/session/close',headers=HDR).status_code==405
        assert client.post('/machines/local-primary/session/close',data={**data,'csrf':'bad'},headers=HDR).status_code==403
        assert client.post('/machines/local-primary/session/close',data={**data,'revision':'0'},headers=HDR).status_code==409
        assert not x.h.closed
        for _ in range(2):assert client.post('/machines/local-primary/session/close',data=data,headers=HDR,follow_redirects=False).status_code==303
        assert len(x.h.closed)==1
        page=client.get('/machines/local-primary',headers=HDR)
        assert 'Codex cerrado en Herdr' in page.text
        assert next(f for f in Forms(page.text).forms if f['action'].endswith('/session/close'))['disabled']


def test_herdr_wrapper_uses_exact_pane_command(monkeypatch):
    from orchestrator.herdr import Herdr
    h=Herdr('herdr','/not-used',1);calls=[]
    monkeypatch.setattr(h,'call',lambda *a:(calls.append(a) or {'result':{}}))
    h.pane_close('wOwn:p1');assert calls==[('pane','close','wOwn:p1')]


def test_terminal_history_does_not_prevent_closing_idle_ui(closable):
    from test_local_agent_bridge import enqueue
    x=closable;jid=enqueue(x)
    with x.db.tx() as c:
        c.execute("update jobs set status='failed',attempts=1 where id=?",(jid,))
        c.execute("update intents set state='uncertain' where job_id=? and kind='send_prompt'",(jid,))
    before=snapshot(x)
    assert x.s.close('close-session-00001')['code']=='closed'
    assert snapshot(x)==before


def test_close_wins_against_already_requested_automatic_open(closable,monkeypatch):
    from test_local_agent_bridge import enqueue
    x=closable;enqueue(x);view=x.s.view;seen=threading.Event()
    def observed():
        result=view()
        if threading.current_thread().name=='auto-open':seen.set()
        return result
    monkeypatch.setattr(x.s,'view',observed)
    with x.r.lock:
        t=threading.Thread(target=x.m.prepare_queued_sessions,name='auto-open');t.start()
        assert seen.wait(5)
        assert x.s.close('close-session-00001')['code']=='closed'
    t.join(5);assert not t.is_alive()
    assert len(x.h.closed)==1 and not x.h.starts and x.s.view()['code']=='closed'
