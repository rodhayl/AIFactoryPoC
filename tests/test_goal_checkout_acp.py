import json
from dataclasses import replace
from types import SimpleNamespace
from orchestrator import goal_acp, goal_phases, goal_checkout
from orchestrator.goals import digest
from orchestrator.goal_runtime import Runtime
from orchestrator.local_agent_bridge import LocalAgentConfig
from test_acp_executor import fake,wait
from test_supervised_goals import qargs,repo
from test_orchestrator import env

def test_checkout_correction_acp(env,monkeypatch):
    root=repo(env.proj/"client")
    launcher=fake(root,"agy7","ok","session-fixture")
    profile=LocalAgentConfig("machine","demo","agy7","",str(env.proj),agy_launcher=launcher,goal_new_checkout=str(root),goal_new_branch="base")
    cfg=replace(env.cfg,local_project_bridges=(profile,))
    monkeypatch.setattr(goal_acp,"validate_profile",lambda *_:root)
    monkeypatch.setattr(goal_acp,"trusted",lambda _:True)
    check=dict(reference="Elegir B",input="A y B",action="Elegir B",kind="browser_text",target="#pista",expected="Pista B")
    def supervisor(_,q,mode,payload,key):
        if mode=="recovery": return {"next":"remaining"}
        return dict(phases=[dict(phase="deliver",title="Catálogo",work="Elegir B",input="A y B",action="Elegir B",expected="Pista B",reference="Catálogo")],checks=[check])
    rt=Runtime(cfg,env.db,None,SimpleNamespace(authority_id="fixture"),call=supervisor)
    auth=dict(verification_version=1,destination="",work_branch="base",owner="",channel="",human=False,new_checkout=str(root),new_launcher=launcher,allowed_paths=["app"])
    goal_phases.freeze(env.db,"demo",dict(workflow="app"),auth)
    auth["workflow"]["stages"]=[auth["workflow"]["stages"][-1]]
    g=rt.goals.draft(**qargs(machine="machine",session="",authority=auth,objective="Elegir B"))
    rt.tick();q=rt.goals.get(g);card,=json.loads(q["plan"])
    assert not env.db.jobs()
    rt.goals.approve(g,q['revision']);rt.goals.approve(g,q['revision'])
    qa=root/"app/qa";qa.mkdir(parents=True);src=root/"app/src";src.mkdir();(src/"app.html").write_text("<h1>B</h1>")
    (qa/"log").write_text("Caso B"); revision=goal_checkout.fingerprint(root,"app/src")
    ids=[]
    for attempt,observed in enumerate(("Pista A","Pista B"),1):
        rt.tick();job=env.db.reserve_next();assert job
        base=dict(goal=g,phase="deliver",attempt=attempt,source_sha256=revision)
        (qa/"deliver.json").write_text(json.dumps(dict(base,case_sha256=digest(card["case"]),status="passed",evidence="app/qa/log",observed="Caso B")))
        (qa/("deliver-"+digest(check)+".json")).write_text(json.dumps(dict(base,check=digest(check),source_type="controlled",actual=observed,**{k:check[k] for k in ('action','input','target')})))
        rt.new_acp.dispatch(job);wait(rt.new_acp.executor(profile),job);rt.tick();ids.append(job)
        if attempt==1:
            i,=rt.goals.items(g);assert i["state"]=="followup" and "Pista A" in i["cause"]
        else: assert "Pista A" in env.db.job(job)["instructions"]
    rt.tick()
    assert rt.goals.get(g)["state"]=="complete" and not env.db.reservations()
    assert ids[0]!=ids[1] and env.db.job(ids[0])["task_id"]==env.db.job(ids[1])["task_id"]
    assert (root/"prompts").read_text().splitlines()==["agy7","agy7"]
