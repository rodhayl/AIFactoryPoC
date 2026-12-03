import json
from pathlib import Path

import pytest

from orchestrator import goal_checkout as checkout, goal_phases as phases
from orchestrator.goals import GoalError, Goals, digest
from orchestrator.db import DB
from test_supervised_goals import qargs


def write(file, data):
    file.write_text(json.dumps(data))


@pytest.fixture
def bench(tmp_path):
    db = DB(tmp_path/"ledger.db")
    auth = dict(new_checkout=str(tmp_path), allowed_paths=["demo"], destination="", owner="",channel="", verification_version=1)
    phases.freeze(db,"demo",dict(workflow="app",required_scenarios="Elegir B"),auth)
    w = auth["workflow"]
    steps = [dict(phase=x["id"],title=x["title"],work="Verificar",input="B",action="Elegir",expected="Pista B",reference="Catálogo")
             for x in w["stages"]]
    common = dict(reference="Elegir B",input="Colecciones A y B",action="Seleccionar B")
    checks = [dict(common,kind=k,target=t,expected=e) for k,t,e in [
        ("browser_text","#pista","Pista B"), ("api_value","estado","200"),
        ("file_json","estado.json#total","2"), ("file_quote","notas.md","Dos pistas")]]
    plan = phases.compile_plan(dict(phases=steps,checks=checks),w,("Elegir B",))
    src=tmp_path/"demo/src";src.mkdir(parents=True)
    qa=tmp_path/"demo/qa";qa.mkdir()
    write(src/"estado.json",{"total":2});(src/"notas.md").write_text("Dos pistas")
    (qa/"evidencia").write_text("Medición de prueba")
    mgr=Goals(db); g=mgr.draft(**qargs(authority=auth)); rev=mgr.save(g,1,plan);mgr.approve(g,rev);mgr.approve(g,rev)
    card=plan[-1]; checksum=checkout.fingerprint(tmp_path,w["source"])
    report=dict(attempt=1,goal=g,phase="deliver",case_sha256=digest(card["case"]),source_sha256=checksum,status="passed",
                observed="Recorrido probado",evidence="demo/qa/evidencia")
    write(qa/"deliver.json", report)
    for check,value in zip(checks,["Pista B",200]):
        write(qa/("deliver-"+digest(check)+".json"),dict(report,check=digest(check),source_type="controlled",
              input=check["input"],action=check["action"],target=check["target"],actual=value))
    return tmp_path,auth,plan,g,mgr


def observe(b):
    repo,auth,plan,g,_=b
    return phases.observe(repo,auth,plan[-1],plan[-1]["criteria"][0],g,attempt=1)


def test_repo_closure_and_passive_version(bench):
    repo,auth,plan,g,mgr=bench
    v=observe(bench)
    assert v["status"]=="met" and len(v["functional_checks"])==4
    assert "ejecutor" in v["functional_checks"][0]["origin"] and "AIO" in v["functional_checks"][2]["origin"]
    for card in plan:
        job=mgr.dispatch(g,card,next(i for i in mgr.items(g) if i["name"]==card["id"]),{},"")
        assert mgr.outcome(g,card,job,{"0":dict(v,job=job,criterion=digest(card["criteria"][0]))},[],"")
    mgr.close(g,checkout=repo)
    assert mgr.get(g)["state"]=="complete"
    delivery=mgr.packages(mgr.get(g))[0]
    assert delivery["checkout"] and checkout.current_version(repo,delivery)=="vigente"
    (repo/"demo/src/nuevo").write_text("Cambio sin commit")
    assert checkout.current_version(repo,delivery)=="cambió"
    assert len(mgr.items(g))==5 and mgr.get(g)["state"]=="complete"


@pytest.mark.parametrize("key,value", [("actual","Pista A"),("target","#otra"),("source_sha256","old"),
                                       ("check","old"),("input","A"),("action","abrir A"),("goal","otro"),("attempt",True)])
def test_executor_cannot_change_oracle_or_scope(bench,key,value):
    repo,_,plan,_,_=bench
    check=plan[-1]["checks"][0]; trace=repo/("demo/qa/deliver-"+digest(check)+".json")
    write(trace, dict(json.loads(trace.read_bytes()),**{key:value,"expected":value}))
    result=observe(bench)
    assert result["status"]=="contradicted"
    if key=="actual": assert "Pista B" in result["observed"] and "Pista A" in result["observed"]


def test_unavailable_and_wrong_value_types(bench):
    repo,_,plan,_,_=bench
    check=plan[-1]["checks"][1]; trace=repo/("demo/qa/deliver-"+digest(check)+".json")
    write(trace,dict(json.loads(trace.read_bytes()),actual="200"))
    assert observe(bench)["status"]=="contradicted"
    f=repo/"demo/qa/deliver.json"
    write(f,dict(json.loads(f.read_bytes()),status="unavailable",observed="Falta el navegador"))
    assert observe(bench)["intervention"]


