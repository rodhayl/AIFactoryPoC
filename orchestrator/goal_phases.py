"""Versioned planning templates. Text guides the supervisor; verification stays in AIO."""
import json

from .goals import digest, enc, line, need, path

PHASES = {
    "define": ("Resultado de usuario", "Define la entrada, el resultado visible y un falso positivo que habría que detectar."),
    "design": ("Diseño de pruebas", "Define casos positivos, negativos y recuperación, con referencias independientes."),
    "build": ("Construcción", "Implementa lo aprobado y prueba las partes afectadas."),
    "use": ("Prueba del recorrido", "Ejercita los controles reales desde la entrega. Observa lo que recibe el cliente."),
    "deliver": ("Entrega", "Prueba la versión entregada y separa lo comprobado de lo pendiente en otro equipo."),
}
TEMPLATES = {
    "app": ("Aplicación con interfaz", tuple(PHASES)),
    "api": ("Servicio o API", ("design", "build", "use", "deliver")),
    "report": ("Informe o análisis", ("define", "build", "deliver")),
}
FIELDS = {"input": "Entrada", "action": "Acción", "expected": "Resultado esperado", "reference": "Con qué se contrasta"}


def settings(db, project=""):
    def read(key):
        row = db.one("SELECT value FROM settings WHERE key=?", ("goal-phases:"+key,))
        return json.loads(row[0]) if row else {}
    base = read("global")
    local = read("project:"+project) if project else {}
    base_prompts = {k: base.get("prompts", {}).get(k, v[1]) for k, v in PHASES.items()}
    template = local.get("template", base.get("template", "free"))
    return dict(template=template, prompts={**base_prompts, **local.get("prompts", {})},
                planner=local.get("planner", base.get("planner", "local")),
                autonomy=local.get("autonomy",base.get("autonomy","manual")),
                followups=local.get("followups",base.get("followups",2)),
                sources=local.get("sources",base.get("sources","receipt_git")),
                inherited=base_prompts if project else {k:v[1] for k,v in PHASES.items()},
                enabled={**base.get("enabled",{}),**local.get("enabled",{})},
                own=local if project else base, etag=digest([base,local]))


def configure(db, project, form):
    with db.tx() as c:
        current = settings(db, project)
        need(form.get("etag")==current["etag"], "Los ajustes cambiaron. Recarga antes de guardar.")
        name = form.get("template")
        need(name in {"free", *TEMPLATES} or project and name=="inherit", "Plantilla desconocida.")
        prompts = {}
        for key in PHASES:
            value = form.get("prompt_"+key, "").strip()
            if value and value != current["inherited"][key]:
                prompts[key] = line(value, 900)
        enabled = {}
        for key in ("define","design"):
            mode = form.get("enabled_"+key,"inherit")
            need(mode in ("inherit","yes","no"), "Selección de fase desconocida.")
            if mode != "inherit":
                enabled[key] = mode=="yes"
        value = dict(prompts=prompts, enabled=enabled)
        planner = form.get("planner",current["own"].get("planner","inherit"))
        for key, allowed in (("autonomy",("manual","yolo")), ("followups",("0","1","2","3")),
                             ("sources",("receipt","receipt_git"))):
            setting = str(form.get(key,current["own"].get(key,"inherit")))
            need(setting == "inherit" or setting in allowed, "Opción de supervisión desconocida.")
            if setting != "inherit":
                value[key] = int(setting) if key == "followups" else setting
        if planner != "inherit":
            value["planner"] = planner
        if name != "inherit":
            value["template"] = name
        key = "goal-phases:"+("project:"+project if project else "global")
        c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, enc(value)))


