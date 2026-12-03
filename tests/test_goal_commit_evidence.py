from dataclasses import replace
from types import SimpleNamespace as NS
from pathlib import Path
import hashlib,json
import pytest
from orchestrator import goal_runtime,goal_commit,goal_acp
from orchestrator.goal_commit import commit_reference,sha_criterion
from orchestrator.goal_runtime import Runtime
from orchestrator.goals import manifest
from orchestrator.local_agent_bridge import LocalAgentConfig
from test_goal_acp_first_use import env # noqa: F401
from test_acp_executor import fake,wait
from test_supervised_goals import repo,write,sha,qargs

def signed(data):
    raw=json.dumps(data)
    return {'kind':'result','content':raw,'id':'x','sha256':hashlib.sha256(raw.encode()).hexdigest()}

def test_sha_requires_reported_git_fact_not_metadata_or_general_self_report(tmp_path):
    p=repo(tmp_path/'w');base=sha(p,'HEAD');head=write(p,'status.json','{"status":"ok"}')
    v={'source':'acp_agent_report','meta':head,'report':{'declared_outcome':'completed','summary':'done','criteria':[]}}
    ev=signed(v);f=lambda ev:commit_reference(p,base,{'evidence':[ev]})
    assert not f(ev)
    v['report']['criteria']=[{'met':True,'evidence':head}];ev=signed(v)
    assert f(ev)['head']==head and f(ev)['source']=='x'
    assert not f({**ev,'sha256':'bad'})
    for wrong in [head[:10],base,'a'*40]:
        v['report']['criteria'][0]['evidence']=wrong;assert not f(signed(v))
    assert not sha_criterion({'kind':'receipt','label':'SHA del commit y pruebas ejecutadas'})
    assert sha_criterion({'kind':'receipt','label':'SHA del commit'})
    assert sha_criterion({'kind':'git_commit','label':'Commit entregado'})

@pytest.mark.parametrize('old,extra',[(False,False),(True,False),('stalled',False),(False,True)])
def test_scoped_acp_delivery_reuse_and_single_event(env,monkeypatch,old,extra):
    work=repo(env.proj/'work');exe=fake(work,'agy7','success','provider-session');f=Path(exe)
    # Inert provider creates exactly its declared file in an isolated Git repository and reports the actual hash.
    src=f.read_text().replace("        if case in ('fenced', 'fenced_extra'):",'''        import subprocess
        (root/'status.json').write_text('{"status":"ok"}')
        def git(*args):return subprocess.check_output(['git',*args],text=True).strip()
        git('add','status.json')
        if (root/'foreign-test-flag').exists():
            (root/'other').write_text('outside approved paths');git('add','other')
        git('commit','-qm','deliver')
        head=git('rev-parse','HEAD')
        text=json.dumps({'outcome':'completed','summary':'Delivered '+head,
                         'criteria':[{'id':i+1,'met':True,'evidence':'Delivered '+head} for i in range(2)]})
        if case in ('fenced', 'fenced_extra'):''')
    f.write_text(src)
    if extra:(work/'foreign-test-flag').touch()
    profile=LocalAgentConfig('machine','demo','agy7','',str(env.proj),agy_launcher=exe,goal_new_checkout=str(work),goal_new_branch='base')
    cfg=replace(env.cfg,local_project_bridges=(profile,))
    monkeypatch.setattr(goal_acp,'validate_profile',lambda *_:work)
    monkeypatch.setattr(goal_acp,'trusted',lambda *_:True)
    criteria=[{'kind':'git_text','label':'Contenido del archivo','path':'status.json','text':'ok'},
              {'kind':'receipt' if old else 'git_commit','label':'SHA del commit'}]
    calls=[]
    def model(_,q,kind,payload,rid):
        calls.append(kind)
        if kind=='evidence':return {'items':[{'index':1,'status':'missing','source':'no','quote':''}]}
        return {'tasks':[{'id':'T1','title':'Estado','instructions':'Crear estado y reportar SHA','criteria':criteria,'after':[]}]}
    rt=Runtime(cfg,env.db,None,NS(authority_id='integration-fixture'),call=model)
    # No live mailbox: observe exactly the native event the real delivery service would publish.
    emitted=[];rt.deliver=lambda q,d:emitted.append(json.loads(d['payload']))
    g=rt.goals.draft(**qargs(machine='machine',agent='agy7',session='',authority={'new_checkout':str(work),
        'new_launcher':exe,'work_branch':'base','destination':'integration','owner':'dot','channel':'git','allowed_paths':['status.json'],'human':False,'one_attempt':old=='stalled'}))
    rt.tick();rt.goals.approve(g,rt.goals.get(g)['revision']);rt.tick();jid=env.db.reserve_next()
    rt.new_acp.dispatch(jid);wait(rt.new_acp.executor(profile),jid)
    if old:
        with monkeypatch.context() as m:
            m.setattr(goal_runtime,'sha_criterion',lambda c:False)
            rt.tick()
        assert rt.goals.items(g)[0]['state']==('stalled' if old=='stalled' else 'followup') and not emitted
    rt.tick();rt.tick()
    it=rt.goals.items(g)[0]
    assert len(env.db.jobs())==1 and (work/'prompts').read_text().splitlines()==['agy7']
    if extra:
        assert it['state']=='stalled' and not emitted;return
    assert it['state']=='verified'
    proof=json.loads(it['result'])
    assert proof['1']['kind']=='git_commit' and proof['1']['head']==sha(work,'HEAD')
    assert len(emitted)==1 and emitted[0]['job']==jid and emitted[0]['head']==sha(work,'HEAD')
    assert len(env.db.rows('SELECT * FROM goal_deliveries WHERE goal=?',(g,)))==1
    assert calls==( ['plan','evidence'] if old else ['plan'] )


