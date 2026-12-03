import io
import json
import zipfile
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from orchestrator.db import DB
from orchestrator.goals import Goals, GoalError, digest
from orchestrator.goal_checks import evaluate, observe
from orchestrator.web import create_app
from orchestrator.reviews import Reviewer, ReviewStore
from test_supervised_goals import Manager, qargs, repo, run
from test_orchestrator import env
from test_workspace import HDR, InertDispatcher

def card(name,kind="answer",**kw):
    return {"id":name,"title":name,"instructions":"Conserva el trabajo", "after":[] if name=="T1" else ["T1"],
            "criteria":[dict(label="entrega",kind=kind,**kw)]}

def test_revise_only_unstarted_and_cancel_unissued_integration(tmp_path):
    db=DB(tmp_path/'app.sqlite'); goals=Goals(db)
    root=tmp_path/'repo';(root/'demo').mkdir(parents=True)
    auth=dict(destination='integration',channel='git',owner='dot',allowed_paths=['demo'],new_checkout=str(root))
    g=goals.draft(**qargs(authority=auth))
    original=[card("T1"),card("T2","git_changed",path="demo/new.py")]
    rev=goals.save(g,1,original);goals.approve(g,rev)
    attempted=goals.dispatch(g,original[0],goals.items(g)[0],{},'')
    goals.pause(g,True)
    corrected=[original[0],card("T2","artifact_json",path="demo/test.json",text='{"field":"total","equals":2}')]
    for bad,actor,revision in (([dict(original[0],title='other'),corrected[1]],'owner',rev),(corrected,'foreign',rev),(corrected,'owner',rev-1)):
        with pytest.raises(GoalError):
            goals.amend_pending(g,revision,bad,True,actor)
    with pytest.raises(GoalError,match='archivo concreto'):
        goals.check_files([card("T2","git_changed",path="demo")],auth)
    with pytest.raises(GoalError,match='sin Git'):
        goals.amend_pending(g,rev,original,True,'owner')
    goals.amend_pending(g,rev,corrected,True,'owner')
    with pytest.raises(GoalError):
        goals.amend_pending(g,rev,corrected,True,'owner')
    q=goals.get(g)
    assert q['paused'] and q['revision']==rev+1 and json.loads(q['authority'])['destination']==''
    assert json.loads(db.one('select value from settings where key=?',(f'goal-plan-before:{g}:{rev}',))[0])['plan']==original
    assert [j['id'] for j in db.jobs()]==[attempted]

def zipped(name='LEEME.txt'):
    out=io.BytesIO()
    with zipfile.ZipFile(out,'w') as package:package.writestr(name,b'contenido')
    return out.getvalue()

def test_goal_package_link_checks_authority_and_hash(env,monkeypatch):
    e=env; root=repo(e.proj/'app');(root/'demo').mkdir()
    app=create_app(e.cfg,e.db,InertDispatcher(),e.herdr,b'x'*32,
                   reviewer=Reviewer(e.db,ReviewStore(e.cfg.data_dir/'r.db'),allow_calls=True))
    rt=e.db.wake_goals.__self__;rt.remotes=Manager(e.db,root)
    monkeypatch.setattr(rt,'repo',lambda q:root)
    monkeypatch.setattr(rt.new_acp,'blocked',lambda q:'')
    auth=dict(verification_version=1,model='gemma',destination='',owner='',channel='',human=False,new_checkout=str(root),allowed_paths=['demo'])
    goals=rt.goals;g=goals.draft(**qargs(authority=auth,by=HDR['tailscale-user-login']))
    plan=[card('T1','artifact_test',path='demo/out.zip',text='zip_package')]
    rev=goals.save(g,1,plan);goals.approve(g,rev)
    rule=plan[0]['criteria'][0];payload=zipped()
    assert not evaluate(rule,zipped('../escape'))[0] and not evaluate(rule,b'not a zip')[0]
    f=root/'demo/out.zip';f.write_bytes(payload)
    with TestClient(app,client=('127.0.0.1',4555)) as web:
        url=f'/goals/{g}/packages/T1/0'
        assert web.get(url,headers=HDR).status_code==404
        j=goals.dispatch(g,plan[0],goals.items(g)[0],{},'')
        proof=dict(job=j,criterion=digest(rule),receipt='r',**observe(rule,root,auth,'','r'))
        goals.outcome(g,plan[0],j,{'0':proof},[],'')
        result=web.get(url,headers=HDR)
        assert result.content==payload and result.headers['content-type']=='application/zip'
        assert url in web.get('/goals/'+g,headers=HDR).text
        f.write_bytes(zipped('otro.txt'))
        assert web.get(url,headers=HDR).status_code==404


