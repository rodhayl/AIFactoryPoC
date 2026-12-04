"""Authenticated goal UI. No read endpoint dispatches or acknowledges anything."""

import hashlib, json, secrets
from starlette.concurrency import run_in_threadpool
from starlette.responses import PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route
from .goals import GoalError, need, enc, digest, branch, path, goal_description
from .goal_git import identity
from .goal_runtime import Runtime

LABELS = {
    "planning": "Preparando plan",
    "planning_call": "Preparando plan",
    "plan_error": "No se ha podido preparar el plan",
    "draft": "Revisa el plan",
    "active": "En curso",
    "functional": "Paquete disponible · pendiente de prueba funcional",
    "complete": "Finalizado",
    "ready_review": "Listo para revisión",
    "await_accept": "Integrado · pendiente de tu aceptación",
    "accepted": "Aceptado",
    "waiting": "En cola",
    "running": "Trabajando",
    "checking": "Comprobando evidencia",
    "stalled": "Necesita atención",
    "followup": "Solicitando lo que falta",
    "verified": "Criterios comprobados",
    "not_required": "Sin integración necesaria",
    "pending": "Aviso pendiente",
    "published": "Publicado · pendiente de recepción",
    "received": "Recibido por el integrador",
    "integrated": "Integrado y comprobado",
}


