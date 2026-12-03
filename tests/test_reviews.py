"""Synthetic, offline delivery-review contracts. No credentials or provider calls."""
import dataclasses
import html
import json
import re
import sqlite3
import threading
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from orchestrator.reviews import (ReviewError, ReviewStore, Reviewer, PROVIDERS, compact,
    digest, normalize_response, profile_from_fields, questions, random_response,
    sdk_response, simulated_response, snapshot, verdict)
from orchestrator.web import create_app
from test_orchestrator import env, submit  # noqa: F401
from test_workspace import InertDispatcher

H = {"host": "h.example:9443", "tailscale-user-login": "ok@example.com",
     "origin": "https://h.example:9443"}
SCOPE = {"text": "Crear el informe sintético y comprobar sus dos criterios.", "complete": True}


def evidence(env, jid, met=(True, True), status="succeeded"):
    job = env.db.job(jid)
    data = {"job_id": jid, "nonce": job["nonce"], "status": "completed", "summary": "Informe de prueba.",
            "criteria": [{"id": i+1, "met": v, "evidence": "Resultado declarado, no observado."} for i, v in enumerate(met)]}
    env.db.update_job(jid, status=status, sent_at=100., attempts=1,
                      result_json=compact({"ok": all(met), "data": data, "sha256": "test-hash"}))
    env.db.set_intent(jid, "send_prompt", "done", {})


def obs(*findings):
    return {str(i+1): {"finding": f, "note": "Observación sintética, revisión 1, prueba del criterio." if f != "unknown" else ""}
            for i, f in enumerate(findings)}


def response(*labels, extra="none"):
    return {"criteria": {str(i+1): v for i, v in enumerate(labels)}, "extra_work": extra}


def configured(env, tmp_path, transport=None, allow=False):
    store = ReviewStore(tmp_path / "reviews.sqlite")
    reviewer = Reviewer(env.db, store, allow_calls=allow, **({"transport": transport} if transport else {}))
    return store, reviewer


def run(review, jid, pid="simulation", observations=None, scope=SCOPE):
    p = review.store.profile(pid)
    s = snapshot(review.db, jid, observations, scope)
    return review.evaluate(jid, pid, observations, scope=scope, fingerprint=digest(s),
                           profile_revision=p["revision"], by="tester", confirmed=True)


def test_all_reported_true_does_not_mean_complete(env):
    jid, _ = submit(env); evidence(env, jid)
    s = snapshot(env.db, jid, scope=SCOPE)
    r = verdict(s, response("met", "met"))
    assert r["progress"] == "undetermined" and r["accepted"] is False


@pytest.mark.parametrize("status,send_state,met,labels,expected,action", [
    ("queued", "planned", ("unknown", "unknown"), ("met", "met"), "not_started", "none"),
    ("running", "done", ("met", "unknown"), ("met", "missing"), "in_progress", "wait"),
    ("succeeded", "done", ("met", "met"), ("met", "met"), "complete", "candidate_for_acceptance"),
    ("failed", "done", ("met", "unmet"), ("met", "missing"), "partial", "propose_continuation"),
    ("succeeded", "done", ("met", "unmet"), ("met", "met"), "undetermined", "request_evidence"),
    ("blocked", "done", ("met", "unknown"), ("met", "unknown"), "partial", "human_required"),
    ("uncertain", "uncertain", ("met", "met"), ("met", "met"), "undetermined", "request_evidence"),
    ("cancelled", "done", ("met", "met"), ("met", "met"), "cancelled", "review_effects"),
])
def test_scenario_matrix(env, status, send_state, met, labels, expected, action):
    jid, _ = submit(env)
    if status != "queued": evidence(env, jid, status=status)
    env.db.set_intent(jid, "send_prompt", send_state, {})
    s = snapshot(env.db, jid, obs(*met), SCOPE)
    r = verdict(s, response(*labels))
    assert (r["progress"], r["recommendation"]) == (expected, action)
    assert r["accepted"] is False


def test_full_scope_is_required_and_new_scope_does_not_reopen_done(env):
    jid, _ = submit(env); evidence(env, jid)
    s = snapshot(env.db, jid, obs("met", "met"))
    assert verdict(s, response("met", "met"))["progress"] == "undetermined"
    s = snapshot(env.db, jid, obs("met", "met"), SCOPE)
    r = verdict(s, response("met", "met", extra="new_scope"))
    assert r["progress"] == "complete" and r["proposals"][0]["kind"] == "optional_new_ticket"