def test_source_scope_and_required_case(bench):
    repo,auth,plan,_,_=bench
    wf=auth["workflow"]; expect=checkout.fingerprint(repo,wf["source"])
    (repo/"extra").write_text("ajeno")
    (repo/"demo/qa/otra").write_text("otra")
    assert checkout.fingerprint(repo,wf["source"])==expect
    (repo/"demo/src/link").symlink_to(repo/"extra")
    with pytest.raises(GoalError):checkout.fingerprint(repo,wf["source"])
    for check in plan[-1]["checks"]:check["reference"]="otra"
    with pytest.raises(GoalError):phases.check_plan(plan,wf)


def complete_cards(bench):
    repo, _, plan, g, mgr = bench
    verdict = observe(bench)
    assert verdict["status"] == "met"
    for card in plan:
        i = next(x for x in mgr.items(g) if x["name"] == card["id"])
        job = mgr.dispatch(g, card, i, {}, "")
        assert mgr.outcome(g, card, job, {"0": dict(verdict,job=job,criterion=digest(card["criteria"][0]))}, [], "")
    return job


def test_change_before_close_reuses_same_card(bench):
    repo, _, plan, g, mgr = bench
    job = complete_cards(bench)
    (repo/"demo/src/nuevo").write_text("nuevo")
    mgr.close(g, checkout=repo)
    final = next(x for x in mgr.items(g) if x["name"]=="deliver")
    assert mgr.get(g)["state"]=="active" and final["state"]=="followup" and final["job"]==job
    task_id = final["task"]
    from orchestrator.goal_runtime import Runtime
    from types import SimpleNamespace
    from test_supervised_goals import Manager
    rt = Runtime(SimpleNamespace(goal_channels={}),mgr.db,None,Manager(mgr.db))
    rt.repo = lambda goal: repo
    rt.baseline = lambda goal: ""
    rt.new_acp.blocked = lambda goal: ""
    next_job = rt.admit(mgr.get(g),final,plan[-1])
    assert "La carpeta de producto cambió" in mgr.db.job(next_job)["instructions"]
    assert next_job != job and mgr.db.job(next_job)["task_id"]==task_id
    assert "attempt=2" in mgr.db.job(next_job)["instructions"]
    assert mgr.dispatch(g,plan[-1],final,{},"",final["cause"]) is None
    assert "intento distinto" in phases.observe(repo,bench[1],plan[-1],plan[-1]["criteria"][0],g,attempt=2)["observed"]


def test_operator_failure_preserves_checkout_oracle(bench):
    repo, _, plan, g, mgr = bench
    job = complete_cards(bench)
    mgr.close(g,checkout=repo)
    delivery = mgr.packages(mgr.get(g))[0]
    mgr.package_trial(g,mgr.get(g)["revision"],"owner",job,delivery["sha"],delivery["path"],"failed","Falta el control en Windows")
    fix = json.loads(mgr.get(g)["plan"])[-1]
    assert fix["checks"]==plan[-1]["checks"] and fix["after"]==["deliver"]
    Goals.check_files(json.loads(mgr.get(g)["plan"]),bench[1])
    assert mgr.get(g)["state"]=="active" and len(mgr.items(g))==6


def test_file_checks_ignore_agent_claimed_success(bench):
    repo, _, plan, g, mgr = bench
    for name, content in [("estado.json",'{"total":"2"}'),("notas.md","Otra cita")]:
        file=repo/"demo/src"/name
        old=file.read_bytes()
        file.write_text(content)
        h=checkout.fingerprint(repo,"demo/src")
        for f in (repo/"demo/qa").glob("*.json"):
            write(f,dict(json.loads(f.read_bytes()),source_sha256=h))
        assert observe(bench)["status"]=="contradicted"
        file.write_bytes(old)


def test_local_planning_respects_output_budget(monkeypatch):
    from orchestrator import goal_model
    calls = []
    def complete(reviewer,q,kind,payload,rid):
        calls.append((rid,payload["plan_part"]))
        return {"phases":[1]} if payload["plan_part"]=="phases" else {"checks":payload["recorridos_exigidos"]}
    monkeypatch.setattr(goal_model,"_completion",complete)
    result=goal_model.completion(None,{},'plan',dict(fases=[1],carpeta_producto="app/src",recorridos_exigidos=["uno","dos","tres"]),"plan-1")
    assert result=={"phases":[1],"checks":["uno","dos","tres"]}
    assert calls==[("plan-1","phases"),("plan-1:checks:0","checks"),("plan-1:checks:2","checks")]


def test_two_citations_do_not_make_two_user_journeys():
    check=dict(reference="Elegir B",input="Click en botón B",action="click",target="#titulo",expected="Libro B",kind="browser_text")
    with pytest.raises(GoalError, match="repetidas"):
        checkout.contracts([check,dict(check,reference="Al pulsar B, #titulo muestra Libro B.")])