def test_browser_opt_out_with_project_policy_and_amend_same_goal(env,monkeypatch):
    from html.parser import HTMLParser
    class Fields(HTMLParser):
        def handle_starttag(self,tag,attrs):
            v=dict(attrs)
            if tag=='input' and v.get('name') in ('csrf','key'):
                self.fields[v['name']]=v['value']
    e=env;root=repo(e.proj/'check');run(root,'switch','-qc','work')
    reviewer=Reviewer(e.db,ReviewStore(e.cfg.data_dir/'r.db'),allow_calls=True)
    reviewer.store.save_profile(dict(id='gemma',label='Gemma',mode='completion',provider='local_openai',model='test',api_base='http://127.0.0.1:18081/v1'),0)
    app=create_app(e.cfg,e.db,InertDispatcher(),e.herdr,b'x'*32,reviewer=reviewer)
    rt=e.db.wake_goals.__self__;rt.remotes=Manager(e.db,root)
    rt.goals.configure('demo',HDR['tailscale-user-login'],'integration','manual',0)
    with TestClient(app,client=('127.0.0.1',4555)) as web:
        ins=Fields();ins.fields={};ins.feed(web.get('/goals/new',headers=HDR).text)
        args=dict(ins.fields,objective='Aplicación',scope='Sólo app',profile='gemma',binding=digest(rt.bindings()[0]),allowed_paths='app/')
        def post(path,data):
            return web.post(path,data=data,headers=HDR,follow_redirects=False)
        assert post('/goals',dict(args,destination='foreign')).status_code==409
        r=post('/goals',args);assert r.status_code==303
        url=r.headers['Location'];g=url.split('/')[-1]
        q=rt.goals.get(g);auth=json.loads(q['authority'])
        assert auth['delivery_only'] and auth['destination']==auth['owner']==auth['channel']=='' and auth['allowed_paths']==['app']
        plan=[card('T1'),card('T2')]
        rev=rt.goals.save(g,1,plan);rt.goals.approve(g,rev)
        rt.goals.pause(g,True)
        assert 'Corregir tarjetas pendientes' in web.get(url,headers=HDR).text
        data=dict(csrf=ins.fields['csrf'],revision=rev,title_1='Nueva comprobación')
        assert post(url+'/amend',data).status_code==303
        assert post(url+'/amend',data).status_code==409
        assert json.loads(rt.goals.get(g)['plan'])[1]['title']=='Nueva comprobación'
        assert rt.goals.get(g)['paused'] and not e.db.jobs()


def test_checkout_relative_scope_reaches_initial_dispatch_and_followup(tmp_path):
    db = DB(tmp_path / 'app.sqlite')
    goals = Goals(db)
    auth = dict(destination='', channel='', owner='', allowed_paths=['audio', 'paquetes/entrega.zip'],
                delivery_only=True)
    g = goals.draft(**qargs(authority=auth, scope='Carpeta propia dentro del proyecto demo'))
    first = card('T1')
    rev = goals.save(g, 1, [first])
    goals.approve(g, rev)
    job = goals.dispatch(g, first, goals.items(g)[0], {}, '')
    goals.outcome(g, first, job, {}, ['Falta el plan editable'], '')
    second = goals.dispatch(g, first, goals.items(g)[0], {}, '', 'Completa sólo lo pendiente')
    for jid in (job, second):
        text = db.job(jid)['instructions']
        assert 'Rutas de escritura aprobadas, relativas a la raíz del checkout: ["audio","paquetes/entrega.zip"]' in text
        assert 'No hagas commits' in text
    assert db.job(second)['task_id'] == db.job(job)['task_id']


