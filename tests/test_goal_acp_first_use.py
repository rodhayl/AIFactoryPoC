import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from orchestrator.acp_executor import AcpError, AcpExecutor
from orchestrator.goal_runtime import Runtime
from orchestrator.local_agent_bridge import LocalAgentConfig
from orchestrator.remote_bridge import Journal
from test_acp_executor import fake, wait
from test_supervised_goals import repo, qargs
from test_orchestrator import env  # noqa: F401


@pytest.mark.parametrize(('case','creations','prompts','state'), [
    ('success', 1, 1, 'TERMINAL'),
    ('new_permission', 1, 0, 'UNCERTAIN'),
    ('new_missing', 1, 0, 'UNCERTAIN'),
    ('new_unsupported', 1, 0, 'PRE_SEND_REJECTED'),
    ('new_internal_error', 1, 0, 'UNCERTAIN'),
    ('new_wrong', 1, 0, 'UNCERTAIN'),
    ('new_repeated', 1, 0, 'UNCERTAIN'),
    ('new_prompt_lost', 1, 1, 'UNCERTAIN'),
    ('untrusted', 0, 0, 'PRE_SEND_REJECTED'),
])
def test_first_use_same_process_and_no_replay(tmp_path, case, creations, prompts, state):
    project = tmp_path/'w'
    launcher = fake(project, 'agy7', case, 'provider-returned-session')
    journal = Journal(tmp_path/'journal.sqlite','machine','authority')
    executor = AcpExecutor(journal)
    request = {'command_id':'command','payload':{'instructions':'Inert', 'criteria':['A proof']}}
    def guard():
        if case == 'untrusted':
            raise AcpError('trust pending', 'acp_setup_blocked')
    opts = {'new_guard':guard,'excluded_sessions':{'provider-returned-session'} if case=='new_repeated' else ()}
    executor.dispatch(launcher, '', project, request, **opts)
    wait(executor,'command')
    executor = AcpExecutor(journal)
    executor.dispatch(launcher, '', project, request, **opts)
    assert executor._row('command')['state'] == state
    for path, n in [('creations',creations),('prompts',prompts)]:
        f = project/path
        assert len(f.read_text().splitlines() if f.exists() else []) == n
    if state=='UNCERTAIN':
        diagnostic=json.loads(executor._row('command')['result_json'])
        assert diagnostic['stage']==('prompt_result' if prompts else 'session_new')
        if case in ('new_missing','new_prompt_lost'):
            assert diagnostic['code']=='acp_eof'
    if state == 'TERMINAL':
        row = executor._row('command')
        receipt = json.loads(json.loads(row['result_json'])['evidence'][0]['content'])
        assert row['session'] == receipt['session_id'] == 'provider-returned-session'


