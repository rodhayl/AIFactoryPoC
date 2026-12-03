import json
import re
from types import SimpleNamespace

import pytest
from orchestrator import goal_model, goal_phases, plan_critique
from orchestrator.goals import enc, manifest
from test_mixed_planning import mixed
from test_orchestrator import env

def card():
    return dict(id="T1",title="Informe",instructions="Entrega un texto.",after=[],
                criteria=[dict(kind="answer",label="Contenido de la respuesta: explica el resultado.")])

def create(mixed, **values):
    client,rt,store,form=mixed
    data=dict(form,planner="local",autonomy="yolo",**values)
    first=client.post("/goals",data=data)
    assert first.status_code==200 and "Autorizar y empezar en YOLO" in first.text
    assert not rt.db.jobs() and not rt.db.rows("select id from goals")
    stamp=re.search(r'name="confirm_plan" value="([a-f0-9]{64})"',first.text)[1]
    assert client.post("/goals",data=dict(data,scope="Otro contenido",confirm_plan=stamp)).status_code==409
    response=client.post("/goals",data=dict(data,confirm_plan=stamp),follow_redirects=False)
    assert response.status_code==303
    return response.headers["location"].split("/")[-1]


@pytest.mark.parametrize("result",["ready","busy","unavailable","finding","operator-edit"])
def test_yolo_preview_review_and_single_start(mixed,result):
    client,rt,store,_=mixed
    gid=create(mixed)
    rt.call=lambda *args: {"tasks":[card()]}
    rt.tick()
    q=rt.goals.get(gid)
    assert q["state"]=="draft" and not rt.db.jobs()
    assert client.get("/goals/"+gid).status_code==200
    assert not rt.goals.items(gid)
    if result=="operator-edit":
        rt.goals.save(gid,q["revision"],[dict(card(),title="Edición humana")])
        rt.tick()
        assert not rt.goals.items(gid)
        return
    store.resolve_credential=lambda p:"fixture-credential"
    def complete(key,data,**kw):
        if result=="busy":
            kw["on_outcome"]("slot_busy")
            return None
        if result=="unavailable":
            return None
        if "primera_lectura" not in data:
            return {"T1":"Alineada"}
        return {"findings":[dict(target="T1.entrega",source="R1",risk="Falta el resultado.",replacement="Texto sugerido.")] if result=="finding" else []}
    plan_critique.prepare(rt,complete)
    plan_critique.prepare(rt,complete)
    rt.tick()
    if result=="ready":
        assert rt.goals.get(gid)["state"]=="active"
        rt.tick();rt.tick()
        assert len(rt.goals.items(gid))==len(rt.db.jobs())==1
        assert rt.db.one("select count(*) from events where kind='goal_auto_started'")[0]==1
    elif result=="finding":
        changed=rt.goals.get(gid)
        assert changed["revision"]==q["revision"]+1
        new=json.loads(changed["plan"])[0]
        assert changed["objective"] in new["instructions"]
        assert "Texto sugerido" not in new["instructions"] and new["criteria"]==card()["criteria"]
        plan_critique.prepare(rt,complete);plan_critique.prepare(rt,complete);rt.tick()
        assert "objeción" in rt.goals.get(gid)["note"] and not rt.db.jobs()
    else:
        assert not rt.goals.items(gid) and rt.goals.get(gid)["state"]=="draft"
        assert ("detenido" in rt.goals.get(gid)["note"])==(result=="unavailable")

def test_settings_inheritance_and_frozen_limits(mixed):
    _,rt,_,_=mixed
    def save(project,**kwargs):
        goal_phases.configure(rt.db,project,dict(template="free",etag=goal_phases.settings(rt.db,project)["etag"],**kwargs))
    save("",autonomy="yolo",followups="2",sources="receipt_git")
    save("demo",followups="0",sources="receipt")
    gid=create(mixed)
    save("demo",autonomy="manual",followups="1")
    auth=json.loads(rt.goals.get(gid)["authority"])
    assert (auth["autonomy"],auth["max_followups"],auth["recovery_sources"])==("yolo",0,"receipt")