def freeze(db, project, form, auth):
    policy = settings(db, project)
    name = form.get("workflow", "free")
    if name == "inherit":
        name = policy["template"]
    if name == "free":
        need(not any(form.get(k,"").strip() for k in ("required_scenarios","product_source","package_path","destination_test","download_reference")),
             "El plan libre no incorpora estos campos de prueba. Elige una plantilla y una carpeta permitida.")
        return
    need(name in TEMPLATES, "Plantilla desconocida.")
    paths = auth["allowed_paths"]
    local = (len(paths)==1 and auth.get("new_checkout") and not auth.get("destination")
             and not auth.get("owner") and not auth.get("channel"))
    need(name != "app" or local,
         "Una aplicación local requiere una carpeta local autorizada y entrega sin integración.")
    root = paths[0] if local else ""
    if local:
        auth["delivery_only"] = True
    record = dict(name=name, stages=[dict(id=k,title=PHASES[k][0],prompt=policy["prompts"][k])
                                     for k in TEMPLATES[name][1] if policy["enabled"].get(k,True)], root=root)
    if local and not form.get("package_path","").strip():
        source = path(form.get("product_source","").strip() or root + "/src")
        need(source.startswith(root + "/") and not (source == root+"/qa" or source.startswith(root+"/qa/")),
             "Separa la carpeta de producto de la carpeta de evidencias qa.")
        need(not form.get("download_reference","").strip(), "La comprobación de bytes de descarga requiere el recorrido de paquete.")
        record.update(source=source, destination_test=line(form["destination_test"],450) if form.get("destination_test","").strip() else "")
        if form.get("required_scenarios","").strip():
            record["required_scenarios"] = scenarios([v for v in form["required_scenarios"].splitlines() if v.strip()])
    elif name == "app":
        package = path(form.get("package_path",""))
        need(package.startswith(root+"/") and package.lower().endswith(".zip"), "Indica el ZIP dentro de la carpeta elegida.")
        record["scenario_version"] = 1
        required = form.get("required_scenarios", "").splitlines()
        if any(v.strip() for v in required):
            record["required_scenarios"] = scenarios([v for v in required if v.strip()])
        record["package"] = package
        record["destination_test"] = line(form["destination_test"],450) if form.get("destination_test","").strip() else ""
        fingerprint = form.get("download_reference","").strip()
        if fingerprint:
            import re
            need(re.fullmatch("[0-9a-f]{64}",fingerprint), "La referencia requiere 64 caracteres SHA-256.")
            record["download_reference"] = fingerprint
    auth["workflow"] = record


def case(value):
    need(isinstance(value,dict) and set(value)==set(FIELDS), "Falta entrada, acción, resultado o referencia.")
    return {k:line(value[k],1000) for k in FIELDS}


def scenarios(values, minimum=1):
    need(isinstance(values, list) and minimum <= len(values) <= 8,
         f"Indica entre {minimum} y 8 recorridos distintos para el ZIP.")
    checks = [line(value, 500) for value in values]
    need(len({" ".join(x.split()).casefold() for x in checks}) == len(checks),
         "Hay recorridos duplicados.")
    return checks


def compile_plan(output, workflow, sources=()):
    rows = output.get("phases") if isinstance(output,dict) else None
    ids = [s["id"] for s in workflow["stages"]]
    need(isinstance(rows,list) and [r.get("phase") if isinstance(r,dict) else None for r in rows]==ids,
         "Devuelve exactamente las fases solicitadas, en su orden.")
    plan = []
    for stage, row in zip(workflow["stages"],rows):
        check = case({k:row.get(k) for k in FIELDS})
        task = dict(id=stage["id"], title=line(row.get("title"),450), instructions=line(row.get("work"),3500),
                    case=check, after=[plan[-1]["id"]] if plan else [], criteria=[])
        if stage["id"] == "deliver" and workflow.get("scenario_version") == 1:
            rows_to_test = output.get("scenarios")
            need(isinstance(rows_to_test, list) and 2 <= len(rows_to_test) <= 8,
                 "Propón entre dos y ocho recorridos vinculados al encargo.")
            proposed = []
            for entry in rows_to_test:
                need(isinstance(entry, dict), "Cada recorrido debe citar una condición del encargo.")
                quote = line(entry.get("source"), 220)
                need(len(quote) >= 6 and any(quote in source for source in sources),
                     "Cita literalmente una condición de la meta o del alcance.")
                proposed.append(quote+" → "+line(entry.get("check"), 270))
            proposed = scenarios(proposed, 2)
            approved_inputs = workflow.get("required_scenarios", [])
            checks = {text.casefold(): text for text in approved_inputs}
            for text in proposed:
                checks.setdefault(text.casefold(), text)
            task["scenarios"] = list(checks.values())[:8]
        if stage["id"] == "deliver" and workflow.get("source"):
            from .goal_checkout import contracts
            task["checks"] = contracts(output.get("checks"))
            for c in task["checks"]:
                need(any(c["reference"] in s for s in (*sources, *workflow.get("required_scenarios", []))),
                     "Cita literalmente en reference una frase de la meta o de los recorridos solicitados.")
        task["criteria"] = rules(workflow,task)
        plan.append(task)
    return plan