@pytest.mark.parametrize('lost_creation',[False,True])
def test_goal_approval_trust_gate_and_durable_receipt(env, monkeypatch, lost_creation):
    import orchestrator.goal_acp as mod
    e=env
    work=repo(e.proj/'work')
    launcher=fake(work,'agy7','new_missing' if lost_creation else 'success', 'native-session')
    profile=LocalAgentConfig('machine', 'demo','agy7','',str(e.proj),
                              agy_launcher=launcher,goal_new_checkout=str(work),goal_new_branch='base')
    cfg=replace(e.cfg, prepare_tickets=True, local_project_bridges=(profile,))
    monkeypatch.setattr(mod,'validate_profile',lambda *_:work)
    trust = [False]
    monkeypatch.setattr(mod,'trusted',lambda _:trust[0])
    rt=Runtime(cfg,e.db,None,NS(authority_id='test-authority'),
               call=lambda *_:{'tasks':[{'id':'T1','title':'Text','instructions':'Return the result.',
                   'criteria':[{'kind':'receipt_text','label':'Text','text':'Done'}],'after':[]}]})
    keys=qargs()
    keys.update(machine='machine',agent='agy7',session='',authority={
        'new_checkout':str(work),'new_launcher':launcher,'work_branch':'base',
        'destination':'','owner':'','channel':'','allowed_paths':[],'human':False})
    g=rt.goals.draft(**keys)
    rt.tick(); assert not e.db.jobs() and not (work/'creations').exists()
    rev=rt.goals.get(g)['revision']
    rt.goals.approve(g,rev); rt.goals.approve(g,rev)
    rt.tick(); assert not e.db.jobs() and 'confianza' in rt.new_acp.blocked(rt.goals.get(g))
    trust[0]=True
    rt.tick(); job,=e.db.jobs()
    assert rt.goals.get(g)['session']=='' and job['attempts']==0
    note = 'Una muestra verificable para este intento.'
    e.db.conn().execute("INSERT INTO ticket_preparations VALUES (?,?,?,?)",
                        (job['task_id'],job['task_revision'],'ready',note))
    assert e.db.reserve_next()==job['id']
    rt.new_acp.dispatch(job['id'])
    wait(rt.new_acp.executor(profile),job['id'])
    rt.new_acp.dispatch(job['id'])
    if lost_creation:
        request={'command_id':job['id'],'payload':{'instructions':job['instructions'],
                 'criteria':json.loads(job['criteria_json'])}}
        # The journal committed but the primary ledger has not yet seen the closure.
        assert rt.new_acp.executor(profile).reconcile_unsent_creation(launcher,work,request)
        assert e.db.reservations() and e.db.intent(job['id'],'send_prompt')['state']=='in_flight'
    rt.tick()
    if lost_creation:
        # Re-reading a failed creation never schedules the task or duplicates its closure.
        assert e.db.job(job['id'])['status']=='error'
        assert not e.db.reservations()
        assert e.db.intent(job['id'],'send_prompt')['detail']['prompt_sent'] is False
        assert rt.goals.items(g)[0]['state']=='stalled'
        assert len(e.db.jobs())==1 and not (work/'prompts').exists()
        rt.tick()
        assert len(e.db.rows("SELECT 1 FROM events WHERE job_id=? AND kind='acp_prompt_unsent'",(job['id'],)))==1
        return
    from orchestrator.ticket_preparation import note_digest, visible_note
    assert (work/'prompt-text').read_text().count(note)==1
    assert e.db.intent(job['id'],'send_prompt')['detail']['ticket_note_sha256']==note_digest(note)
    assert visible_note(e.db,e.db.job(job['id']))['included']
    assert rt.goals.get(g)['session']=='native-session'
    assert rt.goals.get(g)['state']=='complete'
    assert e.db.job(job['id'])['status']=='succeeded' and e.db.job(job['id'])['attempts']==1
    assert not e.db.reservations() and (work/'prompts').read_text().splitlines()==['agy7']