def test_typed_artifact_and_capabilities():
    def variants(**opts):
        schema=goal_model.local_plan_schema(**opts)["json_schema"]["schema"]
        return schema["properties"]["tasks"]["items"]["properties"]["criteria"]["items"]["anyOf"]
    limited=[k for row in variants(files=False,git=False,attachments=False) for k in row["properties"]["kind"]["enum"]]
    assert set(limited)=={"answer","recipient_receipt","receipt_text"}
    for expected in (None, False, 0, "Completo"):
        c=dict(kind="artifact_json",field="ocupacion",equals=expected,label="Aforo esperado",path="demo/aforo.json")
        row=dict(card(),criteria=[c]);row["requisitos_previos"]=row.pop("after")
        parsed=goal_model.decode_local_plan({"tasks":[row]})
        saved=manifest(parsed["tasks"])[0]["criteria"][0]
        assert json.loads(saved["text"])==dict(field="ocupacion",equals=expected)

def test_real_local_json_contract(env,monkeypatch):
    from test_supervision_local_model import PROFILE_DIR, profile
    if not PROFILE_DIR:
        pytest.skip("Requiere el perfil Gemma local instalado")
    from orchestrator.reviews import Reviewer,ReviewStore
    from orchestrator.ticket_preparation import local_slot_ready
    p,key=profile()
    assert local_slot_ready(key)
    rev=Reviewer(env.db,ReviewStore(env.cfg.data_dir/'local-qa.sqlite'),allow_calls=True)
    monkeypatch.setattr(rev.store,'profile',lambda _:p)
    monkeypatch.setattr(rev.store,'resolve_credential',lambda _:key)
    q=dict(id='qa-yolo',supervisor=p['id'],profile_rev=p['revision'],project='demo',
           authority=enc(dict(new_checkout='/demo',delivery_only=True)))
    payload=dict(objetivo='Entregar un fichero JSON con el aforo indicado.',
                 alcance='Una tarjeta. Comprueba mediante artifact_json que demo/aforo.json tiene el campo ocupacion igual al entero 2.',
                 rutas_aprobadas=['demo'])
    out=goal_model.completion(rev,q,'plan',payload,'qa-yolo:plan')
    rows=manifest(out['tasks'])
    assert any(c['kind']=='artifact_json' and c['path']=='demo/aforo.json' and json.loads(c['text'])=={'field':'ocupacion','equals':2}
               for t in rows for c in t['criteria'])

def test_repair_existing_goal_and_disarm(mixed):
    client,rt,store,form=mixed
    gid=create(mixed)
    rt.call=lambda *args: {"invalid":True}
    rt.tick();q=rt.goals.get(gid)
    assert q["state"]=="plan_error"
    page=client.get("/goals/new?repair="+gid)
    assert page.status_code==200 and 'readonly' in page.text and form["objective"] in page.text
    data=dict(form,planner="local",autonomy="yolo",repair_id=gid,repair_revision=q["revision"])
    review=client.post("/goals",data=data)
    stamp=re.search(r'name="confirm_plan" value="([a-f0-9]{64})"',review.text)[1]
    confirm=dict(data,confirm_plan=stamp)
    assert client.post("/goals",data=confirm,follow_redirects=False).headers['location']=="/goals/"+gid
    assert client.post("/goals",data=confirm).status_code==409
    rt.call=lambda *args:{"tasks":[card()]}
    rt.tick();q=rt.goals.get(gid)
    assert q["state"]=="draft"
    assert client.post("/goals/"+gid+"/disarm",data=dict(csrf=form["csrf"],revision=q["revision"]),follow_redirects=False).status_code==303
    rt.tick()
    assert json.loads(rt.goals.get(gid)["authority"])["autonomy"]=="manual"
    assert not rt.goals.items(gid) and len(rt.db.rows("SELECT id FROM goals"))==1


