import hashlib
import json

import pytest

from orchestrator.db import DB
from orchestrator.goals import GoalError, Goals, digest, manifest
from orchestrator import goal_phases as phases
from test_orchestrator import env


def proposals(*checks):
    return [dict(source="Entrada original", check=check) for check in checks]


def test_inheritance_and_optimistic_writes(tmp_path):
    db = DB(tmp_path/"app.db")
    old = phases.settings(db)
    phases.configure(db,None,{"etag":old["etag"],"template":"report","prompt_build":"Revisar los datos"})
    project = phases.settings(db,"demo")
    assert project["template"]=="report" and project["prompts"]["build"]=="Revisar los datos"
    phases.configure(db,"demo",{"etag":project["etag"],"template":"inherit","prompt_use":"Probar desde el botón"})
    project = phases.settings(db,"demo")
    assert project["template"]=="report" and project["prompts"]["use"]=="Probar desde el botón"
    with pytest.raises(GoalError):
        phases.configure(db,None,{"etag":old["etag"],"template":"free"})
    auth={"new_checkout":str(tmp_path),"allowed_paths":["app"]}
    phases.freeze(db,"demo",{"workflow":"inherit"},auth)
    phases.configure(db,None,{"etag":phases.settings(db)["etag"],"template":"api"})
    assert auth["workflow"]["name"]=="report" and phases.settings(db,"demo")["template"]=="api"


def test_validation_and_real_download_bytes(tmp_path):
    db = DB(tmp_path/"app.db")
    auth = dict(new_checkout=str(tmp_path),allowed_paths=["app"],destination="")
    fingerprint=hashlib.sha256(b"reference bytes").hexdigest()
    phases.freeze(db,"demo",dict(workflow="app",download_reference=fingerprint,package_path="app/app.zip"),auth)
    w=auth["workflow"]
    rows=[dict(phase=s["id"], title=s["title"], work=s["prompt"],input="Dos pistas",action="Elegir una y guardar",
               expected="Una sola descarga correcta", reference="Archivo de referencia") for s in w["stages"]]
    # Previously approved contracts keep their original one-case evidence format.
    w.pop("scenario_version")
    tasks=manifest(phases.compile_plan({"phases":rows},w))
    Goals.check_files(tasks,auth)
    with pytest.raises(GoalError): Goals.check_files(tasks[:-1],auth)
    with pytest.raises(GoalError): phases.compile_plan({"phases":[dict(rows[0],action="")] + rows[1:]},w)
    with pytest.raises(GoalError): Goals.check_files([*tasks[:-1],dict(tasks[-1],criteria=tasks[0]["criteria"])],auth)
    card=tasks[-1]; criterion=card["criteria"][0]
    report=tmp_path/criterion["path"]; report.parent.mkdir(parents=True)
    (tmp_path/"app/app.zip").write_bytes(b"delivery")
    (tmp_path/"app/trace").write_text(json.dumps(dict(event="download",browser="Chromium", download_count=1,bytes=15,sha256=fingerprint)))
    body=dict(goal="gid",phase="deliver",case_sha256=digest(card["case"]),observed="El navegador guardó un archivo",
              evidence="app/trace",status="passed",browser="Chromium",event="download",download_path="app/received.wav",
              package_sha256=hashlib.sha256(b"delivery").hexdigest())
    def check(**change):
        report.write_text(json.dumps(dict(body,**change)))
        return phases.observe(tmp_path,auth,card,criterion,"gid")
    assert check()["status"]=="contradicted"
    (tmp_path/"app/received.wav").write_bytes(b"known fake tone")
    assert check()["status"]=="contradicted"
    (tmp_path/"app/received.wav").write_bytes(b"reference bytes")
    assert check()["status"]=="met"
    for change in [dict(goal="other"), dict(event="clicked"),dict(case_sha256="wrong"),dict(evidence="../other"),
                   dict(package_sha256="old"),dict(download_path=criterion["path"]),dict(status="failed")]:
        assert check(**change)["status"]=="contradicted"
    assert check(status="unavailable")["intervention"]