def test_text_only_recheck_excludes_prior_commit_and_preserves_scope(env, monkeypatch):
    from orchestrator.goal_recovery import terminal_retry
    from orchestrator.goal_commit import previous_text_commit, SCOPE_NOTE
    work = repo(env.proj / 'work')
    exe = Path(fake(work, 'agy7', 'success', 'provider-session'))
    # The first turn writes outside scope. The second only quotes the old commit.
    hook = """        import subprocess
        if not (root/'foreign').exists():
            (root/'foreign').write_text('old content')
            subprocess.run(['git','add','foreign'],check=True)
            subprocess.run(['git','commit','-qm','fixture'],check=True)
        head=subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip()
        text=json.dumps({'outcome':'completed','summary':'Plan de la prueba con criterios observables. Referencia anterior '+head,
                         'criteria':[{'id':1,'met':True,'evidence':head}]})
"""
    anchor = "        if case in ('fenced', 'fenced_extra'):"
    exe.write_text(exe.read_text().replace(anchor, hook + anchor))
    profile = LocalAgentConfig('machine','demo','agy7','',str(env.proj),agy_launcher=str(exe),
                               goal_new_checkout=str(work),goal_new_branch='base')
    monkeypatch.setattr(goal_acp, 'validate_profile', lambda *_:work)
    monkeypatch.setattr(goal_acp, 'trusted', lambda *_:True)
    task = dict(id='T1',title='Plan',instructions='Devuelve sólo el texto',
                criteria=[dict(label='Contenido de la respuesta: el plan',kind='answer')],after=[])
    def model(_,q,kind,payload,rid):
        if kind=='plan':return {'tasks':[task]}
        if kind=='evidence':
            return {'items':[dict(index=0,status='met',source=payload['evidence'][0]['id'],
                                  quote='Plan de la prueba con criterios observables.')]}
        return {}
    rt = Runtime(replace(env.cfg,local_project_bridges=(profile,)),env.db,None,NS(authority_id='fixture'),call=model)
    auth = dict(new_checkout=str(work),new_launcher=str(exe),work_branch='base',allowed_paths=['app'],
                destination='',channel='',owner='',delivery_only=True,human=False)
    g = rt.goals.draft(**qargs(machine='machine',session='',authority=auth))
    rt.tick()
    rt.goals.approve(g,rt.goals.get(g)['revision'])
    def dispatch():
        rt.tick()
        jid=env.db.reserve_next()
        rt.new_acp.dispatch(jid)
        wait(rt.new_acp.executor(profile),jid)
        rt.tick()
        return jid
    first=dispatch()
    q=rt.goals.get(g)
    item=rt.goals.items(g)[0]
    assert item['state']=='stalled' and item['note']==SCOPE_NOTE
    assert terminal_retry(rt,q,item,operator=True)
    with monkeypatch.context() as m:
        m.setattr(goal_runtime,'previous_text_commit',lambda *_:'')
        second=dispatch()
    item=rt.goals.items(g)[0]
    assert item['state']=='stalled' and first!=second
    assert previous_text_commit(rt,q,item,task)==sha(work,'HEAD')
    assert not previous_text_commit(rt,dict(q,authority=json.dumps(dict(auth,destination='integration'))),item,task)
    assert not previous_text_commit(rt,q,item,dict(task,criteria=[dict(kind='git_commit')]))
    rt.tick();rt.tick();rt.tick()
    item=rt.goals.items(g)[0]
    assert item['state']=='verified' and item['job']==second
    assert len(env.db.jobs())==2
    assert [e for e in env.db.events(second) if e['kind']=='goal_excluded_commit']
    delivery=env.db.one('select state,payload from goal_deliveries where goal=?',(g,))
    assert delivery['state']=='not_required' and not json.loads(delivery['payload'])['head']
    write(work,'other','another out-of-scope change')
    assert not previous_text_commit(rt,q,item,task)