def test_real_local_semaphore_plan(env,monkeypatch):
    from test_supervision_local_model import PROFILE_DIR,profile
    if not PROFILE_DIR:
        pytest.skip("Requiere el perfil Gemma local instalado")
    from orchestrator import model_questions
    from orchestrator.goal_runtime import Runtime
    from orchestrator.reviews import Reviewer,ReviewStore
    from orchestrator.ticket_preparation import local_slot_ready
    from test_supervised_goals import Manager,qargs
    p,key=profile()
    assert local_slot_ready(key)
    rev=Reviewer(env.db,ReviewStore(env.cfg.data_dir/'isolated.sqlite'),allow_calls=True)
    monkeypatch.setattr(rev.store,'profile',lambda _:p)
    monkeypatch.setattr(rev.store,'resolve_credential',lambda _:key)
    rt=Runtime(env.cfg,env.db,rev,Manager(env.db))
    scenarios=["Entrar desde cero muestra Disponible y una plaza ocupada.",
               "Entrar con dos plazas ocupadas conserva dos y muestra Completo.",
               "Salir desde dos restablece Disponible y una plaza ocupada."]
    auth=dict(autonomy="yolo",provider="local_openai",model=p["model"],allowed_paths=["aforo"],
              new_checkout=str(env.proj),verification_version=1,owner="",channel="",destination="",
              model_questions=model_questions.freeze(env.db,"demo"))
    goal_phases.freeze(env.db,"demo",dict(workflow="app",required_scenarios="\n".join(scenarios)),auth)
    gid=rt.goals.draft(**qargs(pid=p['id'],pr=p['revision'],authority=auth,
                               objective="Crea una interfaz en español para controlar dos plazas de aforo.",
                               scope="Entrar y salir desde el navegador. Sin red ni dependencias. "+" ".join(scenarios)))
    rt.tick();q=rt.goals.get(gid)
    assert q["state"]=="draft",q["note"]
    rows=json.loads(q["plan"])
    assert len(rows)==5 and {c["reference"] for c in rows[-1]["checks"]} >= set(scenarios)
    for stage in ("coverage","challenge"):
        assert plan_critique.prepare(rt)
    audit=plan_critique.reading(env.db,q)
    assert audit["state"]=="ready" and len(audit["coverage"])==5
    assert not rt.goals.items(gid)

def test_repair_only_one_bad_rule(mixed):
    _,rt,_,_=mixed
    gid=create(mixed)
    prior=card()
    bad=dict(kind="artifact_json",label="Número esperado",path="estado.txt",text="sin estructura")
    second=dict(card(),id="T2",after=["T1"],criteria=[bad])
    payloads=[]
    def call(_reviewer,_q,_kind,payload,_rid):
        payloads.append(dict(payload))
        if len(payloads)==1:
            return dict(tasks=[prior,second])
        return dict(tasks=[dict(second,title="Este cambio se descarta",criteria=[dict(bad,text='{"field":"total","equals":2}')])])
    rt.call=call;rt.tick()
    q=rt.goals.get(gid)
    assert q["state"]=="draft"
    rows=json.loads(q["plan"])
    assert rows[0]==prior and rows[1]["title"]==second["title"] and len(payloads)==2
    assert payloads[1]["criterio_a_corregir"]["regla"]==bad

