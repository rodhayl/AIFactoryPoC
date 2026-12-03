import json
import re
from types import SimpleNamespace as NS

import pytest
from starlette.testclient import TestClient

from orchestrator import goal_advice, goal_model, goal_phases
from orchestrator.goal_planning import input_for
from orchestrator.goals import digest
from orchestrator.reviews import Reviewer, ReviewStore, profile_from_fields
from orchestrator.web import create_app
from test_orchestrator import env
from test_supervised_goals import Manager, repo, run, write, plan
from test_workspace import HDR, InertDispatcher


@pytest.fixture
def mixed(env):
    root = repo(env.proj / "mixed")
    run(root,"switch","-qc","worker")
    store = ReviewStore(env.cfg.data_dir / "test-reviews.db")
    rev = Reviewer(env.db,store,allow_calls=True)
    for pid, provider, model, base in (
        ("gemma4-12b-qat","local_openai","gemma4-12b-qat","http://127.0.0.1:18081/v1"),
        ("outside","openrouter","vendor/selected","https://openrouter.ai/api/v1"),
    ):
        p = profile_from_fields(dict(id=pid,label=model,provider=provider,model=model,mode="completion",api_base=base))
        store.save_profile(p,0,api_key="fictional-test-value")
    app = create_app(env.cfg,env.db,InertDispatcher(),env.herdr,b"z"*32,reviewer=rev)
    rt = env.db.wake_goals.__self__
    rt.remotes = Manager(env.db,root)
    with TestClient(app,client=("127.0.0.1",4888),headers=HDR) as client:
        html = client.get("/goals/new").text
        form = {k:re.search('name="'+k+'"[^>]*value="([^"]+)"', html)[1] for k in ("csrf","key")}
        form.update(binding=digest(rt.bindings()[0]),profile="gemma4-12b-qat",planner="outside",objective="Mostrar estado de prueba",
                    scope="Preparar una muestra local",allowed_paths="estado.txt",idle_advice="1")
        yield client,rt,store,form


def preview(client, form):
    res = client.post("/goals",data=form)
    assert res.status_code==200 and "Datos del objetivo" in res.text and "vendor/selected" in res.text
    return re.search(r'name="confirm_plan" value="([a-f0-9]{64})"',res.text)[1]


def test_preview_confirmation_pin_and_one_charge(mixed):
    client,rt,store,form=mixed
    stamp=preview(client,form)
    assert not rt.db.jobs() and not rt.db.rows("SELECT id FROM goals")
    assert client.post("/goals",data=dict(form,scope="Cambio",confirm_plan=stamp)).status_code==409
    confirmed=dict(form,confirm_plan=stamp)
    def create():
        res=client.post("/goals",data=confirmed,follow_redirects=False)
        assert res.status_code==303,res.text
        return res.headers["location"]
    loc=create()
    assert create()==loc
    calls=[]
    def respond(reviewer,q,kind,payload,rid):
        calls.append((kind,q["supervisor"],payload))
        return {"tasks":plan}
    rt.call=respond
    rt.tick();rt.tick()
    goal=rt.goals.get(loc.split("/")[-1])
    auth=json.loads(goal["authority"])
    assert goal["state"]=="draft" and not rt.db.jobs()
    assert auth["external_planner"]["input_digest"]==digest(calls[0][2])
    assert calls==[("plan","outside",input_for(form["objective"],form["scope"],auth))]
    assert store.profile("outside")["model"]=="vendor/selected" and goal["supervisor"]=="gemma4-12b-qat"
    # Make the paid planner unavailable before execution. Deterministic verification still recovers the same task.
    rt.goals.approve(goal["id"],goal["revision"])
    rt.goals.approve(goal["id"],goal["revision"])
    store.change_profile_state("outside",1,"archive")
    rt.tick()
    first=rt.goals.items(goal["id"])[0]["job"]
    rt.remotes.finish(first,write(rt.remotes.p,"estado.txt","incompleto"))
    rt.tick();rt.tick()
    second=rt.goals.items(goal["id"])[0]["job"]
    assert first!=second and rt.db.job(first)["task_id"]==rt.db.job(second)["task_id"]
    rt.remotes.finish(second,write(rt.remotes.p,"estado.txt","listo"))
    rt.tick();rt.tick()
    assert len(calls)==1 and rt.goals.items(goal["id"])[0]["state"]=="verified"
    assert not rt.db.reservations()
    assert "Pedir una segunda opinión" in client.get(loc).text