def test_mixed_answer_and_attachment_share_receipt_but_not_evidence(env,monkeypatch):
    import orchestrator.goal_acp as mod
    from orchestrator.goal_recovery import MISSING_ATTACHMENT
    e=env
    work=repo(e.proj/'work')
    launcher=fake(work,'agy7','two_checks','test-session')
    profile=LocalAgentConfig('machine','demo','agy7','',str(e.proj),
                              agy_launcher=launcher,goal_new_checkout=str(work),goal_new_branch='base')
    cfg=replace(e.cfg,local_project_bridges=(profile,))
    monkeypatch.setattr(mod,'validate_profile',lambda *_:work)
    monkeypatch.setattr(mod,'trusted',lambda _:True)
    calls=[]
    def model(_r,_q,kind,data,_rid):
        calls.append(kind)
        if kind=='plan':
            return {'tasks':[{'id':'T1','title':'Informe','instructions':'Describe el resultado.',
                    'criteria':[{'kind':'answer','label':'Contenido de la respuesta: explica el resultado.'},
                                {'kind':'receipt','label':'Captura independiente de la ejecución.'}],'after':[]}]}
        assert kind=='evidence' and [v['index'] for v in data['criteria']]==[0]
        src,=data['evidence']
        return {'items':[dict(index=0,status='met',source=src['id'],quote=src['content'])]}
    rt=Runtime(cfg,e.db,None,NS(authority_id='test-authority'),call=model)
    args=qargs()
    args.update(machine='machine',agent='agy7',session='',authority=dict(new_checkout=str(work),
                new_launcher=launcher,work_branch='base',destination='',owner='',channel='',allowed_paths=[],
                human=False,verification_version=1))
    g=rt.goals.draft(**args)
    rt.tick()
    from orchestrator.goals import GoalError
    with pytest.raises(GoalError,match='exige evidencia externa'):
        rt.goals.approve(g,rt.goals.get(g)['revision'])
    assert not e.db.jobs()
    # Simulate the plan admitted by the previous version, then use the production reviewer.
    with monkeypatch.context() as previous:
        previous.setattr(rt.goals,'approval_issues',lambda *_:[])
        rt.goals.approve(g,rt.goals.get(g)['revision'])
    rt.tick()
    jid=e.db.reserve_next()
    rt.new_acp.dispatch(jid)
    wait(rt.new_acp.executor(profile),jid)
    for _ in range(4): rt.tick()
    item,=rt.goals.items(g)
    assert item['state']=='stalled' and item['note']==MISSING_ATTACHMENT
    assert json.loads(item['cause'])==['Captura independiente de la ejecución.']
    assert set(json.loads(item['result']))=={'0'}
    assert calls==['plan','evidence'] and len(e.db.jobs())==1
    assert (work/'prompts').read_text().splitlines()==['agy7']


@pytest.fixture
def note_reviewer(env):
    from orchestrator.reviews import Reviewer, ReviewStore
    from orchestrator.ticket_preparation import MODEL, BASE
    rev = Reviewer(env.db, ReviewStore(env.cfg.data_dir / 'isolated-reviews.sqlite'), allow_calls=True)
    rev.store.save_profile(dict(id=MODEL,label='Gemma demo',mode='completion',provider='local_openai',
                                model=MODEL,api_base=BASE+'/v1'),0)
    def evaluate(reviewer, goal, kind, data, rid):
        if kind == 'recovery':
            return {'next':'remaining'}
        source, = data['evidence']
        decided = 'La aceptación humana' in source['content']
        return {'items':[{'index':1,'status':'met' if decided else 'missing','source':source['id'],
                          'quote':source['content'] if decided else ''}]}
    return rev, evaluate