def test_local_settings_restrict_readonly_recovery(mixed,monkeypatch):
    from orchestrator import goal_recovery
    _,rt,_,_=mixed
    card_def=card()
    card_def["criteria"]=[dict(kind="git_changed",path="qa/test.txt",label="Archivo entregado")]
    q=dict(id="test",objective="Recuperar el archivo aprobado",authority=enc(dict(ordinary_job="original",recovery_sources="receipt")))
    item=dict(job="attempt",state="followup",cause=enc(["Archivo entregado"]))
    calls=[]
    def call(_,q,kind,payload,ref):
        calls.append(payload)
        return {"next":"git"}
    rt.call=call
    monkeypatch.setattr(goal_recovery,"evidence_signal",lambda *a:pytest.fail("Fuente no autorizada"))
    assert goal_recovery.supervised_next(rt,q,item,card_def)==goal_recovery.ACTIONS["remaining"]
    assert calls[0]["opciones"]==["report","remaining"] and calls[0]["comprobaciones"]==[]

def test_legacy_checkout_change_is_a_recoverable_cause():
    from orchestrator.goals import CHECKOUT_CHANGED,GoalError,retained_causes
    assert retained_causes(CHECKOUT_CHANGED)==retained_causes(enc([CHECKOUT_CHANGED]))==[CHECKOUT_CHANGED]
    with pytest.raises((ValueError,GoalError)):
        retained_causes("cualquier otro registro corrupto")


def test_critique_against_actual_receipt_predicate():
    task = dict(card(), criteria=[dict(kind="receipt_text", label="Resumen", text="RECIBIDO")])
    q = dict(plan=enc([task]), objective="Sólo RECIBIDO.", scope="")
    data, targets = plan_critique.material(q)
    assert "report.summary" in data["reglas_de_AIO"]["receipt_text"]
    row = dict(target="T1.C1", source="R1", risk="Admite texto adicional.", replacement="Exigir igualdad.")
    def findings(example):
        proposed = dict(row, ejemplo_de_resumen_que_incumple=example)
        return plan_critique.validate(dict(findings=[proposed]), data, targets, "fixture-key")
    assert not findings("Recibido")
    assert findings("RECIBIDO con texto adicional")[0]["requirement"] == "Sólo RECIBIDO."
    assert not findings("")


@pytest.mark.parametrize("exact", [False, True])
def test_real_local_review_and_fixture_acp_cycle(env,monkeypatch,exact):
    from dataclasses import replace
    from types import SimpleNamespace
    from test_acp_executor import fake,wait
    from test_supervised_goals import repo,qargs
    from test_supervision_local_model import PROFILE_DIR, profile
    from orchestrator import goal_acp,model_questions,plan_critique
    from orchestrator.local_agent_bridge import LocalAgentConfig
    from orchestrator.goal_runtime import Runtime
    from orchestrator.reviews import Reviewer, ReviewStore
    from orchestrator.ticket_preparation import local_slot_ready

    if not PROFILE_DIR:
        pytest.skip("Requiere el perfil Gemma local instalado")
    p,key=profile()
    assert local_slot_ready(key)
    work=repo(env.proj/'work');launcher=fake(work,'agy7','success','fixture-sid')
    acp=LocalAgentConfig('machine','demo','agy7','',str(env.proj),agy_launcher=launcher,goal_new_checkout=str(work),goal_new_branch='base')
    cfg=replace(env.cfg,local_project_bridges=(acp,))
    monkeypatch.setattr(goal_acp,'validate_profile',lambda *_:work)
    monkeypatch.setattr(goal_acp,'trusted',lambda *_:True)
    rev=Reviewer(env.db,ReviewStore(env.cfg.data_dir/'isolated.sqlite'),allow_calls=True)
    monkeypatch.setattr(rev.store,'profile',lambda _:p)
    monkeypatch.setattr(rev.store,'resolve_credential',lambda _:key)
    rt=Runtime(cfg,env.db,rev,SimpleNamespace(authority_id='fixture'))
    auth=dict(autonomy='yolo',max_followups=1, provider='local_openai',model=p['model'],recovery_sources='receipt',
              new_checkout=str(work),new_launcher=launcher,work_branch='base',verification_version=1,delivery_only=True,
              allowed_paths=[],owner='',destination='',channel='',human=False,model_questions=model_questions.freeze(env.db,'demo'))
    if exact:
        objective = "Entregar el literal Done en el resumen del ejecutor."
        scope = "Una tarjeta. El entregable es únicamente el texto Done en el recibo. Usa receipt_text con el literal Done."
    else:
        objective = "Entregar una respuesta escrita que contenga Done."
        scope = ("Basta encontrar la subcadena Done en el resumen del ejecutor. Se admite cualquier texto adicional. "
                 "Una sola tarjeta, con receipt_text y text igual a Done.")
    gid = rt.goals.draft(**qargs(pid=p['id'],pr=p['revision'],authority=auth,machine='machine',session='',
                                objective=objective, scope=scope))
    rt.tick()
    for _ in range(2):
        if rt.goals.get(gid)['state']!='draft':break
        assert plan_critique.prepare(rt);assert plan_critique.prepare(rt)
        rt.tick()
    if exact:
        q = rt.goals.get(gid)
        assert q['state'] == 'draft' and 'objeción' in q['note']
        assert not env.db.jobs()
        return
    assert rt.goals.get(gid)['state']=='active',rt.goals.get(gid)['note']
    rt.tick();j,=env.db.jobs()
    assert env.db.reserve_next()==j['id']
    rt.new_acp.dispatch(j['id']);wait(rt.new_acp.executor(acp),j['id']);rt.new_acp.dispatch(j['id'])
    rt.tick();rt.tick()
    q=rt.goals.get(gid)
    assert q['state']=='complete' and (work/'prompts').read_text().splitlines()==['agy7']
    assert not env.db.reservations() and len(env.db.jobs())==1 and env.db.job(j['id'])['attempts']==1


