import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator.db import DB
from orchestrator.goal_checks import evaluate, observe
from orchestrator.goal_runtime import Runtime
from orchestrator.goals import GoalError, digest, manifest
from test_supervised_goals import Manager, qargs, repo, run, write

CASES = json.loads((Path(__file__).resolve().parents[1]/'docs/examples/supervision/planes.json').read_text())


@pytest.mark.parametrize('case', CASES, ids=lambda c:c['id'])
def test_plan_with_bad_delivery_recovery_and_restart(tmp_path,case):
    from orchestrator.goal_git import sha
    db = DB(tmp_path/'state')
    checkout = repo(tmp_path/'work')
    run(checkout,'switch','-qc','t1')
    folder = case['folder']
    (checkout/folder).mkdir(parents=True)
    manager = Manager(db,checkout)
    calls = []
    def supervisor(_,q,mode,payload,key):
        calls.append(key)
        if mode == 'plan':
            if len(calls)==1:
                return {'tasks':[dict(case['plan'][0],after=['T3'])]}
            assert 'corrección' in payload
            return {'tasks':case['plan']}
        assert mode=='evidence'
        return {'items':[dict(index=v['index'],status='met',source='report',
                              quote=payload['evidence'][0]['content']) for v in payload['criteria']]}
    def runtime():
        return Runtime(SimpleNamespace(goal_channels={}),db,None,manager,call=supervisor)
    rt = runtime()
    auth = dict(verification_version=1,work_branch='t1',destination='integration',
                owner='dot',channel='manual',human=False,allowed_paths=[folder])
    g = rt.goals.draft(**qargs(authority=auth,objective=case['title'],scope=case['scope']))
    rt.tick()
    assert rt.goals.get(g)['state']=='draft' and not db.jobs() and len(calls)==2
    revision=rt.goals.get(g)['revision']
    rt.goals.approve(g,revision);rt.goals.approve(g,revision)
    def current(n):
        rt.tick()
        return rt.goals.items(g)[n]['job']
    def finish(jid,head,summary):
        manager.finish(jid,head)
        body=json.dumps(dict(source='acp_agent_report',report=dict(summary=summary,
                            declared_outcome='completed',criteria=[])))
        manager.receipt['evidence']=[dict(kind='result',id='report',content=body,
                                          sha256=hashlib.sha256(body.encode()).hexdigest())]
    # Every Git proof is pinned to a commit attributable to the corresponding return.
    first=current(0)
    marker=write(checkout,folder+'/sources.txt','Evidencia sintética del plan')
    finish(first,marker,'Análisis del riesgo, origen y limitaciones. Versión '+marker)
    rt.tick()
    assert rt.goals.items(g)[0]['state']=='verified'
    jid=current(1)
    rel=case['plan'][1]['criteria'][0]['path']
    bad=write(checkout,rel,case['initial'])
    rt.goals.pause(g,True)
    finish(jid,bad,'Declaro que el archivo es correcto en '+bad)
    rt.tick()
    assert rt.goals.items(g)[1]['state']=='running' and len(db.jobs())==2
    rt.goals.pause(g,False)
    manager.receipt['identity']['thread_id']='another'
    rt.tick()
    assert not db.one("SELECT 1 FROM events WHERE job_id=? AND kind LIKE 'goal_check_%'",(jid,))
    manager.receipt['identity']['thread_id']='s7'
    rt.tick()
    item=rt.goals.items(g)[1]
    assert item['state']=='followup' and rt.goals.items(g)[2]['job'] is None
    event=json.loads(db.one("SELECT message FROM events WHERE job_id=? AND kind='goal_check_0'",(jid,))[0])
    assert event['status']=='contradicted' and event['source'].startswith(bad)
    assert json.loads(item['result'])['1']['status']=='met'
    rt=runtime()
    second=current(1)
    rt.tick()
    assert second!=jid and len(db.jobs())==3 and db.job(second)['task_id']==db.job(jid)['task_id']
    good=write(checkout,rel,case['corrected'])
    finish(second,good,'Corrección dirigida en el commit '+good)
    rt.tick()
    item=rt.goals.items(g)[1]
    assert item['state']=='verified'
    proof=json.loads(item['result'])['0']
    assert proof['sha256']==hashlib.sha256(case['corrected'].encode()).hexdigest()
    assert proof['receipt']==digest(manager.receipt) and proof['job']==second
    last=current(2)
    good=write(checkout,folder+'/decision.txt','Decisión de la fixture')
    finish(last,good,'Recomendación con límites y siguiente paso según la evidencia. '+good)
    rt.tick()
    assert all(i['state']=='verified' for i in rt.goals.items(g))
    rt.tick()
    assert len(db.jobs())==4 and not db.reservations()
    # The transport fixture cannot acknowledge or integrate on behalf of a recipient.
    assert not db.one("SELECT 1 FROM goal_deliveries WHERE state IN ('received','integrated')")