def rules(workflow, task):
    stage = task["id"]
    if not workflow["root"]:
        return [dict(kind="receipt", label="Evidencia atribuida del resultado: "+task["case"]["expected"])]
    rule = dict(kind="artifact_test", path=f"{workflow['root']}/qa/{stage}.json",
                text="phase_observation", label="Contrastar el registro de la fase con la prueba aprobada")
    result = [rule]
    if (stage=="deliver" or stage.startswith("F")) and workflow.get("package"):
        result.append(dict(kind="artifact_test",path=workflow["package"],text="zip_package",label="Comprobar el ZIP entregado"))
    return result


def check_plan(plan, workflow):
    if not workflow:
        need(not any("case" in t or "scenarios" in t or "checks" in t for t in plan), "Este objetivo utiliza el plan libre.")
        return
    ids = [s["id"] for s in workflow["stages"]]
    need([t["id"] for t in plan[:len(ids)]]==ids, "El plan debe cubrir todas las fases aprobadas.")
    for task in plan:
        if workflow.get("source") and (task["id"] == "deliver" or task["id"].startswith("F")):
            from .goal_checkout import contracts
            approved = contracts(task.get("checks"))
            need(all(s in {check["reference"] for check in approved} for s in workflow.get("required_scenarios", [])),
                 "Cada recorrido imprescindible debe tener su propia prueba con su referencia original.")
        else:
            need("checks" not in task, "Las pruebas del objetivo corresponden a su entrega local.")
        if "scenarios" in task:
            need(workflow.get("package") and (task["id"] == "deliver" or task["id"].startswith("F")),
                 "Los recorridos requieren una entrega de paquete.")
        if workflow.get("scenario_version") and task["id"] == "deliver":
            current = scenarios(task.get("scenarios"), 2)
            need(all(s in current for s in workflow.get("required_scenarios", [])),
                 "Conserva los recorridos exigidos en el objetivo.")
    for i,t in enumerate(plan[:len(ids)]):
        need("case" in t and t["after"]==ids[max(0,i-1):i] and t["criteria"]==rules(workflow,t),
             "Conserva la prueba, las dependencias y los archivos de cada fase.")
    if workflow.get("source"):
        final = plan[len(ids)-1]
        need(all(t.get("checks") == final["checks"] for t in plan[len(ids):]), "Conserva las pruebas aprobadas para la corrección.")
    earlier = set(plan[len(ids)-1].get("scenarios", []))
    for t in plan[len(ids):]:
        current = set(t.get("scenarios", []))
        need(earlier <= current, "Conserva los recorridos aprobados del paquete anterior.")
        earlier = current
        need(t["id"].startswith("F") and "case" in t and t["criteria"]==rules(workflow,t),
             "La corrección conserva la prueba del paquete.")