@pytest.mark.parametrize("case", ["add", "duplicate", "unattributed", "disarmed", "stopped", "align"])
def test_local_repair_adds_checks_only_to_current_authorized_revision(mixed,env,case):
    from test_supervised_goals import qargs
    client, rt, _, form = mixed
    auth = dict(autonomy="yolo", provider="local_openai", new_checkout=str(env.proj),
                allowed_paths=["demo"], owner="", channel="", destination="")
    goal_phases.freeze(rt.db,"demo",{"workflow":"app"},auth)
    wf = auth["workflow"]
    steps = [dict(phase=s["id"], title=s["title"], work="Comprobar", input="Estado inicial",
                  action="Cambiar", expected="Estado visible", reference="Valor incorrecto") for s in wf["stages"]]
    first = dict(kind="browser_text", input="Inicio", action="Abrir", target="#estado",
                 expected="Abierto", reference="Abrir el panel")
    scope = "Abrir el panel. Cerrar el panel."
    checks = [first]
    if case == "align":
        wrong = dict(first, input="Abrir dos veces", action="Cerrar", expected="0", target="#contador",
                     reference="Cerrar el panel.")
        other = dict(wrong, input="Abrir una vez", expected="Vacío", target="#estado")
        checks.extend([wrong, other])
        checks.extend(dict(first, target=f"#medida{i}") for i in range(5))
    plan = goal_phases.compile_plan(dict(phases=steps,checks=checks),wf,[scope])
    gid = rt.goals.draft(**qargs(pid="gemma4-12b-qat",scope=scope,authority=auth,by="ok@example.com"))
    seq = rt.goals.save(gid,1,plan)
    finding = dict(target="deliver.C1",requirement="Cerrar el panel.",risk="Falta comprobar el cierre.")
    if case == "align":
        finding["replacement"] = enc(dict(wrong, input=other["input"] + " → Cerrar"))
    rt.db.conn().execute("INSERT INTO goal_plan_audits(goal,revision,state,coverage,findings) VALUES(?,?,'ready','{}',?)",
                         (gid,seq,enc([finding])))
    rt.db.conn().execute("INSERT INTO settings(key,value) VALUES(?,?)",("goal-auto-armed:"+gid,str(seq)))
    calls = []
    def model(*args):
        calls.append(args[-1])
        extra = dict(first,action="Cerrar",expected="Cerrado",reference="Cerrar el panel")
        if case == "disarmed":
            rt.db.conn().execute("DELETE FROM settings WHERE key=?", ("goal-auto-armed:"+gid,))
        if case == "unattributed":
            extra["reference"] = "Otra aplicación"
        if case == "add":
            # The optional repair batch also contains an invalid oracle and an
            # unrelated measurement cited from elsewhere in the original request.
            return dict(checks=[dict(extra,kind="file_json",expected="{}"), extra,
                                dict(extra,target="#boton",expected="Abrir"),
                                dict(extra,target="#otro",reference="Abrir el panel")])
        return dict(checks=[first if case == "duplicate" else extra])
    rt.call = model
    if case == "stopped":
        rt.db.conn().execute("DELETE FROM settings WHERE key=?", ("goal-auto-armed:"+gid,))
        rt.db.conn().execute("UPDATE goals SET note=? WHERE id=?",("Inicio autónomo detenido. Revisa el contraste.",gid))
        form = dict(csrf=form["csrf"],revision=seq)
        assert rt.can_resume_check_repair(rt.goals.get(gid))
        assert client.post(f"/goals/{gid}/repair-checks",data=dict(form,revision=seq-1)).status_code==409
        assert client.post(f"/goals/{gid}/repair-checks",data=form,follow_redirects=False).status_code==303
        assert client.post(f"/goals/{gid}/repair-checks",data=form).status_code==409
        assert not calls and not rt.db.jobs()
    rt.extend_delivery_checks(rt.goals.get(gid))
    q = rt.goals.get(gid)
    revised = json.loads(q["plan"])
    assert revised[:-1] == plan[:-1] and revised[-1]["checks"][0] == first
    if case == "align":
        corrected = revised[-1]["checks"]
        assert len(corrected) == 8 and q["revision"] == seq + 1
        assert corrected == [first, dict(wrong, input=other["input"]), *checks[2:]]
        assert not calls and not rt.db.jobs()
        rt.reviewer.store.resolve_credential = lambda profile: "fixture-key"
        assert plan_critique.prepare(rt, lambda *a, **k: {"deliver":"Alineada"})
        def verify(key, payload, **kwargs):
            assert payload["corrección_de_preparación"]["antes"] == wrong["input"]
            assert payload["corrección_de_preparación"]["acción_final"] == "Cerrar"
            return {"R1": dict(estado="cubierto", pruebas=["P2"], pendiente="")}
        assert plan_critique.prepare(rt, verify)
        rt.start_reviewed(q)
        assert rt.goals.get(gid)["state"] == "active"
        assert rt.db.one("select count(*) from events where kind='goal_auto_started'")[0] == 1
        return
    assert len(revised[-1]["checks"]) == {"add":3,"stopped":2}.get(case,1)
    assert q["revision"] == seq + (case in ("add","stopped"))
    assert not rt.extend_delivery_checks(q)
    assert len(calls)==1 and not rt.db.jobs()
    if case in ("add","stopped"):
        rt.reviewer.store.resolve_credential = lambda profile: "fixture-key"
        assert plan_critique.prepare(rt, lambda *a,**k: {"deliver":"Alineada"})
        def contrast(key, payload, **kwargs):
            assert payload["pruebas_previstas"]["P2"]["mediciones"][0]["valor_esperado"] == "Cerrado"
            assert payload["requisitos"]["R1"] == "Cerrar el panel."
            if case == "add":
                assert len(payload["pruebas_previstas"]["P2"]["mediciones"])==2
            refs = ["P2"] if case == "add" else ["P3"]
            return {"R1": dict(estado="cubierto", pruebas=refs, pendiente="")}
        assert plan_critique.prepare(rt, contrast)
        audit = plan_critique.reading(rt.db,q)
        if case=="add":
            assert audit["state"]=="ready" and audit["check_coverage"]["R1"]["checks"][0]["action"]=="Cerrar"
        else:
            assert audit["state"]=="unavailable" and not audit["check_coverage"]
        assert not rt.db.jobs()