def test_partial_continuation_is_stable_and_not_a_new_ticket(env):
    jid, _ = submit(env); evidence(env, jid, met=(True, False), status="failed")
    s = snapshot(env.db, jid, obs("met", "unmet"), SCOPE)
    r = verdict(s, response("met", "missing", extra="within_scope"))
    assert len(r["proposals"]) == 1 and r["proposals"][0]["kind"] == "continue_same_task"
    assert r == verdict(s, response("met", "missing", extra="within_scope"))


def test_random_mock_seeded_512_cases_never_changes_job_or_permissions(env, tmp_path):
    jid, _ = submit(env); evidence(env, jid)
    s = snapshot(env.db, jid, obs("met", "met"), SCOPE)
    before = [tuple(r) for r in env.db.conn().execute("SELECT * FROM jobs")]
    labels = set()
    for seed in range(512):
        a = random_response(s, seed)
        assert a == random_response(s, seed)
        labels.update(a["criteria"].values())
        r = verdict(s, a)
        assert r["accepted"] is False and r["authority"] == "shadow_only"
    assert labels == {"met", "missing", "contradicted", "unknown"}
    assert before == [tuple(r) for r in env.db.conn().execute("SELECT * FROM jobs")]
    assert env.db.conn().execute("SELECT count(*) FROM decisions").fetchone()[0] == 0


def test_every_named_provider_has_explicit_modes_and_strict_endpoint():
    for pid, spec in PROVIDERS.items():
        for mode in spec["modes"]:
            p = profile_from_fields(dict(id="profile", label="Profile", provider=pid, mode=mode,
                                        model=spec["model"] or "model", api_base=spec["base"]))
            assert p["provider"] == pid and p["mode"] == mode
    with pytest.raises(ReviewError):
        profile_from_fields(dict(id="test",label="test",provider="jev",mode="completion",model="jev-latest"))


@pytest.mark.parametrize("fields", [
    {"api_base": "https://attacker.test"}, {"key_env": "AWS_SECRET_ACCESS_KEY"},
    {"key_env": "sk-fake-key-not-a-variable"}, {"api_key": "SECRET_VALUE"},
    {"timeout_s": "nan"}, {"max_tokens": "999999"}, {"model": "apikey_" + "a"*50},
])
def test_profile_rejects_credential_leaks_and_arbitrary_parameters(fields):
    with pytest.raises(ReviewError):
        profile_from_fields({**dict(id="test", label="Test", provider="jev", mode="systemone",model="jev-latest"),**fields})


@pytest.mark.parametrize("url", ["http://localhost:8000", "http://127.0.0.1:8000/private", "http://user:pass@127.0.0.1:8000", "http://169.254.169.254:80", "http://127.0.0.1:8000?key=x", "http://127.0.0.1:bad"])
def test_local_endpoints_do_not_become_ssrf_or_secret_destinations(url):
    with pytest.raises(ReviewError):
        profile_from_fields(dict(id="local",label="Local",provider="local_openai",mode="completion",model="m",api_base=url))


@pytest.mark.parametrize("text", ['{"api_key":"synthetic_secret_value"}', '-----BEGIN PRIVATE KEY-----\nfake',
                                  'https://user:password@example.test', 'Bearer secret-value',
                                  'apikey_'+'a'*60, 'password=secret'])
def test_secret_scan_rejects_common_shapes_before_evaluation(env,text):
    jid, _ = submit(env)
    with pytest.raises(ReviewError):
        snapshot(env.db,jid,obs("met","met"),{"text":text,"complete":True})


def test_snapshot_is_minimal_no_nonce_terminal_paths_or_instructions(env):
    jid, _ = submit(env); evidence(env,jid)
    env.db.update_job(jid,output_text="PRIVATE_TRANSCRIPT",instructions="PRIVATE_FULL_INSTRUCTIONS")
    s = snapshot(env.db,jid,scope=SCOPE)
    raw = compact(s)
    assert all(v not in raw for v in (env.db.job(jid)["nonce"],"PRIVATE_TRANSCRIPT","PRIVATE_FULL_INSTRUCTIONS",str(env.proj)))
    assert s["criteria"][0]["reported_evidence"] and s["selected_scope"] == SCOPE