def evidence_instructions(workflow, task, goal):
    stage = task["id"]
    phases = {s["id"]:s["prompt"] for s in workflow["stages"]}
    if stage.startswith("F"):
        phases[stage] = phases["deliver"]
    if not workflow["root"]:
        return ("\n"+phases[stage]+"\nPrueba acordada: "+enc(task["case"])+
                "\nAporta evidencia atribuible desde tu entorno: entrada, acción, resultado y comparación con la referencia.")
    result = ("\nFase: "+phases[stage]+"\nPrueba acordada: "+enc(task["case"])+
              "\nGuarda "+rules(workflow,task)[0]["path"]+
              " con JSON: goal="+goal+", phase="+stage+", case_sha256="+digest(task["case"])+
              ", status=passed|failed|unavailable, observed (resultado concreto), evidence (ruta relativa "
              "a la raíz del checkout de un archivo de prueba no vacío dentro de tu carpeta, distinto del informe). "
              "Conserva la evidencia real. Si falla una prueba, corrige el producto y vuelve a probarlo dentro de tu turno. "
              "Si sigue fallando, conserva el resultado real.")
    if workflow.get("package") and (stage in ("use","deliver") or stage.startswith("F")):
        result += (" Prueba desde una extracción nueva de "+workflow["package"]+
                   " usando el navegador real. Registra package_sha256 (del ZIP), browser (nombre), "
                   "y el evento de usuario realmente observado. Nunca declares recepción de un archivo mirando la carpeta del servidor.")
        if workflow.get("download_reference"):
            result += (" El evento exigido es una descarga del navegador: event=download y download_path=ruta del archivo "
                       "guardado DESDE el navegador dentro de la carpeta aprobada. El archivo evidence del informe debe ser el JSON del "
                       "evento real de Playwright con event=download, download_count=1, bytes, sha256 y browser. "
                       "Puedes usar scripts/check_browser_download.cjs de la instalación AIO en el entorno de prueba, "
                       "o registrar esos campos desde Playwright. AIO comparará los bytes recibidos con la referencia aprobada.")
    if workflow.get("source"):
        result += " El producto utilizable y sus dependencias propias deben quedar en " + workflow["source"] + ". Guarda bancos, informes y cachés fuera de esa carpeta."
    if task.get("checks"):
        result += (" Prueba el producto completo de esa carpeta. Antes de la prueba, para obtener source_sha256 utiliza el Python de AIO: "
                   "desde el checkout usa el wrapper python.sh de AIO con los argumentos -m orchestrator.goal_checkout --checkout \"$PWD\" "
                   + workflow["source"] + ". Guarda la huella en el informe de fase. "
                   "AIO relee los archivos de las pruebas file_json y file_quote. Para cada browser_text o api_value guarda "
                   "en "+workflow["root"]+"/qa/"+stage+"-<huella de prueba>.json el resultado realmente medido: "
                   "goal, phase, source_sha256, check (huella de prueba), input, action, target, "
                   "source_type=real|controlled y actual con el valor observado. "
                   "Para browser_text usa scripts/check_browser_download.cjs de AIO con mode=goal, url local, steps y observation con esos campos salvo actual. El lector toma actual del selector visible; para api_value usa una petición real a la aplicación en tu entorno. Pruebas aprobadas: "
                   +enc({digest(c):c for c in task["checks"]}))
    if task.get("scenarios"):
        result += (" Recorridos aprobados: "+enc({digest(s):s for s in task["scenarios"]})+
                   ". En el JSON de fase incluye scenarios: objeto con esas huellas exactas como claves. "
                   "Cada valor es la ruta relativa a un JSON distinto de evidencia de navegador. "
                   "En cada JSON guarda goal, phase, scenario_sha256, package_sha256, browser "
                   "(los mismos del informe), status=passed|failed|unavailable y observed "
                   "(entrada, acción y resultado visible reales). Identifica si la fuente es controlada o real. "
                   "Guarda source_type=controlled|real y checks: 1–16 comparaciones de navegador, cada una con "
                   "kind=text|count|visible|checked|downloads, target (control observado), expected y actual. "
                   "Incluye al menos una comparación de contenido, cantidad o estado visible. Puedes usar "
                   "scripts/check_browser_download.cjs con mode=observe y pasos assert que indican kind, selector y expected. "
                   "No reutilices pruebas de otro paquete ni informes genéricos.")
    return result


def check_measurements(trace, description):
    measurements = trace.get("checks")
    need(isinstance(measurements, list) and 1 <= len(measurements) <= 16,
         "Faltan las mediciones del navegador: "+description)
    kinds = set()
    for measurement in measurements:
        need(isinstance(measurement, dict), "Medición no válida: "+description)
        kind = measurement.get("kind")
        line(measurement.get("target"), 300)
        expected_value = measurement.get("expected")
        actual_value = measurement.get("actual")
        if kind in ("visible", "checked"):
            valid = type(expected_value) is bool
        elif kind in ("count", "downloads"):
            valid = type(expected_value) is int and expected_value >= 0
        elif kind == "text":
            line(expected_value, 600)
            valid = True
        else:
            valid = False
        need(valid and type(expected_value) is type(actual_value) and expected_value == actual_value,
             "Una medición difiere de lo esperado: "+description)
        kinds.add(kind)
    need(kinds - {"downloads"}, "Falta comprobar un control o contenido visible: "+description)


