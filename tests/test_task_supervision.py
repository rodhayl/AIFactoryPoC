import json
from types import SimpleNamespace as NS

import pytest
from orchestrator.db import DB
from orchestrator.goal_runtime import Runtime
from orchestrator.goals import GoalError
from orchestrator.task_supervision import attach, configure, policy, watch_existing
from test_supervised_goals import Manager
from test_orchestrator import env as web_env


@pytest.fixture
def env(tmp_path):
    db = DB(tmp_path / "app")
    manager = Manager(db)
    profile = dict(id="gemma4-12b-qat", model="gemma4-12b-qat", provider="local_openai",
                   mode="completion", api_base="http://127.0.0.1:18081/v1", revision=2)
    reviewer = NS(store=NS(profile=lambda _: profile), allow_calls=True)
    def assess(reviewer, goal, kind, packet, rid):
        assert kind == "evidence"
        return {"items":[{"index":i["index"], "status":"met", "source":"tests1",
                          "quote":"Cliente demo devolvió 200"} for i in packet["criteria"]]}
    rt = Runtime(NS(goal_channels={}), db, reviewer, manager, call=assess)
    return db, manager, rt


def admit(env, key="alpha", mode="project", git=False):
    db, manager, rt = env
    target = dict(mode="remote_machine", project_id="demo", machine_id="m1", agent_id="agy7",
                  thread_id="s7", remote_dependencies=[])
    if git:
        target["source_channel"] = {"channel":"demo","fingerprint":"fingerprint","request_id":key}
    with db.tx() as c:
        j, new = db.create_job(dedup_key=key, project_id="demo", agent_id="agy7", title="Cliente demo",
                               instructions="Sólo consulta del cliente; conserva el resultado anterior.",
                               criteria=["Acceso desde el cliente demo"], created_by="user", target=target,c=c)
        if new:
            attach(rt, c, j, mode)
    return j


@pytest.mark.parametrize("git",[False,True])
def test_project_roundtrip(env,git):
    db, manager, rt = env
    untouched = admit(env, "before")
    configure(rt, "demo", True, 0)
    with pytest.raises(GoalError):
        configure(rt, "demo", False, 0)
    first = admit(env, git=git)
    direct = admit(env, "direct", "direct")
    assert first == admit(env, git=git)
    assert len(db.rows("SELECT * FROM goal_attempts")) == 1
    goal = db.one("SELECT goal FROM goal_attempts WHERE job=?", (first,))[0]
    manager.finish(first, "", "Sólo consta localhost.")
    rt.tick()
    assert rt.goals.items(goal)[0]["state"] == "followup"
    rt.goals.pause(goal, True)
    rt.tick()
    assert len(db.jobs()) == 3
    rt.goals.pause(goal, False)
    if git:
        manager.git_channel_guard = lambda s: (False, "STOP")
        rt.tick()
        assert len(db.jobs()) == 3
        manager.git_channel_guard = lambda s: (True, "")
    rt.tick()
    current = rt.goals.items(goal)[0]
    second = current["job"]
    assert current["attempt"] == 2 and db.job(second)["task_id"] == db.job(first)["task_id"]
    assert db.job(first)["instructions"] in db.job(second)["instructions"]
    if git:
        target=json.loads(db.job(second)["target_json"])
        assert target["supervised_git_origin"] == first and "source_channel" not in target
    manager.finish(second, "", "Cliente demo devolvió 200")
    rt.tick()
    assert rt.goals.get(goal)["state"] == "complete"
    rt.tick()
    assert len(db.jobs()) == 4
    assert {j["id"] for j in db.jobs()} == {first,second,untouched,direct}


def test_active_adoption_unknown_and_limit(env):
    db, manager, rt = env
    first = admit(env)
    db.update_job(first, status="uncertain")
    goal = watch_existing(rt, first, "demo","m1","user")
    assert watch_existing(rt, first,"demo","m1","user") == goal
    rt.tick()
    assert len(db.jobs()) == 1 and db.job(first)["status"] == "uncertain"
    manager.finish(first,"","Sólo localhost")
    rt.tick(); rt.tick()
    second = rt.goals.items(goal)[0]["job"]
    manager.finish(second,"","Otra vez localhost")
    rt.tick(); rt.tick()
    assert rt.goals.items(goal)[0]["state"] == "stalled"
    assert len(db.jobs()) == 2
    from orchestrator.task_supervision import project_progress
    assert project_progress(db,"demo")["no_gain"] == 1
    assert project_progress(db,"otro")["no_gain"] == 0
    with pytest.raises(GoalError):
        watch_existing(rt, first,"otro","m1","user")


def test_first_time_sufficient_and_ineligible(env):
    db,manager,rt = env
    first = admit(env,mode="gemma")
    manager.finish(first,"","Cliente demo devolvió 200")
    rt.tick()
    assert len(db.jobs()) == 1 and db.one("SELECT state FROM goals")[0] == "complete"
    configure(rt,"demo",True,0)
    rt.reviewer.allow_calls=False
    admit(env,"next")
    assert len(db.rows("SELECT * FROM goals")) == 1
    with pytest.raises(GoalError):
        admit(env,"explicit","gemma")
    assert len(db.jobs()) == 2 and policy(db,"demo")["enabled"]