@pytest.mark.parametrize("external",[True,False])
def test_automatic_package_closure_and_versioned_recovery(tmp_path,external):
    from test_supervised_goals import qargs
    from test_goal_plan_correction import zipped
    from orchestrator.goal_checks import observe
    db=DB(tmp_path/"app.db")
    goals=Goals(db)
    auth=dict(new_checkout=str(tmp_path),allowed_paths=["app"],destination="",owner="",channel="",verification_version=1)
    phases.freeze(db,"demo",dict(workflow="app",package_path="app/app.zip", destination_test="Escuchar en Windows" if external else ""),auth)
    w=auth["workflow"]; g=goals.draft(**qargs(authority=auth))
    rows=[dict(phase=s["id"],title=s["title"],work=s["prompt"],input="Entrada A",action="Acción B",expected="Resultado C",
               reference="Fuente D") for s in w["stages"]]
    plan=phases.compile_plan({"phases":rows,"scenarios":proposals("Dos opciones visibles","Entrada errónea y recuperación")},w,("Entrada original",))
    (tmp_path/"app/qa").mkdir(parents=True)
    package=zipped()
    (tmp_path/"app/app.zip").write_bytes(package)
    (tmp_path/"app/trace").write_text("evidencia de la prueba")
    rev=goals.save(g,1,plan); goals.approve(g,rev); goals.approve(g,rev)
    for card in plan:
        i=next(i for i in goals.items(g) if i["name"]==card["id"])
        job=goals.dispatch(g,card,i,{},'')
        instructions=db.job(job)["instructions"]
        assert g in instructions and digest(card["case"]) in instructions
        record=dict(goal=g,phase=card["id"],case_sha256=digest(card["case"]),status="passed",observed="Resultado del banco",
                    evidence="app/trace",package_sha256=hashlib.sha256(package).hexdigest(),browser="Chromium",event="navigation")
        if card.get("scenarios"):
            traces = {}
            for i, scenario in enumerate(card["scenarios"]):
                rel = f"app/qa/case-{i}.json"
                traces[digest(scenario)] = rel
                (tmp_path/rel).write_text(json.dumps(dict(record,scenario_sha256=digest(scenario),source_type="controlled",checks=[dict(kind="count",target="Opciones",expected=2,actual=2)])))
            record["scenarios"] = traces
            for changed in [{}, dict.fromkeys(traces,next(iter(traces.values()))),
                            dict(zip(traces,reversed(list(traces.values()))))]:
                (tmp_path/card["criteria"][0]["path"]).write_text(json.dumps(dict(record,scenarios=changed)))
                assert phases.observe(tmp_path,auth,card,card["criteria"][0],g)["status"] == "contradicted"
            sample = tmp_path/next(iter(traces.values()))
            raw = sample.read_text()
            for altered, expected in [({"package_sha256":"old"},"contradicted"),({"phase":"old"},"contradicted"),({"checks":[]},"contradicted"),
                                      ({"checks":[dict(kind="count",target="Opciones",expected=2,actual=0)]},"contradicted"),
                                      ({"status":"failed"},"contradicted"),({"status":"unavailable"},"unknown")]:
                sample.write_text(json.dumps(dict(json.loads(raw),**altered)))
                (tmp_path/card["criteria"][0]["path"]).write_text(json.dumps(record))
                assert phases.observe(tmp_path,auth,card,card["criteria"][0],g)["status"] == expected
            sample.write_text(raw)
        (tmp_path/card["criteria"][0]["path"]).write_text(json.dumps(record))
        proof={}
        for n,c in enumerate(card["criteria"]):
            v=phases.observe(tmp_path,auth,card,c,g) if n==0 else observe(c,tmp_path,auth,'','r')
            assert v["status"]=="met"
            proof[str(n)]=dict(v,job=job,criterion=digest(c),receipt='r')
        assert goals.outcome(g,card,job,proof,[],'')
    goals.close(g)
    assert goals.get(g)["state"]==("functional" if external else "complete")
    package=goals.packages(goals.get(g))[0]
    assert bool(goals.needs_package_trial(goals.get(g))) == external
    assert package["executor_tested"] and not package["outcome"]
    with pytest.raises(GoalError):
        goals.package_trial(g,rev,"owner",job,package["sha"],package["path"],"failed","Falló",plan[-1]["scenarios"][0])
    assert not db.rows("SELECT * FROM goal_package_trials WHERE goal=?", (g,))
    goals.package_trial(g,rev,"owner",job,package["sha"],package["path"],"failed","El botón no entrega el archivo.","Pegar otra URL y ver su lista")
    assert len(goals.items(g))==len(plan)+1
    fix=json.loads(goals.get(g)["plan"])[-1]
    assert fix["scenarios"] == [*plan[-1]["scenarios"], "Pegar otra URL y ver su lista"]
    assert fix["case"]==plan[-1]["case"] and fix["criteria"][0]["text"]=="phase_observation"
    with pytest.raises(GoalError):
        goals.package_trial(g,rev,"owner",job,package["sha"],package["path"],"failed","El botón no entrega el archivo.")