def test_lost_response_requires_explicit_local_choice(mixed):
    client,rt,store,form=mixed
    stamp=preview(client,form)
    loc=client.post("/goals",data=dict(form,confirm_plan=stamp),follow_redirects=False).headers["location"]
    calls=[]
    def respond(reviewer,q,kind,payload,rid):
        calls.append(q["supervisor"])
        if q["supervisor"]=="outside": raise TimeoutError
        return {"tasks":plan}
    rt.call=respond
    rt.tick();rt.tick()
    q=rt.goals.get(loc.split("/")[-1])
    assert q["state"]=="plan_error" and calls==["outside"]
    data=dict(csrf=form["csrf"],revision=q["revision"])
    assert client.post(loc+"/regenerate",data=data).status_code==409
    assert client.post(loc+"/regenerate",data=dict(data,local_retry="1"),follow_redirects=False).status_code==303
    rt.tick()
    assert calls==["outside","gemma4-12b-qat"] and not rt.db.jobs()


def test_preview_expires_with_profile_change(mixed):
    client,rt,store,form=mixed
    stamp=preview(client,form)
    p=store.profile("outside")
    p["model"]="vendor/different"
    store.save_profile({k:v for k,v in p.items() if k not in ("revision","credential_ref")},1)
    assert client.post("/goals",data=dict(form,confirm_plan=stamp)).status_code==409
    assert not rt.db.rows("SELECT id FROM goals")


def test_idle_preparation_is_advice_for_only_one_revision(mixed):
    client,rt,store,form=mixed
    loc=client.post("/goals",data=dict(form,planner="local"),follow_redirects=False).headers["location"]
    card=dict(plan[0],id="T2",after=["T1"],instructions="Comprueba que el estado visible se conserva tras recargar.")
    rt.call=lambda *_: {"tasks":[plan[0],card]}
    gid=loc.split("/")[-1]
    rt.tick(); rt.goals.approve(gid,rt.goals.get(gid)["revision"]);rt.tick()
    seen=[]
    def advise(key,sources,*,system):
        from orchestrator.model_questions import pinned
        assert pinned(rt.goals.get(gid))["idle"] in system
        seen.append(sources)
        return {"items":[dict(kind="check",source="instructions",quote="tras recargar",
                             text="Verifica el resultado en una pestaña recién abierta.")]}
    assert goal_advice.prepare(rt,store,advise) and not goal_advice.prepare(rt,store,advise)
    assert len(seen)==1 and len(rt.db.jobs())==1
    first=rt.goals.items(gid)[0]["job"]
    rt.remotes.finish(first,write(rt.remotes.p,"estado.txt","listo"))
    rt.tick();rt.tick()
    second=next(v["job"] for v in rt.goals.items(gid) if v["name"]=="T2")
    assert "pestaña recién" in rt.db.job(second)["instructions"]
    assert "pestaña recién" not in rt.db.job(first)["instructions"]
    q=rt.goals.get(gid)
    assert not goal_advice.retained(rt.db,dict(q,revision=q["revision"]+1),card)


def test_read_only_change_is_pinned_to_authorized_bytes(mixed):
    _,rt,_,_=mixed
    root=rt.remotes.p
    commit=write(root,"feature.js","export const sample = true;")
    write(root,"feature.js","other")
    proof=dict(kind="git_changed",path="feature.js",head=commit)
    assert goal_advice.change_source(root,proof,["feature.js"])[1]=="export const sample = true;"
    assert goal_advice.change_source(root,proof,["other"]) is None
    assert goal_advice.change_source(root,dict(source="feature.js",status="met",sha256="0"*64),["feature.js"]) is None


def test_model_picker_and_inherited_route(mixed):
    client,rt,_,form=mixed
    settings=client.get("/settings/models?provider=openrouter")
    assert settings.status_code==200 and 'data-openrouter-model' in settings.text
    assert len(re.findall(r'<option value="[^"]+/[^"]+">',settings.text))>10
    assert "fictional-test-value" not in settings.text
    policy=goal_phases.settings(rt.db)
    res=client.post("/settings/supervision",data=dict(csrf=form["csrf"],template="free",planner="outside",etag=policy["etag"]))
    assert res.status_code==200 and goal_phases.settings(rt.db,"demo")["planner"]=="outside"
    assert preview(client,dict(form,planner="inherit"))
    policy=goal_phases.settings(rt.db,"demo")
    res=client.post("/projects/demo/supervision/phases",data=dict(csrf=form["csrf"],template="inherit",planner="local",etag=policy["etag"]))
    assert res.status_code==200 and goal_phases.settings(rt.db,"demo")["planner"]=="local"