def test_evidence_is_never_silently_truncated(env):
    jid, _ = submit(env); evidence(env,jid)
    r = json.loads(env.db.job(jid)["result_json"])
    r["data"]["criteria"][0]["evidence"] = "PASS " * 800 + "FINAL TEST FAILED"
    env.db.update_job(jid,result_json=compact(r))
    assert snapshot(env.db,jid)["criteria"][0]["reported_evidence"].endswith("FINAL TEST FAILED")
    r["data"]["summary"] = "x"*50000
    env.db.update_job(jid,result_json=compact(r))
    with pytest.raises(ReviewError): snapshot(env.db,jid)


def test_real_call_disabled_and_google_unavailable(env,tmp_path):
    jid,_=submit(env)
    calls=[]
    store,review=configured(env,tmp_path,lambda *a:calls.append(a),allow=False)
    with pytest.raises(ReviewError): run(review,jid,"jev")
    assert calls == [] and store.history(jid) == []
    p=profile_from_fields(dict(id="google",label="Google",provider="google_decisions",mode="unavailable",model="model"))
    store.save_profile(p,0)
    with pytest.raises(ReviewError): run(review,jid,"google")


def test_duplicate_and_error_no_replay_no_error_payload_leak(env,tmp_path):
    jid,_=submit(env); calls=[]
    def fail(*args):
        calls.append(1); raise RuntimeError("sk-FAKE_SECRET_SHOULD_NOT_APPEAR private prompt")
    store,review=configured(env,tmp_path,fail,allow=True)
    rid=run(review,jid,"jev"); assert run(review,jid,"jev")==rid
    assert calls==[1] and store.history(jid)[0]["state"]=="error"
    assert "FAKE_SECRET" not in compact(store.history(jid))


def test_missing_credential_before_reservation(env,tmp_path,monkeypatch):
    jid,_=submit(env);store,review=configured(env,tmp_path,allow=True)
    monkeypatch.delenv("AIORQ_MODEL_JEV_KEY",raising=False)
    with pytest.raises(ReviewError):run(review,jid,"jev")
    assert store.history(jid)==[]


def test_stale_context_and_profile_are_rejected(env,tmp_path):
    jid,_=submit(env);store,review=configured(env,tmp_path)
    s=snapshot(env.db,jid,scope=SCOPE)
    env.db.update_job(jid,status="sending")
    with pytest.raises(ReviewError):
        review.evaluate(jid,"simulation",None,scope=SCOPE,fingerprint=digest(s),profile_revision=1,by="x",confirmed=True)
    assert not store.history(jid)


def test_change_during_call_marks_stale_without_execution_effect(env,tmp_path):
    jid,_=submit(env); evidence(env,jid)
    def call(p,s):
        env.db.update_job(jid,status="failed")
        return response("met","met")
    store,review=configured(env,tmp_path,call,allow=True)
    run(review,jid,"jev",obs("met","met"))
    r=store.history(jid)[0]
    assert r["state"]=="stale" and r["result"]["accepted"] is False


def test_restart_marks_inflight_interrupted_without_replay(env,tmp_path):
    jid,_=submit(env);store,review=configured(env,tmp_path)
    s=snapshot(env.db,jid,scope=SCOPE)
    store.conn().execute("INSERT INTO reviews VALUES ('r',?, 'simulation',1,?,'running','tester',1,NULL,NULL,1)",(jid,digest(s)))
    store2=ReviewStore(store.path)
    assert store2.history(jid)[0]["state"]=="interrupted"
    assert run(Reviewer(env.db,store2),jid)
    assert len(store2.history(jid))==1


class SDK:
    def __init__(self, mode, s, content=None):self.mode,self.s,self.content,self.calls=mode,s,content,[]
    def systemone(self, **kw):
        self.calls.append(kw)
        return {"answers":{k:{"type":"choice","choice":("none" if k=="extra_work" else "met"),"confidence":0.9,"probabilities":{("none" if k=="extra_work" else "met"):0.9,"unknown":0.1}} for k in questions(self.s)}}
    def completion(self, **kw):
        self.calls.append(kw)
        return {"choices":[{"finish_reason":"stop","message":{"content":self.content or compact(response("met","met"))}}]}