def test_template_routes_are_read_only_until_saved(env):
    from starlette.testclient import TestClient
    from orchestrator.web import create_app
    from test_workspace import InertDispatcher, HDR
    from html.parser import HTMLParser

    class InputValues(HTMLParser):
        def handle_starttag(self,tag,attrs):
            v=dict(attrs)
            if tag=="input" and v.get("name") in ("csrf","etag"):
                self.values[v["name"]]=v.get("value")
    app=create_app(env.cfg,env.db,InertDispatcher(),env.herdr,b"x"*32)
    with TestClient(app,client=("127.0.0.1",4455)) as client:
        before=len(env.db.jobs())
        resp=client.get("/settings/supervision",headers=HDR)
        assert resp.status_code==200 and "Fases previas" in resp.text
        inputs=InputValues();inputs.values={};inputs.feed(resp.text)
        data={**inputs.values,"template":"report","enabled_define":"no"}
        bad=client.post("/settings/supervision",data=dict(data,csrf="invalid"),headers=HDR)
        assert bad.status_code==403
        ok=client.post("/settings/supervision",data=data,headers=HDR,follow_redirects=False)
        assert ok.status_code==303
        assert client.post("/settings/supervision",data=data,headers=HDR).status_code==409
        assert phases.settings(env.db)["template"]=="report"
        assert len(env.db.jobs())==before


def test_report_uses_attributed_receipt_without_local_checkout(tmp_path):
    db=DB(tmp_path/"app.db")
    auth={"allowed_paths":[]}
    phases.freeze(db,"test",{"workflow":"report"},auth)
    workflow=auth["workflow"]
    rows=[dict(phase=s["id"],title=s["title"],work="Contrasta los totales",input="Tabla",action="Sumar",
               expected="Balance verificable",reference="Original") for s in workflow["stages"]]
    plan=phases.compile_plan({"phases":rows},workflow)
    Goals.check_files(manifest(plan),auth)
    assert all(x["criteria"][0]["kind"]=="receipt" for x in plan)
    assert "Original" in phases.evidence_instructions(workflow,plan[0],"gid")


def test_required_route_survives_model_omission_and_plan_edit(tmp_path):
    db = DB(tmp_path/"db")
    auth = dict(new_checkout=str(tmp_path), allowed_paths=["app"], destination="")
    always = "Elegir una de dos colecciones y ver sólo sus elementos."
    phases.freeze(db, "demo", dict(workflow="app", package_path="app/app.zip", required_scenarios=always), auth)
    wf = auth["workflow"]
    rows = [dict(phase=s["id"], title=s["title"], work=s["prompt"], input="A", action="B",
                 expected="C", reference="D") for s in wf["stages"]]
    plan = phases.compile_plan(dict(phases=rows, scenarios=proposals("Descarga", "Recuperación")), wf, ("Entrada original",))
    assert plan[-1]["scenarios"] == [always, "Entrada original → Descarga", "Entrada original → Recuperación"]
    with pytest.raises(GoalError, match="literalmente"):
        phases.compile_plan(dict(phases=rows,scenarios=proposals("Uno","Dos")),wf,("Otra orden",))
    Goals.check_files(manifest(plan), auth)
    plan[-1]["scenarios"].remove(always)
    with pytest.raises(GoalError, match="exigidos"):
        Goals.check_files(manifest(plan), auth)


