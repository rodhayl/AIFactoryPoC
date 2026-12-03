"""Opt-in checks with the installed local model and isolated application/transport fixtures."""
import json
import os
import sqlite3

import pytest
from pathlib import Path
from types import SimpleNamespace
from test_reviews import env, submit as review_submit, SCOPE
from test_remote_git import channel, remote_manager, git
from test_status_investigation_069 import activate, roundtrip, assert_passive, EVENT_KIND
from orchestrator import model_questions as mq, ticket_preparation as prep
from orchestrator.review_credentials import ReviewCredentials, DIRECTORY
from orchestrator.reviews import Reviewer, ReviewStore, snapshot, sdk_response
from orchestrator.goal_model import completion

PROFILE_DIR = os.environ.get('AIO_REAL_GEMMA_PROFILE_DIR')
pytestmark = pytest.mark.skipif(not PROFILE_DIR, reason='Requires the existing local Gemma profile')

def profile():
    base=Path(PROFILE_DIR).resolve()
    with sqlite3.connect((base/'reviews.sqlite').as_uri()+'?mode=ro',uri=True) as c:
        p=json.loads(c.execute('SELECT data FROM profiles WHERE id=?',(prep.MODEL,)).fetchone()[0])
        p["revision"]=c.execute("select revision from profiles where id=?",(prep.MODEL,)).fetchone()[0]
    assert prep._local_profile(p)
    return p,ReviewCredentials(base/DIRECTORY).read(p['credential_ref'])

def test_passive(channel,monkeypatch):
    x=channel
    jid,did=activate(x,monkeypatch,'gemma')
    manifest=git(x.work,'rev-parse','HEAD:requests.json')
    p,k=profile()
    x.m.status_reviewer.store=SimpleNamespace(profile=lambda _:p,resolve_credential=lambda _:k)
    for stage in ('route','diagnosis'):
        current=mq.policy(x.db,x.b.project_id)
        mq.save(x.db,x.b.project_id,dict(question_role=stage,question=current['effective'][stage]+' Conserva las referencias disponibles.',question_version=current['etag']))
    first,_=roundtrip(x,9901,'¿Qué conclusión podemos sostener ahora?',did)
    x.clock[0]+=2
    x.db.event(jid,EVENT_KIND,'Correlated check failed.')
    child,_=roundtrip(x,9902,'¿En qué discrepan el mensaje del agente y el evento sobre la misma comprobación?',did,first)
    assert first['investigation']['selected_by']=='model' and child['investigation']['selected_by']=='question'
    for o in (first,child):
        assert o['interpretation']['quote'] in next(r['excerpt'] for r in o['evidence'] if r['id']==o['interpretation']['reference'])
    assert first['request_id']==child['parent_query_id']
    uses=mq.usages(x.db,'project:'+x.b.project_id)
    for stage in ('route','diagnosis'):
        assert uses[stage]['question_sha']==mq.fingerprint(mq.policy(x.db,x.b.project_id)['effective'][stage])
    assert uses['diagnosis']['observation']==child['request_id']
    assert_passive(x,manifest,jid,did)

def test_local_stages(env,monkeypatch):
    p,k=profile()
    for stage,msg in [('ticket','Sugiere una forma observable de conservar el resultado.'),('opinion','Indica qué criterio carece de una prueba observable.'),('recovery','Elige continuar sólo lo pendiente cuando falta una comprobación.')]:
        mq.save(env.db,'demo',dict(question_role=stage,question=msg,question_version=mq.policy(env.db,'demo')['etag']))
    reviewer=Reviewer(env.db, ReviewStore(env.cfg.data_dir/'test-review.sqlite'),allow_calls=True)
    store=reviewer.store
    monkeypatch.setattr(store,'profile',lambda _:p)
    monkeypatch.setattr(store,'resolve_credential',lambda _:k)
    prepare=prep.Preparer(env.db,store)
    from test_ticket_preparation import client,submit
    cl,_=client(env);jid,_=submit(cl)
    assert prepare.step()
    assert prep.read_note(env.db,env.db.job(jid)), prep.unavailable_reason(env.db,env.db.job(jid))
    assert mq.usages(env.db,'project:demo')['ticket']['job']==jid
    goal=dict(id='qa-fixture',supervisor=prep.MODEL,profile_rev=p['revision'],project='demo',authority=json.dumps({'model_questions':mq.policy(env.db,'demo')['effective']}))
    value=completion(reviewer,goal,'recovery',dict(objetivo='Comprobar la entrega.',criterios=['Falta comprobar la apertura del archivo.'],diagnostico='criteria',opciones=['report','remaining']), 'qa:recovery')
    assert value['next'] in ('report','remaining')
    receipt=mq.usages(env.db,'goal:qa-fixture')['recovery']
    assert receipt['question_sha']==mq.fingerprint(mq.policy(env.db,'demo')['effective']['recovery'])

def test_opinion(env):
    p,k=profile()
    policy=mq.policy(env.db,'demo')
    mq.save(env.db,'demo',dict(question_role='opinion',question='Indica qué criterio carece de una prueba observable.',question_version=policy['etag']))
    job,_=review_submit(env); s=snapshot(env.db,job,scope=SCOPE,profile=p)
    assert s['review_question'].startswith('Indica qué criterio')
    result,meta=sdk_response(p,s,api_key=k)
    assert set(result['criteria'])=={str(row['id']) for row in s['criteria']}
    assert meta['question_sha']==mq.fingerprint(s['review_question']) and meta['effective_model']==prep.MODEL