def observe(repo, auth, task, criterion, goal, *, attempt=None):
    import hashlib
    from .goal_checks import snapshot, strict_json, within, ZIP_LIMIT, LIMIT
    workflow = auth.get("workflow", {})
    report_path = criterion["path"]
    result = dict(status="contradicted", source=report_path)
    def load(rel, cap):
        need(isinstance(rel,str) and rel.startswith(workflow["root"]+"/")
             and within(path(rel),auth.get("allowed_paths",[])), "Fuera de la carpeta autorizada.")
        return snapshot(repo,rel,limit=cap)
    try:
        need(repo and str(repo)==auth.get("new_checkout") and not auth.get("destination"), "Sin checkout verificable.")
        raw = load(report_path, LIMIT)
        record = strict_json(raw)
        need(isinstance(record,dict) and record.get("goal")==goal and record.get("phase")==task["id"]
             and record.get("case_sha256")==digest(task["case"]), "Informe de otra fase, objetivo o prueba.")
        observation = line(record.get("observed"), 1400)
        status = record.get("status")
        if status in ("failed","unavailable"):
            return dict(result, status="unknown" if status=="unavailable" else "contradicted", observed=observation, intervention=status=="unavailable")
        need(status=="passed" and record.get("evidence")!=report_path, "Falta el resultado o se cita el propio informe.")
        evidence = load(record.get("evidence"), 4*1024*1024)
        need(evidence.strip(), "La evidencia de la prueba está vacía.")
        result.update(evidence_sha256=hashlib.sha256(evidence).hexdigest(), sha256=hashlib.sha256(raw).hexdigest())
        if workflow.get("package") and (task["id"] in ("use","deliver") or task["id"].startswith("F")):
            package_hash = hashlib.sha256(load(workflow["package"],ZIP_LIMIT)).hexdigest()
            need(record.get("package_sha256")==package_hash, "La prueba corresponde a otro ZIP.")
            line(record.get("browser"),120)
            line(record.get("event"),120)
            result["package_sha256"] = package_hash
            if task.get("scenarios"):
                expected = {digest(s):s for s in task["scenarios"]}
                traces = record.get("scenarios")
                need(isinstance(traces, dict), "Falta la evidencia por recorrido: "+" · ".join(expected.values()))
                missing = [description for key,description in expected.items() if key not in traces]
                need(not missing, "Falta probar: "+" · ".join(missing))
                need(set(traces) == set(expected), "Se citó un recorrido ajeno a la entrega.")
                summaries = []
                occupied = {report_path, record["evidence"], workflow["package"], record.get("download_path")}
                for key, description in expected.items():
                    rel = traces[key]
                    need(isinstance(rel, str) and rel not in occupied, "Cada recorrido necesita evidencia propia.")
                    occupied.add(rel)
                    raw_trace = load(rel, LIMIT)
                    trace = strict_json(raw_trace)
                    need(isinstance(trace,dict) and trace.get("goal") == goal and trace.get("phase") == task["id"]
                         and trace.get("scenario_sha256") == key and trace.get("package_sha256") == package_hash
                         and trace.get("browser") == record["browser"], "Evidencia ajena al recorrido o al ZIP: "+description)
                    detail = line(trace.get("observed"), 1200)
                    if trace.get("status") == "unavailable":
                        return dict(result, status="unknown", intervention=True, observed=description+" · "+detail)
                    need(trace.get("status") == "passed", "Recorrido sin superar: "+description+" · "+detail)
                    need(trace.get("source_type") in ("controlled", "real"), "Indica el origen del banco: "+description)
                    check_measurements(trace, description)
                    summaries.append(dict(scenario=description, observed=detail, source=rel, source_type=trace["source_type"],
                                          sha256=hashlib.sha256(raw_trace).hexdigest()))
                result["scenarios"] = summaries
            if workflow.get("download_reference"):
                need(record.get("event")=="download" and record.get("download_path") not in
                     (workflow["package"],report_path,record["evidence"]), "Falta la descarga del navegador.")
                downloaded = load(record.get("download_path"),64*1024*1024)
                received_hash = hashlib.sha256(downloaded).hexdigest()
                trace = strict_json(evidence)
                need(isinstance(trace,dict) and trace.get("event")=="download" and trace.get("browser")==record["browser"]
                     and type(trace.get("download_count")) is int and trace["download_count"]==1
                     and trace.get("bytes")==len(downloaded) and trace.get("sha256")==received_hash,
                     "El evento de descarga debe acreditar un único archivo y coincidir con los bytes guardados.")
                need(received_hash==workflow["download_reference"],
                     "El archivo recibido difiere de la referencia de descarga aprobada.")
        if workflow.get("source") and task.get("checks"):
            from .goal_checkout import compare
            need(attempt is not None and type(record.get("attempt")) is int and record["attempt"] == attempt, "Informe de un intento distinto.")
            result.update(compare(repo, workflow, task, goal, record))
        return dict(result,status="met",observed="El ejecutor informó: "+observation+" · AIO cotejó los archivos.")
    except FileNotFoundError:
        return dict(result,observed="Falta el informe o un archivo citado de la prueba.")
    except (OSError,RuntimeError):
        return dict(result,status="unknown",observed="No se pudo releer la evidencia.")
    except (ValueError,TypeError,RecursionError) as e:
        from .goals import GoalError
        return dict(result,observed=str(e) if isinstance(e,GoalError) else "Informe de prueba ilegible o fuera de los límites.")