@pytest.mark.parametrize("provider,mode",[("jev","systemone"),("openai","completion"),("openrouter","systemone"),("gemini","completion"),("ollama","completion"),("local_vllm","systemone")])
def test_sdk_contract_for_providers_without_network(env,monkeypatch,provider,mode):
    jid,_=submit(env);s=snapshot(env.db,jid,scope=SCOPE)
    p=profile_from_fields(dict(id="test",label="Test",provider=provider,mode=mode,model="model",key_env="AIORQ_MODEL_TEST_KEY"))
    monkeypatch.setenv("AIORQ_MODEL_TEST_KEY","synthetic-only-not-real")
    sdk=SDK(mode,s)
    assert sdk_response(p,s,sdk)[0]==response("met","met")
    kw=sdk.calls[0]
    assert kw["num_retries"]==0 and kw["timeout"]==30
    assert not any(k in kw for k in ("tools","fallbacks","metadata","success_callback"))
    assert kw["api_base"]==PROVIDERS[provider]["base"]


def test_sdk_rejects_json_injection_extra_keys_and_partial_output(env,monkeypatch):
    jid,_=submit(env);s=snapshot(env.db,jid)
    p=profile_from_fields(dict(id="test",label="Test",provider="openai",mode="completion",model="model",key_env="AIORQ_MODEL_TEST_KEY"))
    monkeypatch.setenv("AIORQ_MODEL_TEST_KEY","synthetic")
    for content in ['not json',compact({**response("met","met"),"execute":"arbitrary command"}),compact(response("met"))]:
        with pytest.raises(ReviewError):sdk_response(p,s,SDK("completion",s,content))


