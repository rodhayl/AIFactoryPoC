"""Synthetic operations acceptance. No real network, app state, keys or dispatch."""
import importlib.metadata
import json
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from orchestrator.reviews import Reviewer, ReviewStore, ReviewError, compact, profile_from_fields, sdk_response, snapshot, digest
from orchestrator.review_diagnostics import profile_diagnostics, classify_error
from orchestrator.review_inbox import inbox, freshness
from orchestrator.review_benchmark import run_corpus
from orchestrator.web import create_app
from test_orchestrator import env, submit
from test_reviews import evidence, configured, run, obs, response, H, SCOPE
from test_review_http_independent import NoDispatch


def fail_network(*args, **kwargs): raise AssertionError("Network forbidden in synthetic operations tests")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr(socket, "create_connection", fail_network)
    monkeypatch.setattr(socket.socket, "connect", fail_network)


def fixture_profile(store):
    p=store.profile('simulation');p.pop('revision');p['model']='fixture-v1';store.save_profile(p,1)


def test_http_inbox_profiles_and_history_are_read_only(env,tmp_path,monkeypatch):
    jid,_=submit(env); evidence(env,jid)
    store,review=configured(env,tmp_path)
    fixture_profile(store); rid=run(review,jid,observations=obs('met','met'))
    c=TestClient(create_app(env.cfg,env.db,NoDispatch(),env.herdr,b'q'*32,reviewer=review),client=('127.0.0.1',8000))
    monkeypatch.setenv('AIORQ_MODEL_JEV_KEY','SYNTHETIC_DO_NOT_DISPLAY')
    before=list(env.db.conn().iterdump()),list(store.conn().iterdump())
    for url in ('/reviews','/reviews?origin=simulation','/review-profiles',f'/jobs/{jid}/reviews'):
        r=c.get(url,headers=H);assert r.status_code==200
        assert 'SYNTHETIC_DO_NOT_DISPLAY' not in r.text
        assert 'succeeded' in r.text or url=='/review-profiles'
    assert before==(list(env.db.conn().iterdump()),list(store.conn().iterdump()))
    assert rid in c.get('/reviews?origin=simulation',headers=H).text
    assert c.get('/reviews?page=no',headers=H).status_code==400
    assert c.get('/reviews?origin=bad',headers=H).status_code==400
    assert c.get('/reviews',headers={**H,'tailscale-user-login':'bad@example.com'}).status_code==403
    assert c.post('/reviews',headers=H).status_code==405


@pytest.mark.parametrize('code,category',[(401,'authentication'),(403,'permission'),(429,'quota_or_rate_limit'),(408,'timeout'),(504,'timeout'),(500,'provider_unavailable'),(400,'request_rejected')])
def test_failure_history_safe_and_no_automatic_replay(env,tmp_path,code,category):
    jid,_=submit(env);calls=[]
    class Bad(Exception):
        status_code=code
        def __str__(self): raise AssertionError('Never serialize exception')
    def transport(*a):calls.append(1);raise Bad('PRIVATE_PROMPT_TOKEN')
    store,review=configured(env,tmp_path,transport,True)
    before=list(env.db.conn().iterdump())
    rid=run(review,jid,'jev');assert run(review,jid,'jev')==rid
    r=store.history(jid)[0]
    assert r['result']['diagnostic']['category']==category
    assert r['result']['audit']['duration_ms']>=0
    assert r['result']['diagnostic']['billing']=='unknown'
    assert 'PRIVATE_PROMPT_TOKEN' not in compact(r)
    assert calls==[1] and before==list(env.db.conn().iterdump())


@pytest.mark.parametrize('error,category',[(TimeoutError(),'timeout'),(type('APIConnectionError',(Exception,),{})(),'connection'),(ReviewError(),'invalid_response'),(RuntimeError(),'unknown')])
def test_error_categories(error,category): assert classify_error(error)['category']==category