def test_functional_trial_failed_bytes_correction_and_pass(env, monkeypatch):
    import re
    e=env
    root=repo(e.proj/'shop')
    app=create_app(e.cfg,e.db,InertDispatcher(),e.herdr,b'x'*32)
    rt=e.db.wake_goals.__self__
    monkeypatch.setattr(rt,'repo',lambda q:root)
    monkeypatch.setattr(rt,'tick',lambda:None)
    rt.remotes=Manager(e.db,root)
    monkeypatch.setattr(rt.new_acp,'blocked',lambda q:'')
    auth=dict(destination='',channel='',owner='',human=True,model='gemma',
              new_checkout=str(root),allowed_paths=['entrega.zip'])
    g=rt.goals.draft(**qargs(authority=auth,by=HDR['tailscale-user-login']))
    G=rt.goals
    original=card('T1','artifact_test',path='entrega.zip',text='zip_package')
    rev=G.save(g,1,[original])
    G.approve(g,rev)
    dest=root/'entrega.zip'
    def submit(task, payload):
        dest.write_bytes(payload)
        row=next(i for i in G.items(g) if i['name']==task['id'])
        job=G.dispatch(g,task,row,{},'')
        rule=task['criteria'][0]
        proof=dict(job=job,criterion=digest(rule),receipt='r',**observe(rule,root,auth,'','r'))
        G.outcome(g,task,job,{'0':proof},[],'')
        G.close(g)
        return job, proof['sha256']
    original_bytes=zipped()
    job,sha=submit(original,original_bytes)
    assert G.get(g)['state']=='functional'
    path='/goals/'+g
    with TestClient(app,client=('127.0.0.1',4555)) as web:
        def form(outcome,job,sha):
            html=web.get(path,headers=HDR).text
            token=re.search(r'name="csrf" value="([^"]+)"',html)[1]
            return dict(csrf=token,revision=str(G.get(g)['revision']),job=job,sha=sha,path='entrega.zip',
                        outcome=outcome,observed='La entrada de prueba devuelve el contenido incorrecto.')
        def send(data):
            return web.post(path+'/package-trial',data=data,headers=HDR,follow_redirects=False)
        data=form('failed',job,sha)
        assert send(dict(data,sha='0'*64)).status_code==409
        dest.write_bytes(zipped('wrong'))
        assert send(data).status_code==409
        dest.write_bytes(original_bytes)
        assert send(data).status_code==303
        assert send(data).status_code==409
        assert web.get(path+'/packages/T1/0',headers=HDR).status_code==404
        assert len(G.items(g))==2 and G.get(g)['state']=='active'
        next_task=json.loads(G.get(g)['plan'])[-1]
        assert next_task['after']==['T1'] and next_task['criteria']==original['criteria']
        assert e.db.one("select outcome from goal_package_trials where sha256=?",(sha,))[0]=='failed'
        # A fresh success report about the same rejected archive is insufficient.
        retry=G.dispatch(g,next_task,G.items(g)[-1],{},'')
        rt.remotes.finish(retry,'')
        monkeypatch.setattr(rt.new_acp,'reconcile',lambda q,j: None)
        rt.assess(G.get(g),G.items(g)[-1],next_task)
        assert G.items(g)[-1]['state']=='followup'
        check=json.loads(e.db.one("select message from events where job_id=? and kind='goal_check_0'",(retry,))[0])
        assert check['status']=='contradicted' and check['sha256']==sha
        job2,sha2=submit(next_task,zipped('corregido.txt'))
        assert sha2!=sha and G.get(g)['state']=='functional'
        passed=form('passed',job2,sha2)
        passed['observed']='El cliente recuperó el contenido autorizado y se reprodujo íntegro.'
        assert send(passed).status_code==303
        assert G.get(g)['state']=='await_accept' and len(e.db.jobs())==3