def test_phases_and_checks_share_one_sdk_request(mixed,monkeypatch):
    import litellm
    client,rt,store,form=mixed
    captured=[]
    def respond(**kwargs):
        captured.append(kwargs)
        return NS(model_dump=lambda:{"choices":[{"finish_reason":"stop","message":{"content":"{}"}}]})
    monkeypatch.setattr(litellm,"completion",respond)
    q=dict(supervisor="outside",profile_rev=1,project="demo",external_plan=True)
    data=dict(fases=[{"id":"build"}],objetivo="demo",alcance="local",carpeta_producto="demo/src",recorridos_exigidos=["caso uno","caso dos","caso tres"])
    assert goal_model.completion(rt.reviewer,q,"plan",data,"fixture:1")=={}
    req,=captured
    assert set(req["response_format"]["json_schema"]["schema"]["properties"])=={"checks","phases"}
    assert req["model"]=="openrouter/vendor/selected" and req["num_retries"]==0
    assert req["api_base"]=="https://openrouter.ai/api/v1" and json.loads(req["messages"][1]["content"])==data
    with pytest.raises(ValueError,match="no se repite"):
        goal_model.completion(rt.reviewer,q,"plan",data,"fixture:1")
    assert len(captured)==1


def test_provider_error_has_no_credential_or_automatic_replay(mixed,monkeypatch):
    import litellm
    _,rt,_,_=mixed
    class Unavailable(Exception):
        status_code=402
    def reject(**kwargs):
        raise Unavailable("private provider details")
    monkeypatch.setattr(litellm,"completion",reject)
    q=dict(supervisor="outside",profile_rev=1,project="demo",external_plan=True)
    with pytest.raises(ValueError,match="saldo insuficiente") as failure:
        goal_model.completion(rt.reviewer,q,"plan",dict(objetivo="Prueba"),"fixture:unavailable")
    assert "private" not in str(failure.value)
    with pytest.raises(ValueError,match="no se repite"):
        goal_model.completion(rt.reviewer,q,"plan",dict(objetivo="Prueba"),"fixture:unavailable")


def test_external_bounds_and_preview(mixed):
    from orchestrator.goal_planning import output_limit
    client,rt,store,form=mixed
    assert output_limit(None) is None
    assert output_limit(1500)==1500
    assert output_limit(None,"32768")==32768
    assert output_limit(4096,"1024")==1024
    with pytest.raises(ValueError):
        output_limit(4096,"8192")
    stamp=preview(client,dict(form,external_tokens="768"))
    res=client.post("/goals",data=dict(form,external_tokens="1024",confirm_plan=stamp))
    assert res.status_code==409 and not rt.db.jobs()
    assert client.post("/goals",data=dict(form,external_tokens="-1")).status_code==409


@pytest.mark.parametrize("limit", [None,768,32768])
def test_pinned_openrouter_sdk_single_http_body(mixed,monkeypatch,limit):
    import httpx
    from orchestrator.reviews import profile_fields
    _,rt,store,_=mixed
    p=profile_fields(store.profile("outside"))
    p["model"]="baidu/ernie-5.5-flash-preview:free"
    store.save_profile(p,1)
    calls=[]
    def send(self,request,**kwargs):
        assert str(request.url)=="https://openrouter.ai/api/v1/chat/completions"
        calls.append(json.loads(request.content))
        return httpx.Response(200,request=request,json={"id":"test", "model":p["model"],
            "choices":[{"index":0,"finish_reason":"stop","message":{"role":"assistant","content":'{"tasks":[]}'}}],
            "usage":{"prompt_tokens":42,"completion_tokens":8,"total_tokens":50}})
    monkeypatch.setattr(httpx.Client,"send",send)
    q=dict(supervisor="outside",profile_rev=2,project="demo",external_plan=True,external_tokens=limit)
    payload=dict(objetivo="Prueba privada ficticia", alcance="Texto.")
    assert goal_model.completion(rt.reviewer,q,"plan",payload,"goal-plan:gx:1")=={"tasks":[]}
    body,=calls
    assert body["provider"]=={"allow_fallbacks":False,"require_parameters":True}
    assert body["model"]==p["model"]
    if limit is None:
        assert "max_tokens" not in body and "max_completion_tokens" not in body
    else:
        assert body["max_tokens"]==limit
    assert json.loads(body["messages"][1]["content"])==payload
    assert rt.reviewer.limits.plan_usage("gx")==dict(prompt_tokens=42,completion_tokens=8,total_tokens=50)