@pytest.mark.parametrize('partial', [False, True, 'recheck'])
def test_operator_note_web_to_evidence(env, monkeypatch, note_reviewer, partial):
    from starlette.testclient import TestClient
    from test_workspace import HDR, InertDispatcher
    from test_remote_web import fields
    from orchestrator.web import create_app
    from orchestrator.goals import digest
    from orchestrator.ticket_preparation import MODEL
    from orchestrator.task_supervision import project_progress
    import orchestrator.goal_acp as mod

    work = repo(env.proj/'fixture-work')
    launcher = fake(work,'agy7','operator_note_partial' if partial else 'operator_note','fixture-conversation')
    cfg = replace(env.cfg, local_project_bridges=(LocalAgentConfig('machine','demo','agy7','',str(env.proj),
                  agy_launcher=launcher,goal_new_checkout=str(work),goal_new_branch='base'),))
    monkeypatch.setattr(mod,'validate_profile',lambda *_:work)
    monkeypatch.setattr(mod,'trusted',lambda _:True)
    rev, assessor = note_reviewer
    app = create_app(cfg,env.db,InertDispatcher(),env.herdr,b'x'*32,reviewer=rev)
    rt = env.db.wake_goals.__self__
    if partial=='recheck':
        def assess_again(reviewer,goal,kind,data,rid):
            if kind=='recovery':return {'next':'remaining'}
            src,=data['evidence']
            ok=rid.startswith('goal-text-recheck:')
            return {'items':[dict(index=q['index'],status='met' if ok else 'missing',source=src['id'],
                                  quote=src['content'] if ok else '') for q in data['criteria']]}
        (work/'scenario').write_text('operator_note')
        rt.call=assess_again
    elif assessor is not None:
        rt.call = assessor
    client = TestClient(app,client=('127.0.0.1',4001))
    page = client.get('/goals/new?single=1',headers=HDR)
    binding = next(b for b in rt.bindings() if b['machine']=='machine' and b.get('new_checkout'))
    params = dict(fields(page,'/goals'),binding=digest(binding),profile=MODEL,single='1',
                  objective='Preparar una nota de entrega para el operador.',
                  scope='Sólo texto. Explica finalización y aceptación humana.',
                  criteria='Texto de entrega: El recibo terminal acredita que el agente terminó.\n'
                           'Contenido de la respuesta: Explica quién acepta la entrega y cuándo.')
    if partial=='recheck':params['criteria']=params['criteria'].replace('Texto de entrega:', 'Contenido de la respuesta:')
    response = client.post('/goals',headers=HDR,data=params,follow_redirects=False)
    assert response.status_code==303, response.text[:1000]
    path = response.headers['location']
    assert not env.db.jobs()
    goal = path.rsplit('/',1)[1]
    rt.tick()
    jobs=[]
    for attempt in range(2 if partial else 1):
        jid=rt.goals.items(goal)[0]['job'];jobs.append(jid)
        assert env.db.reserve_next()==jid
        rt.new_acp.dispatch(jid)
        wait(rt.new_acp.executor(cfg.local_project_bridges[0]),jid)
        rt.tick()
        item=rt.goals.items(goal)[0]
        if partial=='recheck':
            if attempt==0:
                assert item['state']=='followup'
                (work/'scenario').write_text('resume_eof')
                rt.tick()
            else:
                assert item['state']=='stalled'
                q=rt.goals.get(goal)
                monkeypatch.setattr('orchestrator.task_supervision.available',lambda *_:True)
                form=fields(client.get(path,headers=HDR),path+'/review-earlier')
                resp=client.post(path+'/review-earlier',headers=HDR,data=form,follow_redirects=False)
                assert resp.status_code==303,resp.text
                assert rt.goals.get(goal)['state']=='complete'
                assert {p['job'] for p in json.loads(rt.goals.items(goal)[0]['result']).values()}=={jobs[0]}
                assert len(env.db.jobs())==2 and (work/'prompts').read_text().splitlines()==['agy7']
                assert client.post(path+'/review-earlier',headers=HDR,data=form,follow_redirects=False).status_code==409
                return
        elif partial and attempt==0:
            assert item['state']=='followup',item['note']
            assert list(json.loads(item['result']))==['0']
            assert json.loads(item['cause'])==['Contenido de la respuesta: Explica quién acepta la entrega y cuándo.']
            rt.tick()
    rt.tick()
    assert rt.goals.get(goal)['state']=='complete',rt.goals.items(goal)[0]['note']
    proof=json.loads(rt.goals.items(goal)[0]['result'])
    assert proof['0']['job']==jobs[0] and proof['1']['job']==jobs[-1]
    assert rt.goals.get(goal)['session']=='fixture-conversation'
    assert len({env.db.job(j)['task_id'] for j in jobs})==1
    assert len(env.db.jobs())==len(jobs)==len((work/'prompts').read_text().splitlines())
    assert (work/'creations').read_text().splitlines()==['new']
    html=client.get(path,headers=HDR).text
    assert '1 de 1 entregas comprobadas' in html and all('Recibo de '+j in html for j in jobs)
    counts=project_progress(env.db,'demo')
    assert counts['automatic']==int(partial) and counts['no_gain']==0
    assert counts['first']==int(not partial) and counts['continued']==int(partial)
    replay=client.post('/goals',headers=HDR,data=params,follow_redirects=False)
    assert replay.status_code==303 and replay.headers['location']==path
    assert len(env.db.jobs())==len(jobs)
    assert not env.db.reservations()
    if partial:
        q=rt.goals.get(goal)
        current=rt.goals.items(goal)[0]
        criteria=json.loads(q["plan"])[0]["criteria"]
        assert "0" in rt.prior_text(q,current,env.db.job(jobs[-1]),criteria)
        for changed in ({"receipt":"different"}, {"job":jobs[-1]}, {"text":"fabricado"}, {"criterion":"obsolete"}):
            modified={"0":dict(proof["0"], **changed)}
            assert not rt.prior_text(q,dict(current,result=json.dumps(modified)),env.db.job(jobs[-1]),criteria)