@pytest.mark.parametrize("planner", ["local", "outside"])
def test_multiline_goal_preview_and_confirmation_have_one_identity(mixed, planner):
    client, rt, _, form = mixed
    data = dict(form, planner=planner, autonomy="yolo", objective="Semáforo\r\namarillo",
                scope="Entrega en español.\r\n\r\nCon una plaza, muestra amarillo.")
    preview = client.post("/goals", data=data)
    assert preview.status_code == 200
    stamp = re.search(r'name="confirm_plan" value="([a-f0-9]{64})"', preview.text)[1]
    confirmed = dict(data, confirm_plan=stamp)
    assert client.post("/goals", data=dict(confirmed, scope="Otro alcance")).status_code == 409
    assert not rt.db.rows("SELECT id FROM goals")
    first = client.post("/goals", data=confirmed, follow_redirects=False)
    assert first.status_code == 303
    normalized = {k: v.replace("\r\n", "\n") for k, v in confirmed.items()}
    repeat = client.post("/goals", data=normalized, follow_redirects=False)
    assert repeat.status_code == 303 and repeat.headers["location"] == first.headers["location"]
    goal = rt.goals.get(first.headers["location"].split("/")[-1])
    assert (goal["objective"], goal["scope"]) == (normalized["objective"], normalized["scope"])
    assert len(rt.db.rows("SELECT id FROM goals")) == 1 and not rt.db.jobs()


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("scope", " \r\n ", "Completa el campo"),
    ("objective", "á" * 4001, "8.000 bytes"),
    ("scope", "primer\rsegundo", "caracteres de control"),
    ("objective", "token=qa-fixture-value", "datos protegidos"),
])
def test_invalid_goal_text_identified_before_confirmation(mixed, field, value, reason):
    client, rt, _, form = mixed
    res = client.post("/goals", data=dict(form, planner="local", autonomy="yolo", **{field: value}))
    assert res.status_code == 409 and reason in res.text
    assert ("Alcance y restricciones" if field == "scope" else "¿Qué resultado necesitas?") in res.text
    assert "qa-fixture-value" not in res.text and 'name="confirm_plan"' not in res.text
    assert not rt.db.jobs() and not rt.db.rows("SELECT id FROM goals")


