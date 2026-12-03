"""Google Decisions through the pinned upstream SDK. Intercepted HTTP, no live model calls."""
import json
import socket
from importlib.metadata import version

import httpx
import pytest
from starlette.testclient import TestClient

from orchestrator import reviews as r
from orchestrator.review_diagnostics import SDK_VERSION, profile_diagnostics
from orchestrator.web import create_app
from test_orchestrator import env, submit
from test_review_context_independent import state
from test_review_http_independent import NoDispatch, token, hidden
from test_reviews import H, SCOPE

KEY_ENV = 'AIORQ_MODEL_GOOGLE_CONTRACT_TEST'
KEY = 'fictional-google-explicit-key-only-for-interception'
ENDPOINT = 'https://generativelanguage.googleapis.com/v1beta/decisions'


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def deny(*args, **kwargs):
        raise AssertionError('External network is forbidden in Google contract tests')
    monkeypatch.setattr(socket.socket, 'connect', deny)
    monkeypatch.setattr(socket, 'getaddrinfo', deny)
    monkeypatch.setenv('LITELLM_LOCAL_MODEL_COST_MAP', 'True')
    monkeypatch.setenv('LITELLM_OFFLINE_MODE', 'True')
    monkeypatch.setenv(KEY_ENV, KEY)
    monkeypatch.delenv('USE_LITELLM_PROXY', raising=False)


def profile(provider='google_decisions', mode='systemone'):
    return r.profile_from_fields(dict(id='google-contract', label='Google contract fixture',
        provider=provider, mode=mode, model=('gemini/' if provider=='litellm' else '')+'gemini-decision-1',
        key_env=KEY_ENV))


def wire(monkeypatch, *, change=None, status=200, local_client=False):
    seen=[]
    original_send=httpx.Client.send
    def intercepted(client, request, *args, **kwargs):
        if local_client and request.url.host=='h.example':
            return original_send(client,request,*args,**kwargs)
        assert str(request.url)==ENDPOINT
        assert request.method=='POST'
        assert request.headers['x-goog-api-key']==KEY
        assert 'authorization' not in request.headers
        body=json.loads(request.content)
        assert body['model']=='gemini-decision-1'
        assert set(body)=={'model','input','questions'}
        assert body['input'][0]['type']=='text'
        assert not body.get('tools') and 'PRIVATE_INSTRUCTIONS_CANARY' not in request.content.decode()
        assert 'PRIVATE_TERMINAL_CANARY' not in request.content.decode()
        seen.append(body)
        answers={}
        for name,q in body['questions'].items():
            assert q['type']=='choice' and q['instructions']
            choice='none' if name=='extra_work' else 'unknown'
            answers[name]={'type':'choice','choice':choice,'confidence':1.,
                          'probabilities':{k:1. if k==choice else 0. for k in q['criteria']}}
        payload={'answers':answers,'usage':{'total_input_tokens':100,'total_output_tokens':0,
            'input_tokens_by_modality':[{'modality':'text','tokens':100}],'total_tokens':100}}
        if change: change(payload)
        if status != 200: payload={'error':{'code':status,'message':'PRIVATE_PROVIDER_ERROR_CANARY','status':'RESOURCE_EXHAUSTED' if status==429 else 'UNAVAILABLE'}}
        return httpx.Response(status,json=payload,request=request)
    monkeypatch.setattr(httpx.Client,'send',intercepted)
    return seen


@pytest.mark.parametrize('provider',['google_decisions','litellm'])
def test_native_google_wire_uses_selected_destination_key_and_contract(state,monkeypatch,provider):
    assert version('litellm')==SDK_VERSION=='1.111.0.dev4'
    monkeypatch.setenv('GEMINI_API_BASE','https://unapproved-destination.invalid')
    monkeypatch.setenv('GEMINI_API_KEY','unrelated-ambient-key')
    monkeypatch.setenv('GOOGLE_API_KEY','unrelated-ambient-key')
    seen=wire(monkeypatch)
    db,jid,_=state
    before=list(db.conn().iterdump())
    snap=r.snapshot(db,jid,scope={'text':'Exact synthetic contract.','complete':True})
    answer,metadata=r.sdk_response(profile(provider),snap)
    assert answer=={'criteria':{'1':'unknown','2':'unknown','3':'unknown'},'extra_work':'none'}
    assert metadata['usage']['input_tokens']==100 and metadata['usage']['output_tokens']==0
    assert len(seen)==1 and json.loads(seen[0]['input'][0]['text'])==snap
    assert list(db.conn().iterdump())==before


@pytest.mark.parametrize('mutation', ['missing','unknown_choice','wrong_type'])
def test_invalid_google_response_cannot_become_advisory_result(state,monkeypatch,mutation):
    def change(payload):
        if mutation=='missing': payload['answers'].pop('extra_work')
        elif mutation=='unknown_choice': payload['answers']['extra_work']['choice']='accept_job'
        else: payload['answers']['extra_work']={'type':'noul','noul':.99,'confidence':1.}
    seen=wire(monkeypatch,change=change)
    db,jid,_=state
    with pytest.raises(Exception) as caught: r.sdk_response(profile(),r.snapshot(db,jid))
    assert isinstance(caught.value,r.ReviewError) or type(caught.value).__name__=='InternalServerError'
    assert len(seen)==1 and not db.rows('SELECT * FROM decisions')