@pytest.mark.parametrize(('reply','code'),[(b'123456789\n','acp_frame_limit'),(b'','acp_timeout')])
def test_acp_frame_limit_and_timeout_are_distinct(monkeypatch,reply,code):
    import os, time
    import orchestrator.acp_executor as mod
    read,write=os.pipe()
    try:
        with os.fdopen(read,'rb') as stdout:
            client=mod.StdioClient(NS(stdout=stdout),'')
            monkeypatch.setattr(mod,'MAX_FRAME',8)
            if reply: os.write(write,reply)
            with pytest.raises(AcpError) as err:
                client.receive(time.monotonic()+.1)
            assert err.value.code==code
    finally:
        os.close(write)


@pytest.mark.parametrize('case,allowed', [('new_missing',True),('new_prompt_lost',False),
                                          ('new_permission',False),('new_wrong',False)])
def test_reconcile_finished_creation_preserves_history(tmp_path,case,allowed):
    work=tmp_path/'work'
    launcher=fake(work,'agy7',case,'returned-session')
    journal=Journal(tmp_path/'journal.sqlite','machine','authority')
    core=AcpExecutor(journal)
    req={'command_id':'one','payload':{'instructions':'A','criteria':['B']}}
    core.dispatch(launcher,'',work,req,new_guard=lambda:None)
    wait(core,'one')
    row=core._row('one')
    assert not core.reconcile_unsent_creation(launcher,work,dict(req,payload={'instructions':'changed'}))
    if allowed:  # Legacy writer: same durable session-before-write invariant.
        core._save('one','UNCERTAIN',{'reason':'Respuesta ACP ausente o fuera del límite'})
        row=core._row('one')
    core.active.add('one')
    assert not core.reconcile_unsent_creation(launcher,work,req)
    core.active.remove('one')
    assert core.reconcile_unsent_creation(launcher,work,req) is allowed
    assert AcpExecutor(journal).reconcile_unsent_creation(launcher,work,req) is allowed
    assert core._row('one')['result_json']==row['result_json']
    core.dispatch(launcher,'',work,req,new_guard=lambda:None)
    assert (work/'creations').read_text().splitlines()==['new']
    if allowed:
        retry=dict(req,command_id='new-work')
        core.dispatch(launcher,'',work,retry,new_guard=lambda:None)
        wait(core,'new-work')
        assert (work/'creations').read_text().splitlines()==['new','new']