def test_file_source_guards_and_strict_json(tmp_path):
    c=CASES[0]['plan'][1]['criteria'][0]
    for raw in (b'{"plazas":"42"}',b'{"plazas":42,"plazas":42}',b'{"plazas":true}',b'bad',b'{"plazas":NaN}'):
        assert evaluate(c,raw)[0] is False
    r=tmp_path/'checkout';r.mkdir()
    auth=dict(new_checkout=str(r),allowed_paths=['out'],destination='')
    c=dict(c,path='out/data.json')
    assert observe(c,r,auth,'','r')['status']=='contradicted'
    (r/'out').mkdir(); private=tmp_path/'elsewhere'; private.write_text('{"plazas":42}')
    f=r/c['path']; f.symlink_to(private)
    assert observe(c,r,auth,'','r')['status']=='unknown'
    f.unlink();f.write_bytes(private.read_bytes())
    assert observe(c,r,auth,'','r')['status']=='met'
    assert observe(c,r,dict(auth,allowed_paths=['other']),'','r')['status']=='unknown'
    f.write_bytes(b'x'*262145)
    assert observe(c,r,auth,'','r')['status']=='unknown'
    with pytest.raises(GoalError):
        manifest([dict(CASES[0]['plan'][0],criteria=[dict(c,kind='artifact_test',text='arbitrary-command')])])


def test_unreadable_source_reobserved_without_agent_and_freezes_approved_rule(tmp_path,monkeypatch):
    from orchestrator import goal_runtime
    case=CASES[0]
    checkout=repo(tmp_path/'work')
    run(checkout,'switch','-qc','t1')
    (checkout/case['folder']).mkdir(parents=True)
    db=DB(tmp_path/'db'); manager=Manager(db,checkout)
    criterion=case['plan'][1]['criteria'][0]
    plan=[dict(case['plan'][0],criteria=[criterion])]
    rt=Runtime(SimpleNamespace(goal_channels={}),db,None,manager,call=lambda *_:{'tasks':plan})
    auth=dict(verification_version=1,work_branch='t1',destination='integration',owner='dot',channel='manual',
              human=False,allowed_paths=[case['folder']])
    g=rt.goals.draft(**qargs(authority=auth));rt.tick()
    revision=rt.goals.get(g)['revision']
    with pytest.raises(GoalError):
        rt.goals.save(g,revision,[dict(plan[0],criteria=[dict(criterion,path='private.json')])])
    rt.goals.approve(g,revision)
    with pytest.raises(GoalError):
        rt.goals.save(g,revision,[dict(plan[0],criteria=[dict(criterion,text='{"field":"plazas","equals":41}')])])
    rt.tick()
    jid=rt.goals.items(g)[0]['job']
    head=write(checkout,criterion['path'],case['corrected'])
    manager.finish(jid,head); original=goal_runtime.observe
    raw=json.dumps(dict(source='acp_agent_report',report=dict(summary=head,declared_outcome='completed',criteria=[])))
    manager.receipt['evidence']=[dict(kind='result',id='r',content=raw,sha256=hashlib.sha256(raw.encode()).hexdigest())]
    monkeypatch.setattr(goal_runtime,'observe',lambda *args:dict(status='unknown',observed='lectura pendiente',source=head))
    rt.tick();rt.tick()
    assert rt.goals.items(g)[0]['state']=='running' and len(db.jobs())==1
    rt=Runtime(SimpleNamespace(goal_channels={}),db,None,manager,call=lambda *_:pytest.fail('llamada inesperada'))
    monkeypatch.setattr(goal_runtime,'observe',original)
    rt.tick();rt.tick()
    assert rt.goals.items(g)[0]['state']=='verified' and len(db.jobs())==1
    events=[json.loads(e['message'])['status'] for e in db.events(jid) if e['kind']=='goal_check_0']
    assert events==['unknown','met']