def routes(rt, render, checked_form, dispatcher, secret):
    from . import model_questions as questions
    from . import goal_phases as phases
    from . import goal_cycles as cycles
    from .plan_critique import reading
    G, db = rt.goals, rt.db

    def choices():
        return {digest(b): b for b in rt.bindings()}

    def projects():
        return set(rt.cfg.projects) | {
            p for m in rt.remotes.list_machines() for p in m["projects"]
        }

    def visible(g):
        q=G.get(g)
        items=[dict(x) for x in db.rows(
            "SELECT i.*,j.status AS job_status,j.status_detail AS queue_detail FROM goal_items i LEFT JOIN jobs j ON j.id=i.job "
            "WHERE i.goal=? ORDER BY i.name",(g,))]
        delivery=[dict(x) for x in db.rows("SELECT * FROM goal_deliveries WHERE goal=? ORDER BY id",(g,))]
        latest_check=db.one("SELECT max(e.id) FROM goal_attempts a JOIN events e ON e.job_id=a.job "
                            "WHERE a.goal=? AND (e.kind GLOB 'goal_check_[0-9]*' OR e.kind='goal_cycle_test')",(g,))[0]
        trial_count = db.one("SELECT count(*) FROM goal_package_trials WHERE goal=?", (g,))[0]
        advice = db.one("SELECT max(e.id) FROM goal_attempts a JOIN events e ON e.job_id=a.job "
                        "WHERE a.goal=? AND e.kind GLOB 'goal_advice_*' AND e.message<>''",(g,))[0] if json.loads(q["authority"]).get("idle_advice") else None
        question_marks = db.rows("SELECT value FROM settings WHERE key>=? AND key<? ORDER BY key",
                                 ("model-question-used:goal:"+g+":","model-question-used:goal:"+g+":~")) if "model_questions" in json.loads(q["authority"]) else []
        auth = json.loads(q["authority"])
        profile = getattr(rt.cfg, "goal_cycle_tests", {}).get(q["project"])
        preview = {}
        if q["state"] == "draft":
            try:
                candidate = cycles.eligibility(rt, q, json.loads(q["plan"]))
                preview = dict(writer=candidate["writer"], profile=profile,
                               shared=rt.remotes.local_runtime(q["machine"]).config.shared_resources)
            except (ValueError, OSError) as exc:
                preview = dict(reason=str(exc))
            preview["per_card"] = cycles.card_limit(auth)
            preview["total"] = min(cycles.MAX_CORRECTIONS, preview["per_card"] * len(json.loads(q["plan"])))
        cycle_view = cycles.view(rt, q)
        stamp=digest([[r[0] for r in question_marks],reading(db,q),trial_count,latest_check,preview,cycle_view,advice,q["revision"],q["state"],q["paused"],q["note"],q["session"],
                      [[i[k] for k in ("name","state","attempt","note","result","job","job_status","queue_detail")] for i in items],
                      [[d["id"],d["state"]] for d in delivery],
                      [v["token"] for v in rt.new_acp.permissions.visible(g)]])
        return q,items,delivery,stamp,preview,cycle_view

    def package_bytes(gid, item, n, login):
        from .goal_checks import ZIP_LIMIT, snapshot, within
        q = G.get(gid)
        need(q["created_by"] == login, "Entrega no disponible.")
        auth = json.loads(q["authority"])
        card = next((t for t in json.loads(q["plan"]) if t["id"] == item), None)
        need(card, "Entrega no disponible.")
        rule = card["criteria"][n]
        row = db.one("SELECT result,job FROM goal_items WHERE goal=? AND name=? AND state='verified'",
                     (q["id"],card["id"]))
        proof = json.loads(row["result"])[str(n)] if row else {}
        rel = rule.get("path", "")
        need(rule["kind"] == "artifact_test" and rule["text"] == "zip_package"
             and auth.get("new_checkout") and not auth["destination"]
             and within(rel, auth["allowed_paths"]) and proof.get("status") == "met"
             and proof.get("criterion") == digest(rule) and proof.get("source") == rel
             and proof.get("job") == row["job"], "Entrega no disponible.")
        raw = snapshot(rt.repo(q), rel, limit=ZIP_LIMIT)
        need(hashlib.sha256(raw).hexdigest() == proof["sha256"], "El paquete cambió después de la comprobación.")
        need(not db.one("SELECT 1 FROM goal_package_trials WHERE goal=? AND path=? AND sha256=? AND outcome='failed'",
                        (gid,rel,proof["sha256"])), "Esta versión falló su prueba funcional.")
        return raw

    async def download(req):
        try:
            raw = await run_in_threadpool(package_bytes,req.path_params["gid"],req.path_params["item"],req.path_params["index"],req.state.login)
        except (ValueError, OSError, StopIteration, IndexError, KeyError):
            return PlainTextResponse("No se encuentra el paquete verificado de esta tarjeta.", 404)
        return Response(raw, media_type="application/zip",headers={
            "Content-Disposition":'attachment; filename="entrega.zip"', "Cache-Control":"private, no-store",
            "X-Content-Type-Options":"nosniff"})

    async def download_html(req):
        def verified():
            from .goal_checkout import requested_html, standalone_bytes
            from .goal_checks import within
            q = G.get(req.path_params["gid"])
            need(q["created_by"] == req.state.login, "Entrega no disponible.")
            auth = json.loads(q["authority"])
            name = requested_html(q)
            delivery = next((p for p in G.packages(q) if p.get("checkout") and
                             p["sha"]==req.path_params["sha"] and p["outcome"]!="failed"),None)
            need(name and delivery and within(delivery["path"],auth["allowed_paths"]),
                 "Entrega no disponible.")
            return name, standalone_bytes(rt.repo(q),delivery,name)
        try:
            name, raw = await run_in_threadpool(verified)
        except (ValueError,OSError,KeyError):
            return PlainTextResponse("HTML individual no disponible para esta versión.",404)
        return Response(raw,media_type="application/octet-stream",headers={
            "Content-Disposition":f'attachment; filename="{name}"', "Cache-Control":"private, no-store",
            "X-Content-Type-Options":"nosniff"})

    async def revision(req):
        try:
            _,_,_,current,_,_=await run_in_threadpool(visible,req.path_params["gid"])
        except (ValueError,KeyError):
            return Response(status_code=404)
        tag='"'+current+'"'
        return Response(status_code=304 if req.headers.get("if-none-match")==tag else 204,
                        headers={"ETag":tag,"Cache-Control":"private, no-store"})

    async def page(req):
        pp = req.path_params
        g = pp.get("gid")
        p = pp.get("pid")

        def data():
            if req.url.path == "/settings/supervision" or (p and req.url.path.endswith("/supervision/phases")):
                need(not p or p in projects(), "Proyecto no encontrado.")
                return dict(mode="phases", project=p, question_policy=questions.policy(db,p), stages=questions.STAGES,
                            uses=questions.usages(db,"project:"+p) if p else {}, project_ids=sorted(projects()),
                            fingerprint=questions.fingerprint, saved=req.query_params.get("saved"), policy=phases.settings(db,p), planners=[v for v in rt.options() if v["provider"]=="openrouter"], templates=phases.TEMPLATES, phases=phases.PHASES)
            if p and req.url.path.endswith("/supervision"):
                from .task_supervision import policy
                need(p in projects(), "Proyecto no encontrado.")
                return dict(mode="supervision", project=p, setting=policy(db,p))
            if p:
                need(p in projects(), "Proyecto no encontrado.")
                return dict(
                    mode="policy",
                    policy=G.policy(p),
                    channel=rt.cfg.goal_channels.get(p),
                )
            if g:
                q, rows, deliveries, stamp, preview, cycle_view = visible(g)
                its = {v["name"]: v for v in rows}
                for row in db.rows("SELECT a.name,j.id,j.status,j.instructions,EXISTS(SELECT 1 FROM events e WHERE e.job_id=j.id AND e.kind='goal_excluded_commit') AS excluded_commit FROM goal_attempts a JOIN jobs j ON j.id=a.job WHERE a.goal=? ORDER BY j.created_at,j.id", (g,)):
                    attempt = dict(row)
                    checks = []
                    from .goal_checks import historical_observation
                    item = its[row["name"]]
                    proofs = json.loads(item["result"] or "{}") if item["job"]==row["id"] else {}
                    attempt["incomplete_checks"] = 0
                    for event in db.rows("SELECT kind,message,at FROM events WHERE job_id=? AND kind GLOB 'goal_check_[0-9]*' ORDER BY id", (row['id'],)):
                        suffix = event["kind"].removeprefix("goal_check_")
                        observed = (historical_observation(event["message"], row["id"], int(suffix), proofs.get(suffix))
                                    if suffix.isdecimal() else None)
                        if observed is None:
                            attempt["incomplete_checks"] += 1
                            continue
                        checks.append(dict(observed, at=event["at"]))
                    attempt["checks"] = checks
                    it = its[row["name"]]
                    it.setdefault("attempt_history", []).append(attempt)
                    if it['job'] == row['id']:
                        it["observations"] = {check["index"]:check for check in checks}
                from .goal_recovery import diagnosis, can_resume, can_request_review
                from .task_supervision import next_actor
                pending = {p["job"] for p in rt.new_acp.permissions.visible(g)}
                definitions={a["id"]:a for a in json.loads(q["plan"])}
                for it in its.values():
                    it["may_check_earlier"]=bool(req.state.login==q["created_by"] and rt.earlier_answer(q,it,definitions[it["name"]]))
                    from .goal_advice import retained
                    it["local_advice"] = retained(db,q,definitions[it["name"]])
                    it["next_actor"] = next_actor(it, q["paused"], it["job"] in pending)
                    if json.loads(q["authority"]).get("cycle") and it["state"] == "running":
                        if it["job_status"] == "queued" and it["queue_detail"]:
                            it["next_actor"] = it["queue_detail"]
                        elif it["job_status"] == "succeeded":
                            it["next_actor"] = "AIO comprueba la evidencia del mismo intento."
                    it["proof_rows"] = [(int(idx), value) for idx,value in json.loads(it["result"] or "{}").items()
                                        if idx.isdecimal() and isinstance(value,dict)]
                    it["may_retry_setup"]=req.state.login==q["created_by"] and rt.new_acp.retryable_setup(q,it)
                    it["may_resume"]=not json.loads(q["authority"]).get("cycle") and it["state"]=="stalled" and can_resume(diagnosis(db,q,it))
                    it["may_request"]=it["state"]=="stalled" and req.state.login==q["created_by"] and can_request_review(rt,q,it)
                from .goal_checkout import has_single_html, requested_html
                packages=G.packages(q)
                html_name = requested_html(q) if req.state.login==q["created_by"] else None
                for delivery in packages:
                    if delivery.get("checkout") and html_name and delivery["outcome"]!="failed":
                        try:
                            if has_single_html(rt.repo(q),delivery["path"],html_name):
                                delivery["html_product"] = html_name
                        except (GoalError,OSError):
                            pass  # A missing executor binding leaves the retained ticket readable.
                if req.query_params.get("check_source") == "1":
                    from .goal_checkout import current_version
                    for delivery in packages:
                        if delivery.get("checkout"):
                            delivery["current"] = current_version(rt.repo(q), delivery)
                if q["state"] in ("complete","await_accept") and G.needs_package_trial(q):
                    q=dict(q,state="functional")
                critique = reading(db,q)
                if critique and not rt.reviewer.allow_calls:
                    critique = dict(state="unavailable", findings=[])
                return dict(
                    can_repair_checks=req.state.login==q["created_by"] and rt.can_resume_check_repair(q),
                    critique=critique, question_stages=questions.STAGES,
                    prompt_uses=questions.usages(db,"goal:"+g), fingerprint=questions.fingerprint,
                    packages=packages,downloadable={(p["item"],p["index"]) for p in packages if p["outcome"]!="failed" and not p.get("checkout")}, trials=db.rows("SELECT path,sha256,outcome,observed,actor FROM goal_package_trials WHERE goal=? ORDER BY at",(g,)),mode="detail",
                    pending_permissions=(rt.new_acp.permissions.visible(g) if req.state.login==q["created_by"] else []),
                    goal_stamp=stamp,
                    approval_issues=G.approval_issues(json.loads(q["plan"]),json.loads(q["authority"])) if q["state"]=="draft" else [],
                    goal_watching=q["state"] in ("draft","planning","planning_call","active","functional") or bool(critique and critique["state"] in ("busy","pending","working","checking","challenge")),
                    q=q,
                    cycle_preview=preview, cycle_profile=preview.get("profile"), cycle_writer=preview.get("writer"),
                    cycle_shared=preview.get("shared", ()),
                    cycle_view=cycle_view, cycle_digest=digest,
                    first_use_intervention=rt.new_acp.blocked(q) if json.loads(q["authority"]).get("new_checkout") else "",
                    plan_usage=(rt.reviewer.limits.plan_usage(q["id"]) if
                                any(k in json.loads(q["authority"]) for k in ("external_planner","previous_planner")) else {}),
                    auth=json.loads(q["authority"]),
                    plan=json.loads(q["plan"]),
                    items=its,
                    done=sum(v["state"] == "verified" for v in its.values()),
                    delivery=deliveries,
                )
            if req.url.path == "/goals/new":
                repair_id = req.query_params.get("repair")
                original = G.get(repair_id) if repair_id else None
                if original:
                    need(original["state"]=="plan_error" and original["created_by"]==req.state.login and not G.items(repair_id),
                         "Sólo puedes revisar tu objetivo antes de la primera ejecución.")
                return dict(
                    original=original, original_auth=json.loads(original["authority"]) if original else {},
                    mode="new", templates=phases.TEMPLATES,
                    options=choices(),
                    single=req.query_params.get("single") == "1",
                    profiles=rt.options(),
                    key=secrets.token_urlsafe(20),
                )
            return dict(
                mode="index", goals=db.rows("SELECT * FROM goals ORDER BY created DESC")
            )

        try:
            return render(
                req, "goals.html", **(await run_in_threadpool(data)), labels=LABELS
            )
        except (ValueError, KeyError) as e:
            return render(req, "error.html", status_code=400, errors=[str(e)])

    async def post(req):
        f = await checked_form(req)
        if f is None:
            return PlainTextResponse("CSRF no válido", 403)
        by = req.state.login

        def apply():
            pp = req.path_params
            p = pp.get("pid")
            g = pp.get("gid")
            verb = pp.get("action")
            if req.url.path == "/settings/supervision" or (p and req.url.path.endswith("/supervision/phases")):
                need(by in rt.cfg.allowed_logins and (not p or p in projects()), "Configuración no autorizada.")
                if "question_role" in f:
                    questions.save(db,p,f)
                    return req.url.path+"?saved="+f["question_role"]+"#question-"+f["question_role"]
                if f.get("planner") not in (None,"local","inherit"):
                    need(f["planner"] == phases.settings(db,p)["own"].get("planner") or any(pr["provider"]=="openrouter" and pr["id"]==f["planner"] for pr in rt.options()),
                         "Selecciona un perfil activo de OpenRouter.")
                phases.configure(db,p,f)
                return req.url.path
            if pp.get("jid"):
                from .task_supervision import watch_existing
                gid = watch_existing(rt, pp["jid"], f.get("project"), pp["mid"], by)
                return "/goals/" + gid
            if p and req.url.path.endswith("/supervision"):
                from .task_supervision import configure
                need(p in projects() and f.get("mode") in ("project","manual"), "Selección no válida.")
                configure(rt, p, f["mode"] == "project", int(f["revision"]))
                return "/projects/" + p + "/supervision"
            if p:
                need(p in projects(), "Proyecto no encontrado.")
                ch = f.get("channel", "")
                if ch == "git":
                    need(
                        p in rt.cfg.goal_channels
                        and rt.cfg.goal_channels[p]["recipient"] == f.get("owner"),
                        "Canal privado no configurado para este responsable.",
                    )
                if ch == "manual":
                    need(
                        f.get("owner") == by,
                        "Para gestión manual debe coincidir la identidad del operador.",
                    )
                G.configure(
                    p, f.get("owner", ""), f.get("destination", ""), ch, f["revision"]
                )
                return "/projects/" + p + "/integration"
            if not g:
                objective = goal_description(f.get("objective"), "objective")
                scope = goal_description(f.get("scope"), "scope")
                b = choices().get(f.get("binding"))
                pr = next(
                    (v for v in rt.options() if str(v["id"]) == f.get("profile")), None
                )
                need(
                    b and pr and rt.reviewer.allow_calls,
                    "Selecciona un perfil y un ejecutor habilitados.",
                )
                pol = G.policy(b["project"])
                dest = f.get("destination", "").strip()
                if dest:
                    branch(dest)
                need(
                    not dest or not pol["destination"] or dest == pol["destination"],
                    "El destino no coincide con el configurado para el proyecto.",
                )
                need(
                    not dest or pol["owner"] and pol["channel"],
                    "Configura el responsable y su canal para integrar en una rama.",
                )
                repo = rt.repo(b)
                work = identity(repo)[1] if repo else ""
                if dest:
                    need(
                        repo and branch(work) != dest,
                        "El ejecutor debe usar una rama de trabajo diferente del destino.",
                    )
                auth = {k: pol[k] for k in ("owner", "channel")}
                auth.update(
                    verification_version=1,
                    destination=dest,
                    allowed_paths=[
                        path(v.strip().removesuffix("/"))
                        for v in f.get("allowed_paths", "").splitlines()
                        if v.strip()
                    ],
                    work_branch=work,
                    human=f.get("human") == "1",
                    model=pr["model"],
                    provider=pr["provider"],
                    binding=digest(b),
                )
                auth["model_questions"] = questions.freeze(db,b["project"])
                if not dest and pol["destination"]:
                    auth.update(owner="", channel="", delivery_only=True)
                declared_dirs = [path(v.strip()[:-1]) for v in f.get("allowed_paths", "").splitlines()
                                 if v.strip().endswith("/")]
                if declared_dirs:
                    auth["allowed_directories"] = declared_dirs
                auth.update({k: b[k] for k in ("new_checkout", "new_launcher") if k in b})
                single = f.get("single") == "1"
                if not single:
                    phases.freeze(db,b["project"],f,auth)
                if single:
                    from .task_supervision import criterion
                    from .ticket_preparation import _local_profile
                    need(_local_profile(pr) and not dest and not auth["allowed_paths"],
                         "Una tarea sencilla usa Gemma local sin integración Git.")
                    labels = [s.strip() for s in f.get("criteria","").splitlines() if s.strip()]
                    need(0 < len(labels) <= 100, "Indica los criterios del encargo.")
                    plan = [dict(id="T1",title=objective,instructions=scope,
                                 criteria=[criterion(s) for s in labels],after=[])]
                    auth.update(max_followups=1, single_plan=digest(plan), owner="", channel="")
                if not single:
                    repair_id = f.get("repair_id")
                    if repair_id:
                        prior = G.get(repair_id)
                        need(prior["created_by"]==by and prior["state"]=="plan_error" and not G.items(repair_id)
                             and prior["revision"]==int(f.get("repair_revision",0))
                             and (prior["project"],prior["agent"],prior["machine"],prior["objective"],prior["scope"])
                             ==(b["project"],b["agent"],b["machine"],objective,scope)
                             and json.loads(prior["authority"]).get("binding")==digest(b),
                             "La configuración ya cambió o el objetivo tiene otra identidad.")
                        auth["replaces_plan_revision"] = [repair_id,prior["revision"]]
                    policy = phases.settings(db,b["project"])
                    mode = f.get("autonomy","inherit" if f.get("preview_selection") else "manual")
                    mode = policy["autonomy"] if mode == "inherit" else mode
                    need(mode in ("manual","yolo"), "Modo de ejecución desconocido.")
                    if mode == "yolo" or f.get("preview_selection"):
                        auth.update(autonomy=mode, max_followups=policy["followups"], recovery_sources=policy["sources"])
                    selected = f.get("planner", "inherit")
                    if selected == "inherit":
                        selected = phases.settings(db,b["project"])["planner"]
                    from .ticket_preparation import _local_profile
                    need(_local_profile(pr) or (selected == "local" and pr["provider"] in ("local_openai","ollama")),
                         "El seguimiento requiere un perfil local.")
                    if f.get("idle_advice") == "1":
                        need(_local_profile(pr), "La preparación en segundo plano requiere Gemma local.")
                        auth["idle_advice"] = True
                    if mode == "yolo":
                        need(_local_profile(pr), "El inicio autónomo requiere Gemma local para contrastar el plan.")
                    if selected != "local":
                        from .goal_planning import input_for, output_limit, preview_stamp
                        planner = next((v for v in rt.options() if v["id"] == selected and v["provider"]=="openrouter"),None)
                        need(planner and _local_profile(pr), "El plan externo requiere el perfil OpenRouter activo y Gemma local.")
                        pinned = {k:planner[k] for k in ("id","model","revision","max_tokens","timeout_s")}
                        payload = input_for(objective, scope, auth)
                        pinned["max_tokens"] = output_limit(planner["max_tokens"],f.get("external_tokens",""))
                        stamp = preview_stamp(secret,f["key"],by,digest(b),pinned,payload,auth)
                        if not f.get("confirm_plan"):
                            fields = {k:v for k,v in f.items() if k not in ("csrf","csrf_token","confirm_plan")}
                            fields.update(objective=objective, scope=scope)
                            return dict(mode="external_preview", auth=auth, binding=b, fields=fields, stamp=stamp, planner=pinned,
                                        planner_question=auth["model_questions"]["plan"], payload=payload, payload_text=json.dumps(payload,ensure_ascii=False,indent=2), executor=b["agent"])
                        need(secrets.compare_digest(stamp,f["confirm_plan"]),
                             "La selección o los datos cambiaron. Revisa una nueva vista previa.")
                        auth["external_planner"] = dict(pinned,input_digest=digest(payload))
                    elif mode == "yolo" or repair_id or f.get("preview_selection"):
                        from .goal_planning import preview_stamp
                        stamp = preview_stamp(secret,f["key"],by,digest(b),[pr["id"],pr["revision"]],
                                              [objective,scope],auth)
                        if not f.get("confirm_plan"):
                            fields = {k:v for k,v in f.items() if k not in ("csrf","csrf_token","confirm_plan")}
                            fields.update(objective=objective, scope=scope)
                            return dict(mode="local_preview",fields=fields,stamp=stamp,auth=auth,binding=b)
                        need(secrets.compare_digest(stamp,f["confirm_plan"]), "El destino o la política cambió. Revisa la vista previa.")
                with db.tx() as tx:
                    if not single and repair_id:
                        fresh = G.get(repair_id)
                        need(fresh["created_by"]==by and fresh["state"]=="plan_error" and not G.items(repair_id)
                             and fresh["revision"]==prior["revision"], "El objetivo ya cambió.")
                        tx.execute("INSERT INTO settings(key,value) VALUES(?,?)",
                                   (f"goal-config-before:{repair_id}:{prior['revision']}",enc(dict(authority=json.loads(fresh["authority"]),note=fresh["note"]))))
                        tx.execute("UPDATE goals SET authority=?,supervisor=?,profile_rev=?,revision=revision+1,state='planning',note='' WHERE id=?",
                                   (enc(auth),pr["id"],pr["revision"],repair_id))
                        return "/goals/"+repair_id
                    g = G.draft(
                        key=f["key"],
                        p=b["project"],
                        objective=objective,
                        scope=scope,
                        pid=pr["id"],
                        pr=pr["revision"],
                        machine=b["machine"],
                        agent=b["agent"],
                        session=b["session"],
                        by=by,
                        authority=auth,
                    )
                    if single and G.get(g)["state"] == "planning":
                        G.approve(g, G.save(g, 1, plan))
            else:
                q = G.get(g)
                rev = f.get("revision", 0)
                if verb == "approve" and q["state"] in (
                    "active",
                    "complete",
                    "await_accept",
                    "ready_review",
                    "accepted",
                ):
                    G.approve(g, rev)
                elif verb in ("save", "approve", "amend"):
                    current = json.loads(q["plan"])
                    proposed = {}
                    selected = set(filter(None,f.getlist("use_reading")))
                    if selected:
                        need(q["state"]=="draft" and q["revision"]==int(rev) and by==q["created_by"],
                             "Revisa la versión vigente del plan.")
                        review = reading(db,q)
                        need(review and review["state"]=="ready", "La segunda lectura ya no corresponde a este plan.")
                        proposed = {r["target"]:r["replacement"] for r in review["findings"]}
                        need(selected <= proposed.keys(), "La propuesta no pertenece a esta revisión.")
                    def edited_field(target, posted, original):
                        if target not in selected:
                            return posted
                        need(posted==original, "Has editado el mismo campo. Conserva tu edición o elige la propuesta.")
                        return proposed[target]
                    edited = []
                    for i, a in enumerate(current):
                        if f.get(f"remove_{i}") == "1":
                            continue
                        cs = []
                        for n, c in enumerate(a["criteria"]):
                            kind = f.get(f"kind_{i}_{n}", c["kind"])
                            edited_c = {"kind":kind, "label":edited_field(f"{a['id']}.C{n+1}",f.get(f"criterion_{i}_{n}", c["label"]),c["label"])}
                            if kind in ("git_text","git_changed") or kind.startswith("artifact_"):
                                edited_c["path"] = f.get(f"path_{i}_{n}", c.get("path",""))
                            if kind in ("git_text","receipt_text") or kind.startswith("artifact_"):
                                edited_c["text"] = f.get(f"text_{i}_{n}", c.get("text",""))
                            cs.append(edited_c)
                        if a.get("case") and not json.loads(q["authority"])["workflow"]["root"]:
                            expected = f.get(f"case_{i}_expected", a["case"]["expected"])
                            cs = [dict(kind="receipt",label="Evidencia atribuida del resultado: "+expected)]
                        edited.append(
                            (
                                int(f.get(f"order_{i}", i + 1)),
                                dict(
                                    a,
                                    **({"case":{k:f.get(f"case_{i}_{k}",v) for k,v in a["case"].items()}} if "case" in a else {}),
                                    **({"checks":[{k:f.get(f"check_{i}_{j}_{k}",v) for k,v in check.items()}
                                                  for j,check in enumerate(a["checks"])]} if "checks" in a else {}),
                                    **({"scenarios":f.get(f"scenarios_{i}", "\n".join(a["scenarios"])).splitlines()} if "scenarios" in a else {}),
                                    title=f.get("title_" + str(i), a["title"]),
                                    instructions=edited_field(a["id"]+".entrega",f.get("instruction_"+str(i),a["instructions"]),a["instructions"]),
                                    criteria=cs,
                                    after=[
                                        s.strip()
                                        for s in f.get(
                                            "after_" + str(i), ",".join(a["after"])
                                        ).split(",")
                                        if s.strip()
                                    ],
                                ),
                            )
                        )
                    need(
                        len(set(x for x, _ in edited)) == len(edited),
                        "El orden de las tarjetas debe ser único.",
                    )
                    plan = [v for _, v in sorted(edited)]
                    without = f.get("without_integration") == "1"
                    if verb == "amend":
                        with rt.lock:
                            G.amend_pending(g, rev, plan, without, by)
                        return "/goals/" + g
                    with db.tx() as tx:
                        need(G.get(g)["revision"]==int(rev), "El borrador cambió. Revisa la versión vigente.")
                        one_attempt = f.get("one_attempt") == "1"
                        if without or one_attempt:
                            fresh = G.get(g)
                            auth = json.loads(fresh["authority"])
                            need(fresh["state"] == "draft" and fresh["revision"] == int(rev),
                                 "El borrador cambió.")
                            if without:
                                need(auth["destination"], "El destino ya cambió.")
                                need(not any(c["kind"].startswith("git_") for a in plan for c in a["criteria"]),
                                     "El plan contiene criterios Git y necesita conservar su destino.")
                                auth.update(owner="", channel="", destination="", delivery_only=True)
                            if one_attempt:
                                auth["one_attempt"] = True
                            tx.execute("UPDATE goals SET authority=?,revision=revision+1 WHERE id=?",
                                       (enc(auth), g))
                            rev = fresh["revision"] + 1
                        seq = G.save(g, rev, plan)
                        if verb == "approve":
                            cycle = None
                            if f.get("cycle_enable") == "1":
                                need(by == q["created_by"], "El ciclo requiere al operador del objetivo.")
                                fresh = G.get(g)
                                cycle = cycles.approved(rt, fresh, json.loads(fresh["plan"]), f)
                            G.approve(g, seq, cycle=cycle)
                elif verb == "stop-cycle":
                    with db.tx():
                        fresh = G.get(g)
                        need(by == fresh["created_by"] and int(rev) == fresh["revision"] and fresh["state"] == "active"
                             and json.loads(fresh["authority"]).get("cycle"), "Objetivo o autorización distintos.")
                        cycles.stop(db,g,"STOP solicitado por el operador.")
                elif verb == "permission":
                    need(by==q["created_by"] and not q["paused"] and q["state"]=="active"
                         and int(rev)==q["revision"],"Esta operación necesita al operador del objetivo activo.")
                    rt.new_acp.permissions.decide(g,f.get("token"),f.get("from_job"),f.get("decision"),by)
                elif verb == "review-earlier":
                    need(by==q["created_by"] and int(rev)==q["revision"], "La revisión o el operador cambió.")
                    item=next((i for i in G.items(g) if i["name"]==f.get("item")),None)
                    need(item and item['job']==f.get('from_job'), 'El intento mostrado ya no es el actual.')
                    definition=next(a for a in json.loads(q['plan']) if a['id']==item['name'])
                    rt.review_earlier_answer(q,item,definition)
                elif verb == "retry-setup":
                    need(by==q['created_by'] and int(rev)==q['revision'], 'La revisión o el operador cambió.')
                    item=next((i for i in G.items(g) if i['name']==f.get('item')),None)
                    need(item and item['job']==f.get('from_job'), 'El intento mostrado ya no es el actual.')
                    rt.new_acp.retry_setup(q,item)
                elif verb == "resume-item":
                    from .goal_recovery import terminal_retry
                    need(int(rev)==q["revision"] and not q["paused"],"Ha cambiado la revisión. Recarga la ficha.")
                    item=next((i for i in G.items(g) if i["name"]==f.get("item")),None)
                    need(item and item["job"]==f.get("from_job"),"El intento mostrado ya no es el actual.")
                    if item["state"]!="followup":
                        need(terminal_retry(rt,q,item,operator=True,request_decision=(
                            f.get("request_decision")=="1" and by==q["created_by"])),
                             "No hay un retorno terminal recuperable. Conserva y comprueba el intento original.")
                elif verb == "repair-checks":
                    from .goal_runtime import AUTO_PENDING
                    with db.tx() as tx:
                        fresh = G.get(g)
                        need(by==fresh["created_by"] and fresh["revision"]==int(rev) and rt.can_resume_check_repair(fresh),
                             "La reparación ya se inició o cambió la revisión. Consulta la ficha.")
                        tx.execute("INSERT INTO settings(key,value) VALUES(?,?)",("goal-auto-armed:"+g,str(rev)))
                        tx.execute("UPDATE goals SET note=? WHERE id=?", (AUTO_PENDING,g))
                elif verb == "disarm":
                    with db.tx() as tx:
                        fresh = G.get(g)
                        auth = json.loads(fresh["authority"])
                        need(fresh["created_by"] == by and fresh["revision"] == int(rev) and
                             fresh["state"] in ("planning","planning_call","draft","plan_error") and auth.get("autonomy")=="yolo",
                             "El objetivo ya cambió. Consulta la ficha vigente.")
                        auth["autonomy"] = "manual"
                        tx.execute("DELETE FROM settings WHERE key=?",("goal-auto-armed:"+g,))
                        tx.execute("UPDATE goals SET authority=?,note=? WHERE id=?",
                                   (enc(auth),"Inicio autónomo retirado por el operador.",g))
                elif verb in ("pause", "resume"):
                    G.pause(g, verb == "pause")
                elif verb == "regenerate":
                    need(
                        q["state"] == "plan_error" and int(rev) == q["revision"],
                        "El borrador ya cambió.",
                    )
                    auth = json.loads(q["authority"])
                    if "external_planner" in auth:
                        need(by == q["created_by"] and f.get("local_retry") == "1",
                             "Elige explícitamente preparar el plan con Gemma local.")
                        auth["previous_planner"] = auth.pop("external_planner")
                    db.conn().execute(
                        "UPDATE goals SET authority=?,state='planning',revision=revision+1,note='' WHERE id=? AND state='plan_error' AND revision=?",
                        (enc(auth), g, int(rev)),
                    )
                elif verb == "package-trial":
                    with rt.lock:
                        package = next((v for v in G.packages(q) if v["job"]==f.get("job") and v["path"]==f.get("path")),None)
                        need(package and package["sha"]==f.get("sha"), "La entrega cambió.")
                        if package.get("checkout"):
                            from .goal_checkout import current_version
                            need(current_version(rt.repo(q),package) == "vigente", "La carpeta cambió desde la prueba.")
                        else:
                            package_bytes(g, package["item"], package["index"], by)
                        G.package_trial(g,int(rev),by,f.get("job"),f.get("sha"),f.get("path"),f.get("outcome"),f.get("observed"),f.get("extra_scenarios",""))
                elif verb == "accept":
                    if q["state"] == "ready_review":
                        need(q["created_by"] == by and int(rev) == q["revision"],
                             "La aceptación requiere al responsable y la revisión vigente.")
                        cycles.start_version(db, q, rt.repo(q), json.loads(q["authority"])["cycle"])
                    from .goal_checkout import current_version
                    need(all(current_version(rt.repo(q),d) == "vigente" for d in G.packages(q) if d.get("checkout")),
                         "La carpeta cambió desde la prueba.")
                    need(
                        q["state"] in ("await_accept","ready_review") and not G.needs_package_trial(q)
                        and json.loads(q["authority"])["human"],
                        "No hay aceptación pendiente.",
                    )
                    db.conn().execute(
                        "UPDATE goals SET state='accepted',note=? WHERE id=? AND state IN ('await_accept','ready_review')",
                        ("Aceptado por " + by, g),
                    )
                elif verb in ("receive", "integrate"):
                    d = db.one(
                        "SELECT * FROM goal_deliveries WHERE goal=? AND id=?",
                        (g, f["event"]),
                    )
                    need(
                        d and d["channel"] == "manual" and d["owner"] == by,
                        "Este operador no es el integrador manual.",
                    )
                    ack = {
                        "schema": "aio-goal-receipt/1",
                        "event": d["id"],
                        "recipient": by,
                        "state": "received" if verb == "receive" else "integrated",
                        "destination": d["destination"],
                        "merged": f.get("merged", ""),
                        "checks": [f["checks"]] if f.get("checks", "").strip() else [],
                    }
                    rt.record(q, dict(d), ack, integrated=(verb == "integrate"))
                    G.close(g)
                else:
                    raise GoalError("Acción no válida.")
            return "/goals/" + g

        try:
            url = await run_in_threadpool(apply)
            if isinstance(url, dict):
                return render(req,"goals.html",**url,labels=LABELS)
            dispatcher.wake()
            return RedirectResponse(url, 303)
        except (ValueError, TypeError, KeyError) as e:
            return render(
                req,
                "error.html",
                status_code=409,
                errors=[str(e)],
                return_url="/goals",
                return_label="Volver a objetivos",
            )

    return [
        Route("/projects/{pid:str}/supervision", page),
        Route("/projects/{pid:str}/supervision", post, methods=["POST"]),
        Route("/machines/{mid:str}/jobs/{jid:str}/supervise", post, methods=["POST"]),
        Route("/settings/supervision", page),
        Route("/settings/supervision", post, methods=["POST"]),
        Route("/projects/{pid:str}/supervision/phases", page),
        Route("/projects/{pid:str}/supervision/phases", post, methods=["POST"]),
        Route("/goals", page),
        Route("/goals/new", page),
        Route("/goals", post, methods=["POST"]),
        Route("/goals/{gid:str}/revision", revision),
        Route("/goals/{gid:str}/product/{sha:str}", download_html),
        Route("/goals/{gid:str}/packages/{item:str}/{index:int}", download),
        Route("/goals/{gid:str}", page),
        Route("/goals/{gid:str}/{action:str}", post, methods=["POST"]),
        Route("/projects/{pid:str}/integration", page),
        Route("/projects/{pid:str}/integration", post, methods=["POST"]),
    ]