def test_endpoint_rejection_reports_only_status_without_retry(mixed,monkeypatch):
    import litellm
    _,rt,_,_=mixed
    class Rejected(Exception):
        status_code=404
    calls=[]
    def reject(**kwargs):
        calls.append(kwargs["model"])
        raise Rejected("do not expose raw provider detail")
    monkeypatch.setattr(litellm,"completion",reject)
    q=dict(supervisor="outside",profile_rev=1,project="demo",external_plan=True)
    with pytest.raises(ValueError,match="HTTP 404") as err:
        goal_model.completion(rt.reviewer,q,"plan",dict(objetivo="Demo"),"fixture:rejected")
    assert "raw provider" not in str(err.value)
    with pytest.raises(ValueError,match="no se repite"):
        goal_model.completion(rt.reviewer,q,"plan",dict(objetivo="Demo"),"fixture:rejected")
    assert len(calls)==1


def test_local_second_reading_is_advisory_and_revision_bound(mixed):
    from orchestrator import plan_critique as critique
    client,rt,_,form=mixed
    loc=client.post("/goals",data=dict(form,confirm_plan=preview(client,form)),follow_redirects=False).headers["location"]
    goal=loc.split("/")[-1]
    rt.call=lambda *args: {"tasks":plan}
    rt.tick()
    q=rt.goals.get(goal)
    first=json.loads(q["plan"])[0]
    replacement="Contrasta la muestra con el resultado esperado antes de entregarla."
    result={"findings":[{"target":first["id"]+".entrega","source":"R2","risk":"Un fichero vacío también pasaría.","replacement":replacement}]}
    result["findings"].append(dict(target="T1.C1", source="R1", risk="La prueba no identifica la muestra.",
                                   replacement="Identifica la muestra de la comprobación."))
    headers=client.get(loc+"/revision").headers
    assert "Lectura local pendiente" in client.get(loc).text and not rt.db.jobs()
    def busy(key,data,on_outcome,**kw):
        on_outcome("slot_busy")
        return None
    assert critique.prepare(rt,busy)
    assert critique.reading(rt.db,q)["state"]=="busy"
    assert not critique.prepare(rt,lambda *a,**k:pytest.fail("busy slot"))
    from unittest.mock import patch
    import time
    rates={first["id"]:"Prueba débil"}
    with patch("orchestrator.plan_critique.time.time",return_value=time.time()+60):
        assert critique.prepare(rt,lambda *a,**k:rates)
        assert critique.reading(rt.db,q)["coverage"]==rates
        assert critique.prepare(rt,busy)
        assert critique.reading(rt.db,q)["coverage"]==rates
    with patch("orchestrator.plan_critique.time.time",return_value=time.time()+120):
        assert critique.prepare(rt,lambda *a,**k:result)
    assert not critique.prepare(rt,lambda *a,**k:pytest.fail("duplicate"))
    assert client.get(loc+"/revision",headers={"If-None-Match":headers["etag"]}).status_code==204
    page=client.get(loc).text
    assert "Comparar con el original" in page and replacement in page and q==rt.goals.get(goal)
    data=dict(csrf=form["csrf"],revision=q["revision"],use_reading=[first["id"]+".entrega","T1.C1"])
    assert client.post(loc+"/save",data=dict(data,use_reading=["T2.C99"])).status_code==409
    assert client.post(loc+"/save",data=dict(data,instruction_0="Mi propia edición")).status_code==409
    assert client.post(loc+"/save",data=data,follow_redirects=False).status_code==303
    new=rt.goals.get(goal)
    assert new["revision"]==q["revision"]+1 and json.loads(new["plan"])[0]["instructions"]==replacement
    assert json.loads(new["plan"])[0]["criteria"][0]["label"]==result["findings"][1]["replacement"]
    assert client.post(loc+"/save",data=data).status_code==409
    def approve_while_reading(*a,**kw):
        rt.goals.approve(goal,new["revision"])
        return {"findings":[]}
    assert critique.prepare(rt,lambda *a,**kw:rates)
    assert critique.prepare(rt,approve_while_reading)
    assert critique.reading(rt.db,rt.goals.get(goal)) is None
    assert not rt.db.jobs()