def test_local_review_recovers_original_receipt_after_restart(tmp_path,monkeypatch):
    import time
    db=DB(tmp_path/'state')
    m=Manager(db)
    calls=[]
    def model(_,q,mode,payload,rid):
        calls.append(rid)
        if len(calls)==1:
            raise TimeoutError('fixture')
        return {'items':[{'index':0,'status':'met','source':'report','quote':payload['evidence'][0]['content']}]}
    def runtime():
        return Runtime(SimpleNamespace(goal_channels={}),db,None,m,call=model)
    rt=runtime()
    g=rt.goals.draft(**qargs(pid='gemma4-12b-qat',authority=dict(verification_version=1,work_branch='',destination='',
                              owner='',channel='',human=True)))
    rev=rt.goals.save(g,1,[CASES[0]['plan'][0]])
    rt.goals.approve(g,rev);rt.tick()
    jid=rt.goals.items(g)[0]['job'];m.finish(jid,'')
    body=json.dumps(dict(source='acp_agent_report',report=dict(summary='El riesgo concreto son referencias duplicadas.')))
    m.receipt['evidence']=[dict(kind='result',id='report',content=body)]
    rt.tick()
    assert rt.goals.items(g)[0]['state']=='running'
    rt=runtime();rt.tick()
    assert len(calls)==1 and len(db.jobs())==1
    now=time.time();monkeypatch.setattr(time,'time',lambda:now+16)
    rt.tick();rt.tick()
    assert calls[1]==calls[0]+':recheck' and len(db.jobs())==1
    assert rt.goals.get(g)['state']=='await_accept'


def test_model_predecessors_are_not_silently_reversed():
    from orchestrator.goal_model import decode_local_plan
    tasks=CASES[0]['plan']
    def wire(row,prev):
        return {**{k:v for k,v in row.items() if k!='after'},'requisitos_previos':prev}
    assert manifest(decode_local_plan({'tasks':[wire(t,t['after']) for t in tasks]})['tasks'])==tasks
    with pytest.raises(GoalError):
        manifest(decode_local_plan({'tasks':[wire(t,p) for t,p in zip(tasks,[['T2'],['T3'],[]])]})['tasks'])
    with pytest.raises(GoalError):
        decode_local_plan({'tasks':[dict(tasks[0],requisitos_previos=[])]})


def test_answer_excerpt_points_into_actual_report():
    from orchestrator.goal_model import answer_excerpts, resolve_excerpts
    from orchestrator.goals import GoalError
    report = {"id":"native-report","content":"La ocupación supera la capacidad.\nEl máximo comprobado es 42."}
    assert not answer_excerpts("Contenido de la respuesta: Análisis de riesgo.", [{"criterion":"Análisis de riesgo"}])
    refs = answer_excerpts(report["content"])
    assert refs == {"R1":"La ocupación supera la capacidad.","R2":"El máximo comprobado es 42."}
    row = {"index":0,"status":"contradicted","source":"R1"}
    resolve_excerpts({"items":[row]},refs,report)
    assert row["source"] == report["id"] and row["quote"] in report["content"]
    with pytest.raises(GoalError):
        resolve_excerpts({"items":[{"status":"met","source":"inventado"}]},refs,report)


def test_upgrade_regrades_only_the_original_verified_receipt(tmp_path):
    db = DB(tmp_path/'state')
    manager = Manager(db)
    def model(_,q,mode,payload,rid):
        assert payload['answer_source']=='report'
        return {'items':[dict(index=0,status='met',source='report',quote='La fuente contiene IDs duplicados.')]}
    rt=Runtime(SimpleNamespace(goal_channels={}),db,None,manager,call=model)
    g=rt.goals.draft(**qargs(pid='gemma4-12b-qat',authority=dict(verification_version=1,work_branch='',
                              destination='',owner='',channel='',human=True)))
    rev=rt.goals.save(g,1,[CASES[1]['plan'][0]])
    rt.goals.approve(g,rev);rt.tick()
    jid=rt.goals.items(g)[0]['job'];manager.finish(jid,'')
    body=json.dumps(dict(source='acp_agent_report',report=dict(summary='La fuente contiene IDs duplicados.')))
    manager.receipt['evidence']=[dict(kind='result',id='report',content=body)]
    note='Gemma declaró el criterio cumplido pero no aportó una cita verificable.'
    with db.tx() as c:
        c.execute("UPDATE goal_items SET state='stalled',note=? WHERE job=?",(note,jid))
    rt.tick();rt.tick();rt.tick()
    assert len(db.jobs())==1 and rt.goals.items(g)[0]['state']=='verified'
    assert len([e for e in db.events(jid) if e['kind']=='goal_citation_upgrade'])==1