@pytest.mark.parametrize('code',[429,503])
def test_provider_rejection_is_single_operation_with_no_retry(state,monkeypatch,code):
    seen=wire(monkeypatch,status=code)
    db,jid,_=state
    with pytest.raises(Exception) as caught: r.sdk_response(profile(),r.snapshot(db,jid))
    assert caught.value.status_code==code
    assert type(caught.value).__name__ in ('RateLimitError','ServiceUnavailableError','InternalServerError')
    assert len(seen)==1


def test_previous_pending_google_profile_is_not_activated(state,tmp_path,monkeypatch):
    db,jid,_=state
    store=r.ReviewStore(tmp_path/'reviews.sqlite')
    pending=profile(mode='unavailable')
    store.save_profile(pending,0)
    seen=wire(monkeypatch)
    reviewer=r.Reviewer(db,store,allow_calls=True)
    snap=r.snapshot(db,jid)
    with pytest.raises(r.ReviewError,match='pendiente'):
        reviewer.evaluate(jid,pending['id'],None,fingerprint=r.digest(snap),profile_revision=1,by='qa',confirmed=True)
    assert store.profile(pending['id'])['mode']=='unavailable'
    assert not seen and not store.history(jid)
    assert reviewer.limits.status(db.job(jid)['project_id'])['calls_today']==0


def test_wrong_sdk_pin_blocks_google_before_admission(state,tmp_path,monkeypatch):
    import importlib.metadata
    db,jid,_=state
    store=r.ReviewStore(tmp_path/'reviews.sqlite'); p=profile();store.save_profile(p,0)
    reviewer=r.Reviewer(db,store,allow_calls=True)
    monkeypatch.setattr(importlib.metadata,'version',lambda *_:'1.109.0')
    seen=wire(monkeypatch)
    snap=r.snapshot(db,jid)
    assert profile_diagnostics(p,True)['status']=='sdk_unavailable'
    with pytest.raises(r.ReviewError,match='SDK'):
        reviewer.evaluate(jid,p['id'],None,fingerprint=r.digest(snap),profile_revision=1,by='qa',confirmed=True)
    assert not seen and not store.history(jid)


@pytest.mark.parametrize('destination',['https://attacker.invalid','https://generativelanguage.googleapis.com.evil.invalid','http://127.0.0.1:9000','https://generativelanguage.googleapis.com/v1beta?redirect=bad'])
def test_google_profile_cannot_redirect_explicit_key(destination):
    p=profile();p['api_base']=destination
    with pytest.raises(r.ReviewError): r.profile_from_fields(p)


def test_gui_google_profile_preview_confirm_dedup_and_admission(env,tmp_path,monkeypatch):
    store=r.ReviewStore(tmp_path/'reviews.sqlite')
    reviewer=r.Reviewer(env.db,store,allow_calls=True)
    client=TestClient(create_app(env.cfg,env.db,NoDispatch(),env.herdr,b'q'*32,reviewer=reviewer),client=('127.0.0.1',5000))
    page=client.get('/settings/models',headers=H)
    data={**profile(),'revision':'0','csrf':token(page.text)}
    assert client.post('/settings/models',headers=H,data=data).status_code==200
    assert store.profile(data['id'])['mode']=='systemone'
    reviewer.limits.save('demo',{'max_calls_day':'1'},0)
    a,_=submit(env)
    page=client.get(f'/jobs/{a}/reviews',headers=H)
    preview=client.post(f'/jobs/{a}/reviews/preview',headers=H,data={'csrf':token(page.text),'profile_id':data['id']})
    assert preview.status_code==200 and 'Google Gemini Decisions' in preview.text
    post={**hidden(preview.text),'csrf':token(preview.text),'confirmed':'yes'}
    # Local TestClient requests retain their ASGI transport; all provider HTTP is intercepted.
    seen=wire(monkeypatch,local_client=True)
    before=list(env.db.conn().iterdump())
    first=client.post(f'/jobs/{a}/reviews/evaluate',headers=H,data=post,follow_redirects=False)
    again=client.post(f'/jobs/{a}/reviews/evaluate',headers=H,data=post,follow_redirects=False)
    assert first.status_code==again.status_code==303 and first.headers['location']==again.headers['location']
    history=store.history(a)
    assert len(seen)==len(history)==1 and history[0]['state']=='finished'
    assert history[0]['result']['audit']['sdk_version']=='1.111.0.dev4'
    assert history[0]['result']['accepted'] is False
    assert reviewer.limits.status('demo')['calls_today']==1
    assert list(env.db.conn().iterdump())==before