def token(page):return html.unescape(re.search(r'name="csrf" value="([^"]+)"',page).group(1))
def fields(page):return {k:html.unescape(v) for k,v in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"',page)}


def test_http_full_simulated_flow_preview_csrf_and_no_dispatch(env,tmp_path):
    jid,_=submit(env);evidence(env,jid)
    store,review=configured(env,tmp_path)
    dispatcher=InertDispatcher()
    c=TestClient(create_app(env.cfg,env.db,dispatcher,env.herdr,b"s"*32,reviewer=review),client=("127.0.0.1",5000))
    r=c.get(f"/jobs/{jid}/reviews",headers=H)
    assert r.status_code==200 and "Esta opinión no acepta la entrega ni cambia la cola." in r.text
    data={"csrf":token(r.text),"profile_id":"simulation","finding_1":"met","note_1":"test one passed", "finding_2":"met","note_2":"test two passed","scope_text":"Full synthetic scope","scope_complete":"yes"}
    preview=c.post(f"/jobs/{jid}/reviews/preview",headers=H,data=data)
    assert preview.status_code==200 and "random:20261112" in preview.text
    inputs=fields(preview.text)
    assert c.post(f"/jobs/{jid}/reviews/evaluate",headers=H,data=inputs).status_code==409
    inputs["confirmed"]="yes"
    done=c.post(f"/jobs/{jid}/reviews/evaluate",headers=H,data=inputs)
    assert done.status_code==200 and "SIMULACIÓN LOCAL" in done.text
    assert c.post(f"/jobs/{jid}/reviews/evaluate",headers=H,data=inputs).status_code==200
    assert len(store.history(jid))==1 and dispatcher.wakes==0 and dispatcher.launches==[]
    assert env.db.job(jid)["status"]=="succeeded"
    assert c.post(f"/jobs/{jid}/reviews/evaluate",headers=H,data={}).status_code==403


def test_profiles_http_save_does_not_connect_and_conflict_is_not_overwrite(env,tmp_path):
    store,review=configured(env,tmp_path)
    c=TestClient(create_app(env.cfg,env.db,InertDispatcher(),env.herdr,b"s"*32,reviewer=review),client=("127.0.0.1",5000))
    page=c.get("/review-profiles",headers=H)
    assert page.status_code==200
    p=profile_from_fields(dict(id="local",label="Local",provider="ollama",mode="completion",model="test-model"))
    data={**p,"csrf":token(page.text),"revision":"0"}
    assert c.post("/review-profiles",headers=H,data=data).status_code==200
    assert c.post("/review-profiles",headers=H,data=data).status_code==400
    assert store.profile("local")["revision"]==1


def test_selection_sanitizes_copy_and_preserves_original_receipt(env,tmp_path):
    jid,_=submit(env);evidence(env,jid)
    r=json.loads(env.db.job(jid)["result_json"])
    r["data"]["summary"]='Private API_KEY="synthetic_sensitive_value"'
    r["data"]["criteria"][0]["evidence"]="Large detail "+"x"*50000
    original=compact(r);env.db.update_job(jid,result_json=original)
    # Local preparation remains possible; no provider receives original material.
    assert snapshot(env.db,jid,validate=False)["reported_summary"]
    with pytest.raises(ReviewError):snapshot(env.db,jid)
    selection={"summary":"Selected safe summary", "evidence":{"1":"Selected test evidence","2":""}}
    selected=snapshot(env.db,jid,obs("met","met"),SCOPE,selection)
    assert len(compact(selected))<5000 and "synthetic_sensitive" not in compact(selected)
    assert env.db.job(jid)["result_json"]==original


def test_all_unmet_is_incomplete_not_not_started_or_unknown(env):
    jid,_=submit(env);evidence(env,jid,met=(False,False),status="failed")
    s=snapshot(env.db,jid,obs("unmet","unmet"),SCOPE)
    result=verdict(s,response("missing","missing",extra="within_scope"))
    assert result["progress"]=="incomplete" and len(result["proposals"])==2


def test_history_profile_metadata_survives_edit(env,tmp_path):
    jid,_=submit(env);store,review=configured(env,tmp_path)
    run(review,jid)
    p=store.profile("simulation");p.pop("revision");p["model"]="random:42"
    store.save_profile(p,1)
    audit=store.history(jid)[0]["result"]["audit"]
    assert audit["requested_model"]=="random:20261112" and audit["simulation_seed"]==20261112
    assert "key_env" not in audit


@pytest.mark.parametrize("receipt",['[]','{bad json','{"data": []}','{"data":{"criteria":{}}}'])
def test_malformed_receipt_is_validation_error(env,receipt):
    jid,_=submit(env);env.db.update_job(jid,result_json=receipt)
    with pytest.raises(ReviewError):snapshot(env.db,jid)


def test_actual_sdk_question_and_response_schema_offline(env,monkeypatch):
    monkeypatch.setenv("LITELLM_OFFLINE_MODE","true")
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP","true")
    from litellm.types.decisions import DecisionsRequestBody, DecisionsResponse
    jid,_=submit(env);s=snapshot(env.db,jid)
    req=DecisionsRequestBody(state=s,questions=questions(s))
    assert len(req.questions)==3
    fake=SDK("systemone",s).systemone()
    parsed=DecisionsResponse.model_validate(fake)
    assert parsed.answers["1"].choice=="met"


def test_saved_key_reaches_pinned_sdk_without_environment_fallback(env, tmp_path, monkeypatch):
    import sys
    from importlib.machinery import ModuleSpec
    from types import ModuleType

    jid, _ = submit(env)
    evidence(env, jid)
    store, reviewer = configured(env, tmp_path, allow=True)
    p = store.profile('jev')
    synthetic = 'fixture-only-credential-managed-by-gui'
    store.save_profile(p, p['revision'], api_key=synthetic)
    monkeypatch.setenv(p['key_env'], 'fixture-environment-fallback')
    calls = []
    sdk = ModuleType('litellm')
    sdk.__spec__ = ModuleSpec('litellm', loader=None)

    def systemone(*, questions, **kwargs):
        assert kwargs['api_key'] == synthetic and kwargs['api_base'] == 'https://api.typesafe.ai'
        calls.append(True)
        return dict(answers={name: dict(type='choice', confidence=1.0, choice='none' if name == 'extra_work' else 'met')
                             for name in questions})

    sdk.systemone = systemone
    monkeypatch.setitem(sys.modules, 'litellm', sdk)
    snapshot_before = snapshot(env.db, jid, scope=SCOPE)
    with pytest.raises(ReviewError, match='cambió'):
        reviewer.evaluate(jid, 'jev', None, scope=SCOPE, fingerprint=digest(snapshot_before),
                          profile_revision=p['revision'], by='qa', confirmed=True)
    assert not calls
    run(reviewer, jid, 'jev')
    assert calls == [True] and store.history(jid)[0]['state'] == 'finished'
    assert synthetic not in compact(store.history(jid))


def test_missing_or_unsafe_saved_key_does_not_use_environment_fallback(env, tmp_path, monkeypatch):
    from orchestrator.review_diagnostics import profile_diagnostics

    jid, _ = submit(env)
    evidence(env, jid)
    store, reviewer = configured(env, tmp_path, allow=True)
    p = store.profile('jev')
    store.save_profile(p, p['revision'], api_key='fixture-secret-for-regular-file')
    p = store.profile('jev')
    monkeypatch.setenv(p['key_env'], 'fixture-environment-fallback')
    saved = store.credentials.root / p['credential_ref']
    saved.unlink()
    other = tmp_path / 'outside-key'
    other.write_text('fixture-unrelated-secret')
    saved.symlink_to(other)
    assert store.credential_source(p) == 'stored_unavailable'
    assert not profile_diagnostics(p, True, credential_source=store.credential_source(p))['credential_present']
    with pytest.raises(ReviewError, match='guardada no está disponible'):
        run(reviewer, jid, 'jev')
    assert store.history(jid) == [] and other.read_text() == 'fixture-unrelated-secret'


@pytest.mark.parametrize("limit", [None,4096,32768])
def test_external_completion_shares_rubric_across_all_criteria(env,limit):
    from orchestrator.reviews import questions,LABELS,EXTRA
    jid,_=submit(env)
    snap=snapshot(env.db,jid,scope=SCOPE)
    p=profile_from_fields(dict(id="cloud",label="External",provider="openrouter",mode="completion",model="vendor/model",max_tokens=limit))
    sdk=SDK("completion",snap)
    sdk_response(p,snap,sdk,api_key="fixture-credential")
    call,=sdk.calls
    prompt=json.loads(call["messages"][-1]["content"])
    assert prompt=={"snapshot":snap,"criteria_labels":LABELS,"extra_work_labels":EXTRA}
    assert call["num_retries"]==0
    assert "response_format" not in call
    if limit is None:
        assert "max_tokens" not in call
    else:
        assert call["max_tokens"]==limit
    assert len(compact(prompt)) < len(compact({"snapshot":snap,"questions":questions(snap)}))


def test_verified_openrouter_opinion_requires_the_decision_schema(env):
    jid, _ = submit(env)
    snap = snapshot(env.db, jid, scope=SCOPE)
    profile = profile_from_fields(dict(id='qa', label='QA', provider='openrouter', mode='completion',
                                       model='baidu/ernie-5.5-flash-preview:free'))
    sdk = SDK('completion', snap)

    sdk_response(profile, snap, sdk, api_key='fixture-credential')

    call, = sdk.calls
    assert call['extra_body']['provider'] == {'allow_fallbacks': False, 'require_parameters': True}
    assert call['num_retries'] == 0
    format_requested = call['response_format']
    assert format_requested['type'] == 'json_schema' and format_requested['json_schema']['strict']
    schema = format_requested['json_schema']['schema']
    assert set(schema['properties']['criteria']['required']) == {str(c['id']) for c in snap['criteria']}
    assert not schema['additionalProperties']
    instructions = call['messages'][0]['content']
    assert 'observation.note' in instructions
    assert 'Usa met si una observación concreta demuestra el criterio completo.' in instructions
    assert 'esa coincidencia acredita el criterio' in instructions
    assert 'la afirmación del agente por sí solas no son prueba' in instructions


def test_local_opinion_sends_previewed_question_once(env):
    from orchestrator import model_questions as mq
    from orchestrator.ticket_preparation import MODEL, BASE
    jid,_=submit(env)
    project=env.db.job(jid)["project_id"]
    text="¿Qué resultado observable aporta el recibo de esta muestra?"
    mq.save(env.db,project,dict(question_role="opinion",question=text,question_version=mq.policy(env.db,project)["etag"]))
    p=profile_from_fields(dict(id=MODEL,label="Local",provider="local_openai",mode="completion",
                               model=MODEL,api_base=BASE+"/v1",key_env="AIORQ_MODEL_TEST_KEY"))
    s=snapshot(env.db,jid,scope=SCOPE,profile=p)
    assert s["review_question"]==text
    sdk=SDK("completion",s)
    result,metadata=sdk_response(p,s,sdk,api_key="fixture")
    schema=sdk.calls[0]["response_format"]["json_schema"]["schema"]
    assert set(schema["properties"]["criteria"]["required"])=={str(c["id"]) for c in s["criteria"]}
    assert schema["additionalProperties"] is False
    messages=sdk.calls[0]["messages"]
    assert text in messages[0]["content"] and text not in messages[1]["content"]
    assert metadata["system_sha"]==mq.fingerprint(messages[0]["content"])