def test_missing_browser_route_gets_one_targeted_continuation(env, monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace
    from orchestrator import goal_acp
    from orchestrator.goal_runtime import Runtime
    from orchestrator.local_agent_bridge import LocalAgentConfig
    from test_acp_executor import fake, wait
    from test_goal_plan_correction import zipped
    from test_supervised_goals import qargs, repo

    checkout = repo(env.proj/"client")
    launcher = fake(checkout, "agy7", "two_checks", "session-fixture")
    profile = LocalAgentConfig("machine","demo","agy7","",str(env.proj),agy_launcher=launcher,
                               goal_new_checkout=str(checkout),goal_new_branch="base")
    cfg = replace(env.cfg,local_project_bridges=(profile,))
    monkeypatch.setattr(goal_acp,"validate_profile",lambda *_:checkout)
    monkeypatch.setattr(goal_acp,"trusted",lambda _:True)
    recovered = []
    def supervisor(_, q, mode, payload, key):
        if mode == "recovery":
            recovered.append(payload)
            return {"next":"remaining"}
        return dict(phases=[dict(phase="deliver",title="Entregar",work="Probar ZIP",input="Dos opciones",
                                 action="Elegir B",expected="Resultado B",reference="Opciones de entrada")],
                    scenarios=proposals("Elegir B","Lista vacía"))
    rt = Runtime(cfg,env.db,None,SimpleNamespace(authority_id="fixture"),call=supervisor)
    auth = dict(verification_version=1,destination="",work_branch="base",owner="",channel="",human=False,
                new_checkout=str(checkout),new_launcher=launcher,allowed_paths=["app"])
    phases.freeze(env.db,"demo",dict(workflow="app",package_path="app/p.zip"),auth)
    auth["workflow"]["stages"] = [auth["workflow"]["stages"][-1]]
    goal = rt.goals.draft(**qargs(machine="machine",session="",authority=auth,objective="Entrada original"))
    rt.tick()
    q = rt.goals.get(goal)
    card, = json.loads(q["plan"])
    rt.goals.approve(goal,q["revision"])
    directory = checkout/"app/qa"
    directory.mkdir(parents=True)
    package = zipped()
    (checkout/"app/p.zip").write_bytes(package)
    (directory/"main.txt").write_text("Observación principal del banco")
    keys = [digest(s) for s in card["scenarios"]]
    body = dict(goal=goal,phase="deliver",case_sha256=digest(card["case"]),status="passed",observed="Leída selección",
                evidence="app/qa/main.txt",package_sha256=hashlib.sha256(package).hexdigest(),
                browser="Chromium",event="navigation",scenarios={})
    def record(n):
        rel = f"app/qa/{n}.json"
        (checkout/rel).write_text(json.dumps(dict(body,scenario_sha256=keys[n],source_type="controlled",
            checks=[dict(kind="count",target="Opciones",expected=n,actual=n)])))
        body["scenarios"][keys[n]] = rel
        (directory/"deliver.json").write_text(json.dumps(body))
    def run_card():
        rt.tick()
        job = env.db.reserve_next()
        assert job
        rt.new_acp.dispatch(job)
        wait(rt.new_acp.executor(profile),job)
        rt.tick()
        return job
    record(0)
    first = run_card()
    item, = rt.goals.items(goal)
    assert item["state"] == "followup" and card["scenarios"][1] in item["cause"]
    record(1)
    second = run_card()
    assert second != first and env.db.job(first)["task_id"] == env.db.job(second)["task_id"]
    assert len(recovered) == 1 and recovered[0]["criterios"] == [card["criteria"][0]["label"]]
    assert recovered[0]["recorridos_pendientes"] == [card["scenarios"][1]]
    rt.tick()
    assert rt.goals.get(goal)["state"] == "complete" and len(env.db.jobs()) == 2 and not env.db.reservations()
    assert (checkout/"prompts").read_text().splitlines() == ["agy7","agy7"]