@pytest.mark.parametrize("automatic",[False, True])
def test_operator_reconnects_only_verified_unsent_bound_setup(env,monkeypatch,automatic):
    import orchestrator.goal_acp as mod
    from orchestrator.goals import GoalError
    work=repo(env.proj/'work')
    launcher=fake(work,'agy7','invalid','session-one')
    profile=LocalAgentConfig('machine','demo','agy7','',str(env.proj),agy_launcher=launcher,
                             goal_new_checkout=str(work),goal_new_branch='base')
    monkeypatch.setattr(mod,'validate_profile',lambda *_:work)
    monkeypatch.setattr(mod,'trusted',lambda _:True)
    rt=Runtime(replace(env.cfg,local_project_bridges=(profile,)),env.db,None,NS(authority_id='test'),
        call=lambda *args: {'tasks':[dict(id='T1',title='Nota',instructions='Entrega Done',
                         criteria=[dict(kind='receipt_text',label='Texto',text='Done')],after=[])]}
        if args[2]=='plan' else {'next':'report'})
    keys=qargs()
    keys.update(machine='machine',agent='agy7',session='',authority=dict(new_checkout=str(work),new_launcher=launcher,
                work_branch='base',destination='',owner='',channel='',allowed_paths=[],human=False))
    if automatic:keys["authority"]["verification_version"]=1
    g=rt.goals.draft(**keys);rt.tick();rt.goals.approve(g,rt.goals.get(g)['revision'])
    def run(scenario):
        (work/'scenario').write_text(scenario);rt.tick()
        jid=rt.goals.items(g)[0]['job'];assert env.db.reserve_next()==jid
        rt.new_acp.dispatch(jid);wait(rt.new_acp.executor(profile),jid,timeout=30);rt.tick()
        return jid
    first=run('invalid');second=run('resume_eof')
    q=rt.goals.get(g);item=rt.goals.items(g)[0]
    ex=rt.new_acp.executor(profile)
    assert q['session']=='session-one' and item['state']=='stalled'
    original=json.loads(ex._row(second)['result_json'])
    for state,diag in [('UNCERTAIN',original),('PRE_SEND_REJECTED',dict(original,code='acp_auth_required')),
                       ('PRE_SEND_REJECTED',dict(original,stage='prompt_result'))]:
        ex._save(second,state,diag);assert not rt.new_acp.retryable_setup(q,item)
    inventory = {'stage':'session_setup','rpc':'session/list','code':'acp_error'}
    for wrong in (dict(inventory,rpc='session/resume'),dict(inventory,code='acp_session_unverified'),
                  dict(inventory,exception='PermissionError',errno=13)):
        ex._save(second,'PRE_SEND_REJECTED',wrong)
        assert not rt.new_acp.retryable_setup(q,item)
    ex._save(second,'PRE_SEND_REJECTED',inventory)
    assert rt.new_acp.retryable_setup(q,item)
    assert not rt.new_acp.retryable_setup(dict(q,session='wrong'),item)
    if automatic:
        assert not rt.new_acp.retryable_setup(q,item,automatic=True)  # opaque inventory stays manual
        ex._save(second,'PRE_SEND_REJECTED',original)
        now=env.db.job(second)['finished_at']
        monkeypatch.setattr(mod.time, 'time',lambda:now+16)
        rt.tick()
        assert [e['kind'] for e in env.db.events(second)].count('goal_setup_recovery')==1
    else:
        rt.new_acp.retry_setup(q,item)
    with pytest.raises(GoalError):rt.new_acp.retry_setup(q,item)
    third=run('progress_then_tool')
    assert len({first,second,third})==3 and rt.goals.get(g)['state']=='complete'
    assert (work/'creations').read_text().splitlines()==['new'] and len((work/'prompts').read_text().splitlines())==2
    assert not env.db.reservations()


def test_session_creation_keeps_the_admitted_turn_deadline(tmp_path, monkeypatch):
    import time
    from orchestrator import acp_executor
    original = acp_executor.StdioClient.new_session
    remaining = []
    def record(client, cwd, deadline):
        remaining.append(deadline - time.monotonic())
        return original(client, cwd, deadline)
    monkeypatch.setattr(acp_executor.StdioClient, 'new_session', record)
    work = tmp_path/'work'
    launcher = fake(work, 'agy7', 'success', 'delayed-provider-id')
    executor = AcpExecutor(Journal(tmp_path/'journal.sqlite','machine','authority'))
    req = {'command_id':'single','payload':{'instructions':'Inert','criteria':['One return']}}
    executor.dispatch(launcher, '', work, req, new_guard=lambda:None)
    wait(executor,'single')
    assert len(remaining)==1 and acp_executor.TURN_TIMEOUT - 2 < remaining[0] <= acp_executor.TURN_TIMEOUT
    assert executor._row('single')['state']=='TERMINAL'
    assert len((work/'creations').read_text().splitlines())==len((work/'prompts').read_text().splitlines())==1