def test_plan_reading_rejects_unattributed_or_private_suggestions():
    from orchestrator.plan_critique import validate
    src={"petición":{"R1":"Guardar archivo","R2":"En la demo"}}
    targets={"T1.entrega":"Anunciar éxito"}
    row=dict(target="T1.entrega",source="R1",
             risk="Sólo se comprueba el mensaje.",replacement="Contrasta el archivo guardado.")
    assert validate({"findings":[]},src,targets,"test-only-key")==[]
    for change in (dict(requirement="Añadir otro servicio"),dict(original="Archivo descargado"),dict(target="T2.C1"),
                   dict(risk="test-only-key"),dict(replacement=targets["T1.entrega"]),dict(source="R9")):
        with pytest.raises(ValueError):
            validate({"findings":[dict(row,**change)]},src,targets,"test-only-key")
    with pytest.raises(ValueError):
        validate({"findings":[row,row]},src,targets,"test-only-key")
    assert validate({"findings":[row]},src,targets,"test-only-key")[0]["requirement"]=="Guardar archivo"


def test_question_controls_pin_actual_sdk_requests_and_restore(mixed, monkeypatch):
    import litellm
    from orchestrator import model_questions as mq, plan_critique
    client,rt,_,form=mixed
    route="/projects/demo/supervision/phases"
    def save(stage, text, project="demo", reset=False):
        url=route if project else "/settings/supervision"
        values=dict(csrf=form["csrf"],question_role=stage,question=text,
                    question_version=mq.policy(rt.db,project)["etag"])
        if reset:
            values["reset_question"]="1"
        assert client.post(url,data=values,follow_redirects=False).status_code==303
        return values
    save("plan","Instrucción general de planificación.",project="")
    assert mq.policy(rt.db,"demo")["effective"]["plan"]=="Instrucción general de planificación."
    for role in mq.GOAL_STAGES:
        last=save(role,"Pregunta de ensayo "+role)
    assert client.post(route,data=last).status_code==409
    stale=preview(client,form)
    save("plan","Pregunta final del plan.")
    assert client.post("/goals",data=dict(form,confirm_plan=stale)).status_code==409
    text=client.post("/goals",data=form).text
    assert "Pregunta final del plan." in text and not rt.db.jobs()
    loc=client.post("/goals",data=dict(form,confirm_plan=preview(client,form)),follow_redirects=False).headers["location"]
    goal=loc.split("/")[-1]
    q=rt.goals.get(goal)
    pinned=mq.pinned(q)
    save("plan","",reset=True)
    assert pinned["plan"]=="Pregunta final del plan." and mq.policy(rt.db,"demo")["effective"]["plan"]!=pinned["plan"]
    calls=[]
    def sdk(**kwargs):
        calls.append(kwargs)
        return NS(model_dump=lambda:{"model":"fixture/reported","choices":[{"finish_reason":"stop",
                    "message":{"content":'{"tasks":[]}'}}]})
    monkeypatch.setattr(litellm,"completion",sdk)
    for stage in ("plan","evidence","recovery"):
        params=dict(q)
        if stage=="plan":
            params.update(supervisor="outside",profile_rev=1,external_plan=True)
        goal_model.completion(rt.reviewer,params,stage,{},"qa-model:"+stage)
        system=calls[-1]["messages"][0]["content"]
        assert pinned[stage] in system
        if stage=="plan":
            assert calls[-1]["model"]=="openrouter/vendor/selected" and pinned["coverage"] not in str(calls[-1])
        observed=mq.usages(rt.db,"goal:"+goal)[stage]
        assert observed["system_sha"]==mq.fingerprint(system) and observed["system_text"]==system
    rt.call=lambda *_:{"tasks":plan}
    rt.tick()
    for stage,result in [("coverage",{"T1":"Alineada"}),("challenge",{"findings":[]})]:
        def local(key,data,*,system,**kw):
            assert pinned[stage] in system
            return result
        assert plan_critique.prepare(rt,local)
    page=client.get(loc)
    assert page.status_code==200 and "Mensaje de sistema" in page.text and "Pregunta final del plan." in page.text
    assert rt.goals.get(goal)["state"]=="draft" and not rt.db.jobs()
    assert client.get(route).status_code==200
    assert set(mq.usages(rt.db,"project:demo"))=={"plan","coverage","challenge","evidence","recovery"}