def test_upgrade_existing_database_adds_package_trials(tmp_path):
    import sqlite3
    dbpath=tmp_path/'app.sqlite'
    db=DB(dbpath)
    with db.tx() as c:
        c.execute('DROP TABLE goal_package_trials')
        c.execute('PRAGMA user_version=6')
    upgraded=DB(dbpath)
    assert upgraded.one('SELECT count(*) FROM goal_package_trials')[0]==0
    from orchestrator.db import SCHEMA_VERSION
    assert upgraded.one('PRAGMA user_version')[0]==SCHEMA_VERSION


def test_upgrade_v8_preserves_existing_second_readings(tmp_path):
    path = tmp_path / "v8.sqlite"
    db = DB(path)
    with db.tx() as tx:
        tx.execute("DROP TABLE goal_plan_audits")
        tx.execute("PRAGMA user_version=8")
    upgraded = DB(path)
    assert upgraded.one("SELECT COUNT(*) FROM goal_plan_audits")[0] == 0
    assert upgraded.one("SELECT COUNT(*) FROM goal_plan_readings")[0] == 0


def test_completed_html_and_legacy_event_in_browser(env,monkeypatch):
    from orchestrator import goal_phases, goal_checkout
    from orchestrator.goals import enc
    root=repo(env.proj/"checkout")
    src=root/"app/src";src.mkdir(parents=True)
    name="panel.html";payload=b"<html>Producto</html>"
    (src/name).write_bytes(payload)
    auth=dict(new_checkout=str(root),allowed_paths=["app"],destination="",channel="",owner="",model="gemma",human=False)
    goal_phases.freeze(env.db,"demo",dict(workflow="app"),auth)
    app=create_app(env.cfg,env.db,InertDispatcher(),env.herdr,b"x"*32,
                   reviewer=Reviewer(env.db,ReviewStore(env.cfg.data_dir/"review.db"),allow_calls=True))
    rt=env.db.wake_goals.__self__; monkeypatch.setattr(rt,"repo",lambda q: root)
    monkeypatch.setattr(rt.new_acp,"blocked",lambda q:"")
    goals=rt.goals
    g=goals.draft(**qargs(authority=auth,objective="Entregar panel.html",by=HDR["tailscale-user-login"]))
    rows=[dict(phase=s["id"],title=s["title"],work="Verificar",input="Abrir",action="Leer",
               expected="Producto",reference="Página vacía") for s in auth["workflow"]["stages"]]
    check=dict(reference="Entregar panel.html",input="Inicio",action="Abrir",kind="browser_text",target="body",expected="Producto")
    plan=goal_phases.compile_plan(dict(phases=rows,checks=[check]),auth["workflow"],["Entregar panel.html"])
    goals.approve(g,goals.save(g,1,plan))
    sha=goal_checkout.fingerprint(root,"app/src")
    for card in plan:
        item=next(i for i in goals.items(g) if i["name"]==card["id"])
        job=goals.dispatch(g,card,item,{},"")
        proof=dict(index=0,job=job,criterion=digest(card["criteria"][0]),receipt="recibo",status="met",observed="Medido")
        if card["id"]=="deliver":
            proof.update(functional_checks=[dict(origin="Ejecutor",target="body",expected="Producto",evidence="A"*2100)],source_sha256=sha)
            env.db.event(job,"goal_check_0",enc(proof))  # Historical DB truncation.
        goals.outcome(g,card,job,{"0":dict(proof,kind="Comprobado por AIO")},[],"")
    goals.close(g,checkout=root)
    url=f"/goals/{g}/product/{sha}"
    with TestClient(app,client=("127.0.0.1",4555)) as web:
        view=web.get(f"/goals/{g}",headers=HDR)
        assert view.status_code==200 and url in view.text and "Medido" in view.text
        result=web.get(url,headers=HDR)
        assert result.content==payload and result.headers["content-disposition"]=='attachment; filename="panel.html"'
        assert result.headers["content-type"]=="application/octet-stream"
        assert web.get(url,headers={**HDR,"tailscale-user-login":"other@example.com"}).status_code in (403,404)
        (src/name).write_text("Cambio posterior")
        assert web.get(url,headers=HDR).status_code==404
        assert len(goals.items(g))==5
