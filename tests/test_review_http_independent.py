"""Independent HTTP contracts on isolated synthetic app, no Herdr/provider dispatch."""
import re,json,html
import pytest
from starlette.testclient import TestClient
from orchestrator.web import create_app
from orchestrator.reviews import Reviewer,ReviewStore
from test_orchestrator import env

H={'host':'h.example:9443','tailscale-user-login':'ok@example.com','origin':'https://h.example:9443','sec-fetch-site':'same-origin'}
class NoDispatch:
    def wake(self):raise AssertionError('Review woke dispatcher')
    def launch(self,*a,**k):raise AssertionError('Review launched work')

def token(page):return html.unescape(re.search(r'name="csrf" value="([^"]+)"',page).group(1))
def hidden(page):return {k:html.unescape(v) for k,v in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"',page)}

@pytest.fixture
def app(env,tmp_path):
    store=ReviewStore(tmp_path/'review-http.sqlite')
    def no_call(*a,**k):raise AssertionError('Unexpected provider call')
    reviewer=Reviewer(env.db,store,allow_calls=False,transport=no_call)
    c=TestClient(create_app(env.cfg,env.db,NoDispatch(),env.herdr,b'q'*32,reviewer=reviewer),client=('127.0.0.1',5000),raise_server_exceptions=False)
    jid,_=env.db.create_job(dedup_key='independent-http',project_id='demo',agent_id='a1',title='Synthetic output',instructions='PRIVATE_REQUEST_CONTEXT',criteria=['Check the output'],created_by='qa')
    return env,c,jid,store

def test_http_preview_simulate_deduplicate_and_escape(app):
    env,c,jid,store=app
    before=list(env.db.conn().iterdump())
    page=c.get(f'/jobs/{jid}/reviews',headers=H); assert page.status_code==200
    assert 'PRIVATE_REQUEST_CONTEXT' not in page.text
    data={'csrf':token(page.text),'profile_id':'simulation','finding_1':'unknown','note_1':'<script>synthetic</script>','scope_text':'Exact synthetic scope','scope_complete':'yes'}
    preview=c.post(f'/jobs/{jid}/reviews/preview',headers=H,data=data);assert preview.status_code==200,preview.text
    assert '<script>synthetic</script>' not in preview.text
    assert store.history(jid)==[]
    post=hidden(preview.text);post.update(csrf=token(preview.text),confirmed='yes')
    first=c.post(f'/jobs/{jid}/reviews/evaluate',headers=H,data=post,follow_redirects=False)
    second=c.post(f'/jobs/{jid}/reviews/evaluate',headers=H,data=post,follow_redirects=False)
    assert first.status_code==second.status_code==303
    assert first.headers['location']==second.headers['location']
    assert len(store.history(jid))==1 and store.history(jid)[0]['simulated']==1
    assert list(env.db.conn().iterdump())==before

@pytest.mark.parametrize('kind',['csrf','origin','tamper','not_confirmed'])
def test_http_rejects_unapproved_or_changed_context(app,kind):
    env,c,jid,store=app
    page=c.get(f'/jobs/{jid}/reviews',headers=H)
    preview=c.post(f'/jobs/{jid}/reviews/preview',headers=H,data={'csrf':token(page.text),'profile_id':'simulation'})
    assert preview.status_code==200
    post=hidden(preview.text);post.update(csrf=token(preview.text),confirmed='yes')
    headers=dict(H)
    if kind=='csrf':post['csrf']='bad'
    if kind=='origin':headers['origin']='https://attacker.invalid'
    if kind=='tamper':post['scope']='{"text":"Changed after preview","complete":true}'
    if kind=='not_confirmed':post.pop('confirmed')
    result=c.post(f'/jobs/{jid}/reviews/evaluate',headers=headers,data=post,follow_redirects=False)
    assert result.status_code in (403,409)
    assert store.history(jid)==[]


def test_invalid_local_url_is_validation_error_not_server_error(app):
    env,c,_,store=app
    page=c.get('/review-profiles',headers=H)
    data={'csrf':token(page.text),'revision':'0','id':'badurl','label':'Invalid local URL','provider':'local_openai','mode':'completion','model':'fixture','api_base':'http://[::1','key_env':'','timeout_s':'10','max_tokens':'2000'}
    result=c.post('/review-profiles',headers=H,data=data)
    assert result.status_code==400, result.text
    assert store.profile('badurl') is None


def test_http_safe_selection_preserves_original_without_leaking_in_preview(app):
    env,c,jid,store=app
    job=env.db.job(jid)
    receipt={'ok':True,'sha256':'b'*64,'data':{'job_id':jid,'nonce':job['nonce'],'status':'completed','summary':'Synthetic report','criteria':[{'id':1,'met':True,'evidence':'{"api_key":"synthetic_private_canary"}. Useful observation: output was checked.'}]}}
    original=json.dumps(receipt)
    env.db.update_job(jid,status='succeeded',sent_at=1,attempts=1,result_json=original)
    env.db.set_intent(jid,'send_prompt','done',{})
    before=list(env.db.conn().iterdump())
    page=c.get(f'/jobs/{jid}/reviews',headers=H)
    assert page.status_code==200 and 'synthetic_private_canary' in page.text
    data={'csrf':token(page.text),'profile_id':'simulation','source_summary':'Synthetic report','source_1':receipt['data']['criteria'][0]['evidence'],'finding_1':'met','note_1':'Synthetic independent observation of the output.','scope_text':'Check the requested synthetic output.','scope_complete':'yes'}
    rejected=c.post(f'/jobs/{jid}/reviews/preview',headers=H,data=data)
    assert rejected.status_code==400 and store.history(jid)==[]
    data['source_1']='Useful observation: output was checked.'
    preview=c.post(f'/jobs/{jid}/reviews/preview',headers=H,data=data)
    assert preview.status_code==200 and 'synthetic_private_canary' not in preview.text
    assert 'Useful observation' in preview.text
    post=hidden(preview.text);post.update(csrf=token(preview.text),confirmed='yes')
    result=c.post(f'/jobs/{jid}/reviews/evaluate',headers=H,data=post,follow_redirects=False)
    assert result.status_code==303
    assert len(store.history(jid))==1
    assert 'synthetic_private_canary' not in json.dumps(store.history(jid))
    assert env.db.job(jid)['result_json']==original and list(env.db.conn().iterdump())==before