def test_diagnostics_check_local_configuration_without_import_or_values(env,tmp_path,monkeypatch):
    store,review=configured(env,tmp_path)
    p=store.profile('jev')
    monkeypatch.setattr(importlib.metadata,'version',lambda *_:'1.111.0.dev4')
    monkeypatch.delenv('AIORQ_MODEL_JEV_KEY',raising=False)
    assert profile_diagnostics(p,True)['status']=='credential_missing'
    monkeypatch.setenv('AIORQ_MODEL_JEV_KEY','NOT_FOR_DISPLAY')
    assert profile_diagnostics(p)['status']=='calls_disabled'
    d=profile_diagnostics(p,True)
    assert d['status']=='locally_ready' and not d['network_checked'] and d['quota']=='unknown'
    assert 'NOT_FOR_DISPLAY' not in compact(d)
    monkeypatch.setattr(importlib.metadata,'version',lambda *_:'unrecognized-version')
    assert profile_diagnostics(p,True)['status']=='sdk_unavailable'
    assert profile_diagnostics(store.profile('simulation'))['status']=='simulation_ready'
    google=profile_from_fields(dict(id='google',label='Google',provider='google_decisions',mode='unavailable',model='example'))
    assert profile_diagnostics(google,True)['status']=='unsupported'


def test_receipt_bytes_change_after_review_preserving_reported_hash(env,tmp_path):
    jid,_=submit(env);evidence(env,jid);store,review=configured(env,tmp_path);fixture_profile(store)
    run(review,jid,observations=obs('met','met'))
    initial=inbox(env.db,store,{'origin':'simulation'})['items'][0]
    assert initial['category']=='available' and initial['progress']=='complete'
    receipt=json.loads(env.db.job(jid)['result_json']);receipt['data']['criteria'][0]['evidence']='Changed after review'
    env.db.update_job(jid,result_json=compact(receipt))
    changed=inbox(env.db,store,{'origin':'simulation'})['items'][0]
    assert changed['category']=='stale' and changed['progress']=='complete'
    assert store.history(jid)[0]['state']=='finished'


def test_real_review_not_hidden_and_filter_uses_evaluated_provider(env,tmp_path):
    jid,_=submit(env);evidence(env,jid);store,review=configured(env,tmp_path,lambda *a:response('met','met'),True)
    real=run(review,jid,'jev',obs('met','met'));simulation=run(review,jid,observations=obs('met','met'))
    assert inbox(env.db,store)['items'][0]['review']['id']==real
    assert inbox(env.db,store)['items'][0]['other']['review']['id']==simulation
    p=store.profile('jev');p.pop('revision');p.update(provider='openai',mode='completion',model='fake',api_base='https://api.openai.com/v1');store.save_profile(profile_from_fields(p),1)
    selected=inbox(env.db,store,{'provider':'jev'})['items'][0]
    assert selected['review']['id']==real and selected['profile_changed'] and selected['freshness']=='current'
    assert inbox(env.db,store,{'provider':'openai'})['items'][0]['category']=='pending'


def test_source_bound_preview_and_deduplication(env,tmp_path):
    jid,_=submit(env);evidence(env,jid);store,review=configured(env,tmp_path)
    selection={'summary':'Selected old summary','evidence':{'1':'old','2':'old'}}
    original=snapshot(env.db,jid,scope=SCOPE,selection=selection)
    receipt=json.loads(env.db.job(jid)['result_json']);receipt['data']['summary']='New original'
    env.db.update_job(jid,result_json=compact(receipt))
    with pytest.raises(ReviewError):review.evaluate(jid,'simulation',{},fingerprint=digest(original),profile_revision=1,by='qa',confirmed=True,scope=SCOPE,selection=selection)
    assert store.history(jid)==[]


@pytest.mark.parametrize('response_body',[{'choices':[None]},{'choices':[{'finish_reason':'stop','message':[]}]},{'choices':[]}])
def test_malformed_completion_is_invalid_response(response_body):
    p=profile_from_fields(dict(id='local',label='Local',provider='local_openai',mode='completion',model='fake'))
    sdk=SimpleNamespace(completion=lambda **_:response_body)
    with pytest.raises(ReviewError):sdk_response(p,{'criteria':[{'id':1}]},sdk=sdk)


def test_benchmark_reproducible_and_limit_is_not_hidden():
    corpus=Path(__file__).parent/'fixtures/review_cases_v1.json'
    a=run_corpus(corpus,seed=42,random_runs=16);b=run_corpus(corpus,seed=42,random_runs=16)
    assert a==b and not a['real_model_tested'] and a['network_calls']==0
    assert a['origins']['fixture']['policy_matches']==20
    assert a['origins']['fixture']['completion_recommendations_not_complete']==1
    assert all(x['automatic_acceptances']==0 for x in a['origins'].values())
    assert a!=run_corpus(corpus,seed=43,random_runs=16)
