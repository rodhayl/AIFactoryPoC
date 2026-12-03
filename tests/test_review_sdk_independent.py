"""Exercise installed LiteLLM 1.111.0.dev4 with synthetic intercepted HTTP. No external network."""
import os,json,socket
os.environ['LITELLM_OFFLINE_MODE']='True'
os.environ['LITELLM_LOCAL_MODEL_COST_MAP']='True'
import pytest,httpx
from orchestrator import reviews as r
from test_review_context_independent import state


def test_installed_litellm_serializes_native_jev_context(monkeypatch,state):
    monkeypatch.setattr(socket.socket,'connect',lambda *a,**k: (_ for _ in ()).throw(AssertionError('External network forbidden in contract test')))
    import litellm
    from litellm.llms.custom_httpx.http_handler import HTTPHandler
    from importlib.metadata import version
    assert version('litellm')=='1.111.0.dev4'
    seen=[]
    def intercepted(self,url,*a,**kw):
        assert url=='https://api.typesafe.ai/v1/systemone'
        body=kw['json'];seen.append(body)
        assert 'state' in body and 'questions' in body and 'messages' not in body
        answers={}
        for name,q in body['questions'].items():
            values=q['criteria'];choice='none' if name=='extra_work' else 'unknown'
            answers[name]={'type':'choice','choice':choice,'confidence':0.9,'probabilities':{k:1.0 if k==choice else 0.0 for k in values}}
        return httpx.Response(200,json={'model':'jev-fixture-contract','answers':answers,'usage':{'input_tokens':100,'output_tokens':40}},request=httpx.Request('POST',url))
    monkeypatch.setattr(HTTPHandler,'post',intercepted)
    monkeypatch.setenv('AIORQ_MODEL_CONTRACT_FIXTURE_KEY','synthetic-key-for-intercepted-request-only')
    db,jid,_=state
    scope={'text':'Precise synthetic scope only.','complete':True}
    snap=r.snapshot(db,jid,scope=scope)
    profile=r.profile_from_fields({'id':'contract','label':'Synthetic contract','provider':'jev','mode':'systemone','model':'jev-latest','key_env':'AIORQ_MODEL_CONTRACT_FIXTURE_KEY'})
    response,metadata=r.sdk_response(profile,snap)
    assert response['criteria']=={'1':'unknown','2':'unknown','3':'unknown'}
    assert metadata['effective_model']=='jev-fixture-contract'
    assert metadata['usage']=={'input_tokens':100,'output_tokens':40}
    assert len(seen)==1
    assert seen[0]['state']==snap
    assert 'PRIVATE_INSTRUCTIONS_CANARY' not in json.dumps(seen[0])
    assert 'PRIVATE_TERMINAL_CANARY' not in json.dumps(seen[0])