CROSS_CHECKS = {
    'reservas': 'Inventario de referencia: 19 dobles y 4 individuales',
    'catalogo': 'Identidades esperadas según la muestra: A y B',
    'liquidacion': 'Importes de referencia en céntimos: 110, 40 y 70',
    'distribucion': 'Contrato de bytes: ASCII y sin salto final',
    'incidencia': 'Estado del aviso y estado de la ejecución son independientes',
}


@pytest.mark.parametrize('case', CASES, ids=lambda c:c['id'])
def test_five_card_parallel_predecessors_and_final_gate(tmp_path,case):
    db=DB(tmp_path/'state')
    checkout=repo(tmp_path/'work')
    run(checkout,'switch','-qc','t1')
    (checkout/case['folder']).mkdir(parents=True)
    manager=Manager(db,checkout)
    rt=Runtime(SimpleNamespace(goal_channels={}),db,None,manager,call=lambda *_: pytest.fail('unexpected model call'))
    cross=CROSS_CHECKS[case['id']]
    def literal(task,title,text,after):
        return dict(id=task,title=title,instructions='Documenta el dato facilitado: '+text,
                    criteria=[dict(kind='receipt_text',label='En el informe figura el dato',text=text)],after=after)
    plan=[literal('T1','Delimitar el encargo',case['title'],[]),
          literal('T2','Contrastar la entrada independiente',cross,['T1']),
          dict(case['plan'][1],id='T3',after=['T1']),
          literal('T4','Reunir las dos comprobaciones','Referencia y artefacto contrastados',['T2','T3']),
          literal('T5','Documentar alcance del cierre','Sólo se ha verificado el contrato aprobado',['T4'])]
    initiator=rt.goals
    g=initiator.draft(**qargs(authority=dict(verification_version=1,work_branch='t1',destination='integration',
                              owner='dot',channel='manual',human=True,allowed_paths=[case['folder']])))
    rev=initiator.save(g,1,plan);initiator.approve(g,rev);rt.tick()
    def card(n):
        return initiator.items(g)[n-1]
    def finish(n,head,report):
        jid=card(n)['job']
        manager.finish(jid,head)
        body=json.dumps(dict(source='acp_agent_report',report=dict(summary=report+' '+head,declared_outcome='completed',criteria=[])))
        manager.receipt['evidence']=[dict(kind='result',id='r',content=body,sha256=hashlib.sha256(body.encode()).hexdigest())]
        rt.tick()
    anchor=case['folder']+'/evidence.txt'
    finish(1,write(checkout,anchor,'1'),case['title'])
    rt.tick()
    assert card(2)['job'] and card(3)['job'] and not card(4)['job']
    rule=case['plan'][1]['criteria'][0]
    finish(3,write(checkout,rule['path'],case['initial']),'Declaro que ya cumple.')
    assert card(3)['state']=='followup' and card(2)['state']=='running'
    rt.tick()
    finish(2,write(checkout,anchor,'2'),cross)
    assert card(2)['state']=='verified' and not card(4)['job'] and not card(5)['job']
    finish(3,write(checkout,rule['path'],case['corrected']),'Corrección del mismo artefacto')
    rt.tick()
    assert card(3)['state']=='verified' and card(4)['job'] and not card(5)['job']
    finish(4,write(checkout,anchor,'4'),plan[3]['criteria'][0]['text'])
    rt.tick()
    finish(5,write(checkout,anchor,'5'),plan[4]['criteria'][0]['text'])
    rt.tick()
    assert [i['state'] for i in initiator.items(g)]==['verified']*5
    assert len(db.jobs())==6 and not db.reservations()
    assert not db.one("SELECT 1 FROM goal_deliveries WHERE state IN ('received','integrated')")
