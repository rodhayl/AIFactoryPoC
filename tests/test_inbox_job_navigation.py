"""No heuristic ownership of generic agent messages; navigation preserves filter truth."""
from dataclasses import replace
from html.parser import HTMLParser
from urllib.parse import parse_qs,urlparse

from orchestrator.agent_inbox import Source,Inbox
from test_orchestrator import env
from test_workspace import client,HDR,job


class Links(HTMLParser):
    def __init__(self,text):
        super().__init__();self.context=[];self.feed(text)
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag=='a' and 'data-inbox-context' in a:self.context.append(a['href'])


def setup(env,assignment=''):
    s=Source(id='generic',project_id='demo',agent_id='a1',assignment_id=assignment,kind='herdr',enabled=True,
             herdr_name='orq-a1-demo',pane_id='w1:p1',terminal_id='t1',workspace_id='w1')
    env.cfg.inbound_sources['generic']=s
    inbox=Inbox(env.db,env.cfg,env.herdr)
    inbox._read=lambda *_:([{'source_event_id':'capture-1','revision':'r1','kind':'capture','phase':'unknown',
        'text':'GENERIC RETAINED CONTEXT','source_at':None,'origin':{'terminal_id':'t1'}}],{},False)
    assert inbox.refresh('generic')['added']==1
    return client(env)


def test_job_uses_generic_context_without_inventing_assignment(env):
    row=job(env,'generic-job');c,d=setup(env)
    before=list(env.db.conn().iterdump())
    page=c.get('/jobs/'+row['id'],headers=HDR)
    assert page.status_code==200 and 'No hay una fuente de retorno configurada para este encargo' in page.text
    link=Links(page.text).context[0];query=parse_qs(urlparse(link).query)
    assert query=={'project':['demo'],'agent':['a1']}
    context=c.get(link,headers=HDR)
    assert 'GENERIC RETAINED CONTEXT' in context.text and 'Captura de terminal' in context.text
    assert env.db.one('SELECT assignment_id FROM inbound_events')[0]==''
    assert list(env.db.conn().iterdump())==before and not d.wakes and not d.launches


def test_old_direct_assignment_link_stays_strict_with_actionable_context(env):
    row=job(env,'direct-job');c,d=setup(env)
    page=c.get('/inbox?project=demo&assignment='+row['id'],headers=HDR)
    assert page.status_code==200 and 'No hay una fuente configurada que vincule este encargo' in page.text
    assert 'GENERIC RETAINED CONTEXT' not in page.text
    context=c.get(Links(page.text).context[0],headers=HDR)
    assert 'GENERIC RETAINED CONTEXT' in context.text
    assert env.db.one('SELECT assignment_id FROM inbound_events')[0]==''


def test_exact_configured_assignment_link_remains_explicit_not_causal(env):
    row=job(env,'specific-job');c,d=setup(env,row['id'])
    page=c.get('/jobs/'+row['id'],headers=HDR)
    assert 'Retornos vinculados por configuración a este encargo' in page.text
    assert 'assignment='+row['id'] in page.text and not Links(page.text).context
    inbox=c.get('/inbox?project=demo&assignment='+row['id'],headers=HDR)
    assert 'GENERIC RETAINED CONTEXT' in inbox.text and 'no prueba que respondan a ese encargo' in inbox.text
    assert 'Captura de terminal' in inbox.text
    assert env.db.one('SELECT assignment_id FROM inbound_events')[0]==row['id']


def test_other_job_binding_does_not_turn_into_current_job_link(env):
    row=job(env,'other-binding');c,d=setup(env,'another-job')
    page=c.get('/jobs/'+row['id'],headers=HDR)
    assert Links(page.text).context and 'Retornos vinculados por configuración a este encargo' not in page.text
    assert env.db.one('SELECT assignment_id FROM inbound_events')[0]=='another-job'