def test_text_evidence_only_proves_requested_text(env):
    db,m,rt=env
    job=admit(env,mode="gemma")
    goal=db.one("SELECT * FROM goals")
    plan=json.loads(goal["plan"])
    plan[0]["criteria"]=[{"kind":"answer","label":"Contenido de la respuesta: describe el estado"}]
    db.conn().execute("UPDATE goals SET plan=? WHERE id=?",(json.dumps(plan),goal["id"]))
    m.finish(job,"")
    m.receipt["evidence"]=[{"id":"answer","kind":"result","content":json.dumps(
        {"source":"acp_agent_report","report":{"summary":"La demo está preparada para lectura."}})}]
    rt.call=lambda *_: {"items":[{"index":0,"status":"met","source":"answer","quote":"preparada para lectura"}]}
    rt.tick()
    assert rt.goals.get(goal["id"])["state"]=="complete"


def test_supervision_busy_does_not_duplicate(env,monkeypatch):
    from orchestrator import task_supervision
    from orchestrator.goal_model import completion
    db,m,rt=env
    job=admit(env,mode="gemma")
    m.finish(job,"","Cliente demo devolvió 200")
    real_test_assessor=rt.call
    rt.call=completion
    monkeypatch.setattr(task_supervision,"available",lambda *_:False)
    rt.tick(); rt.tick()
    item=db.one("SELECT * FROM goal_items")
    assert "Esperando al perfil local" in item["note"] and item["state"]=="running" and len(db.jobs())==1
    rt.call=real_test_assessor
    rt.tick()
    assert rt.goals.get(item["goal"])["state"]=="complete" and len(db.jobs())==1


def test_native_receipt_projected_only_when_bound(env):
    from copy import deepcopy
    from orchestrator.remote_closure import digest
    from orchestrator.reviews import snapshot
    db,_,_=env
    jid=admit(env)
    job=db.job(jid)
    ident=dict(machine_id="m1",agent_id="agy7",project_id="demo",task_id=job["task_id"],thread_id="s7",dispatch_id="disp1")
    body={"source":"acp_agent_report","backend":"antigravity","dispatch_id":"disp1","session_id":"s7","stop_reason":"end_turn",
          "report":{"summary":"Resultado declarado","criteria":[{"id":1,"met":True,"evidence":"Lectura desde el cliente"}]}}
    receipt={"receipt_id":"r1","identity":ident,"technical_status":"succeeded",
             "evidence":[{"kind":"result","id":"acp:disp1","content":json.dumps(body)}]}
    remote={"id":"disp1","primary_job_id":jid,"backend":"antigravity","result":{"receipt_id":"r1","phase":"validated_acp_report"},
            "identity":ident,"closure":{"receipt":receipt,"receipt_sha256":digest(receipt),"identity":ident,"integrity":True}}
    db.update_job(jid,status="succeeded",result_json=json.dumps({"remote_dispatch_id":"disp1","ok":False,"execution":{"receipt_sha256":digest(receipt)}}))
    db.set_intent(jid,"send_prompt","done",{"remote_dispatch_id":"disp1"})
    db.review_remote_job=lambda *_:deepcopy(remote)
    s=snapshot(db,jid)
    assert s["receipt_bound"] and s["criteria"][0]["reported_evidence"]=="Lectura desde el cliente"
    remote["primary_job_id"]="other"
    assert not snapshot(db,jid)["receipt_bound"]


def test_gui_select_preview_confirm_and_repeat(web_env):
    from test_remote_web_service import setup
    from test_workspace import HDR
    from test_remote_web import fields
    # Reuse the regular project's isolated web/registry fixture without live clients.
    e = web_env
    client,manager,transport,_ = setup(e)
    rt=manager.goal_runtime
    rt.reviewer.allow_calls=True
    rt.reviewer.store.save_profile(dict(id="gemma4-12b-qat",label="Gemma demo",provider="local_openai",
        mode="completion",model="gemma4-12b-qat",api_base="http://127.0.0.1:18081/v1"),0)
    policy_path="/projects/demo/supervision"
    page=client.get(policy_path,headers=HDR)
    import re
    csrf=re.search(r'name="csrf" value="([^"]+)"',page.text)[1]
    assert client.post(policy_path,headers=HDR,data=dict(csrf=csrf,revision=0,mode="project")).status_code==200
    assert policy(e.db,"demo")["enabled"]
    from test_remote_web import Forms
    page = client.get('/machines/linux', headers=HDR)
    page = client.post('/machines/linux/verify',data=fields(page,'/verify'),headers=HDR)
    activate=next(f['fields'] for f in Forms(page.text).forms if f['fields'].get('action')=='activate')
    client.post('/machines/linux/action',data=activate,headers=HDR)
    path="/machines/linux/jobs"
    page=client.get(path,headers=HDR)
    f=fields(page,"/jobs")
    values=dict(f,target="demo|a1|thread-existing",supervision="project",delivery="now",title="Una tarea",
                instructions="Sólo demo.",criteria="Texto de entrega: preparado")
    assert client.post(path+"/preview",headers=HDR,data=values).status_code==200 and not e.db.jobs()
    values["confirm_send"]="yes"
    for _ in range(2):
        r=client.post(path,headers=HDR,data=values,follow_redirects=False)
        assert r.status_code==303, r.text[:200]
    assert len(e.db.jobs())==1 and len(e.db.rows("SELECT * FROM goal_attempts"))==1
    goal=e.db.one("SELECT id FROM goals")[0]
    for path in ["/tasks","/projects/demo","/goals/"+goal]:
        page=client.get(path,headers=HDR)
        assert page.status_code==200
    assert not transport.dispatches