def test_standalone_download_verifies_exact_files(tmp_path):
    root = tmp_path/"product"
    root.mkdir()
    html = root/"panel.html"
    html.write_bytes(b"<html>Test</html>")
    name = checkout.requested_html(dict(objective="Entrega panel.html",scope="panel.html debe abrirse sin red"))
    assert name == "panel.html"
    delivery = dict(path="product",sha=checkout.fingerprint(tmp_path,"product"))
    assert checkout.standalone_bytes(tmp_path,delivery,name)==html.read_bytes()
    html.write_text("Una versión posterior")
    with pytest.raises(GoalError):
        checkout.standalone_bytes(tmp_path,delivery,name)
    (root/"config.json").write_text("{}")
    delivery["sha"]=checkout.fingerprint(tmp_path,"product")
    with pytest.raises(GoalError):
        checkout.standalone_bytes(tmp_path,delivery,name)
    assert checkout.requested_html(dict(objective="panel.html y otro.html",scope="")) is None


def test_check_journal_size_and_historical_correlation():
    from orchestrator.db import EVENT_MESSAGE_LIMIT
    from orchestrator.goal_checks import event_message,historical_observation
    from orchestrator.goals import enc
    event=dict(job="j1",index=0,criterion="test",receipt="r1",status="met",
               observed="resultado",functional_checks=[{"target":"#contador","expected":"á"*100}]*30)
    old=enc(event)[:EVENT_MESSAGE_LIMIT]
    with pytest.raises(ValueError):
        json.loads(old)
    proof=dict(event,kind="Comprobado por AIO")
    assert historical_observation(old,"j1",0,proof)==event
    assert historical_observation(old,"j2",0,proof) is None
    assert historical_observation(old,"j1",1,proof) is None
    assert historical_observation(old,"j1",0,None) is None
    small=event_message(event)
    assert len(small)<=EVENT_MESSAGE_LIMIT and json.loads(small)["detail_sha256"]==digest(event)
    assert historical_observation(small,"j1",0)["status"]=="met"


def test_truncated_local_phase_outline_recovers_without_replaying_request(monkeypatch):
    from types import SimpleNamespace
    from orchestrator import goal_model
    phases = [{"id": name} for name in ("define", "build", "deliver")]
    payload = dict(fases=phases, carpeta_producto="app/src")
    row = dict(title="Título", work="Trabajo", input="Entrada", action="Acción", expected="Salida", reference="Contraste")
    calls = []
    paused = False

    def complete(reviewer, goal, kind, part, request):
        calls.append(request)
        if request == "outline":
            raise goal_model.PlanOutputTruncated("Límite de salida")
        if part["plan_part"] == "phases":
            assert part["orden_del_plan"] == ["define", "build", "deliver"]
            phase, = part["fases"]
            assert phase["id"] in part["orden_del_plan"]
            return {"phases": [row]}
        return {"checks": ["medición"]}

    monkeypatch.setattr(goal_model, "_completion", complete)
    monkeypatch.setattr(goal_model, "_local_profile", lambda profile: profile == "local fixture")
    reviewer = SimpleNamespace(db=SimpleNamespace(paused=lambda: paused),
                               store=SimpleNamespace(profile=lambda _: "local fixture"))
    goal = dict(supervisor="local")
    result = goal_model.completion(reviewer, goal, "plan", payload, "outline")
    assert result == {"phases": [dict(row, phase=p["id"]) for p in phases], "checks": ["medición"]}
    assert calls == ["outline", "outline:phase:0", "outline:phase:1", "outline:phase:2", "outline:checks:0"]
    calls.clear()
    paused = True
    with pytest.raises(goal_model.GoalError, match="pausó"):
        goal_model.completion(reviewer, goal, "plan", payload, "outline")
    assert calls == ["outline"]
    calls.clear()
    with pytest.raises(goal_model.PlanOutputTruncated):
        goal_model.completion(reviewer, goal, "plan", dict(payload, fases=phases[:1]), "outline")
    assert calls == ["outline"]


def test_plan_critique_knows_when_aio_exposes_the_html_download():
    from orchestrator import plan_critique
    goal = dict(objective="Entrega panel.html", scope="La ficha permite descargarlo.",
                authority=json.dumps({"workflow": {"source":"app/src"}}),
                plan=json.dumps([dict(id="deliver", instructions="Prueba el HTML", criteria=[])]))
    data, _ = plan_critique.material(goal)
    assert data["descarga_de_AIO"]["archivo"] == "panel.html"
    assert "después de verificar" in data["descarga_de_AIO"]["contrato"]
    goal["objective"] += " y muestra.html"
    assert "descarga_de_AIO" not in plan_critique.material(goal)[0]