def test_repair_reuses_only_an_existing_setup_for_the_same_assertion():
    from orchestrator.goal_runtime import Runtime
    original = dict(kind="browser_text", input="Abrir → Añadir", action="Quitar",
                    reference="El mínimo es cero.", target="#contador", expected="0")
    sibling = dict(original, input="Abrir", target="#estado", expected="Vacío")
    goal = dict(scope=original["reference"], objective="Contador", authority="{}",
                plan=enc([dict(id="deliver", checks=[original, sibling])]))

    def correction(goal, proposal):
        finding = dict(target="deliver.C1", requirement=original["reference"], replacement=enc(proposal))
        return Runtime.setup_correction(goal, dict(findings=[finding]))

    proposed = dict(original, input="Abrir → Quitar")
    assert correction(goal, proposed) == (0, "Abrir")
    for change in (dict(expected="1"), dict(target="#otro"), dict(action="Navegar"),
                   dict(input="Otro sitio → Quitar"), dict(reference="Otra petición.")):
        assert correction(goal, dict(proposed, **change)) is None
    fixed = dict(goal, authority=enc(dict(workflow=dict(required_scenarios=[original["reference"]]))))
    assert correction(fixed, proposed) is None
    assert correction(dict(goal, plan=enc([dict(id="deliver", checks=[original])])), proposed) is None
