"""Attach one approved supervisor card to an ordinary admission, in its transaction."""
import json
import time
import secrets
import sqlite3

from .goals import digest, enc, need
from .ticket_preparation import MODEL, _local_profile
from .reviews import contains_secret


def policy(db, project):
    row = db.one("SELECT value FROM settings WHERE key=?", ("task-supervision:" + project,))
    return json.loads(row[0]) if row else {"enabled": False, "revision": 0}


def available(rt, goal):
    from .ticket_preparation import local_slot_ready
    profile = rt.reviewer.store.profile(MODEL)
    if not (rt.reviewer.allow_calls and _local_profile(profile) and profile["revision"] == goal["profile_rev"]):
        return False
    try:
        key = rt.reviewer.store.resolve_credential(profile)
        return bool(key and local_slot_ready(key))
    except (ValueError, OSError):
        return False


def configure(rt, project, enabled, revision):
    with rt.db.tx() as c:
        old = policy(rt.db, project)
        need(old["revision"] == revision, "La política cambió. Revisa su versión actual.")
        profile = rt.reviewer.store.profile(MODEL) if enabled else None
        need(not enabled or (rt.reviewer.allow_calls and _local_profile(profile)),
             "El perfil Gemma local no está habilitado.")
        value = dict(enabled=enabled, revision=revision + 1,
                     profile_revision=profile["revision"] if profile else None)
        c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  ("task-supervision:" + project, enc(value)))


def criterion(label):
    if label.startswith("Contenido de la respuesta: ") and label.removeprefix("Contenido de la respuesta: ").strip():
        return dict(kind="answer", label=label)
    prefix = "Texto de entrega: "
    if label.startswith(prefix) and label[len(prefix):].strip():
        return dict(kind="receipt_text", label=label, text=label[len(prefix):])
    return dict(kind="receipt", label=label)


def attach(rt, c, jid, mode):
    """Never enqueue here. Attach only to this exact ordinary job."""
    job = rt.db.job(jid)
    target = json.loads(job["target_json"])
    setting = policy(rt.db, job["project_id"])
    if mode == "direct" or (mode == "project" and not setting["enabled"]):
        return
    need(mode in ("project", "gemma"), "Modo de seguimiento desconocido.")
    labels = json.loads(job["criteria_json"])
    profile = rt.reviewer.store.profile(MODEL)
    eligible = (rt.reviewer.allow_calls and _local_profile(profile)
                and (mode != "project" or profile["revision"] == setting.get("profile_revision"))
                and target.get("mode") == "remote_machine" and target.get("thread_id")
                and not target.get("local_deployment")
                and not contains_secret([job["title"], job["instructions"], labels]))
    if not eligible:
        need(mode == "project", "El encargo o el perfil local no admite esta supervisión.")
        rt.db.event(jid, "supervision_unavailable", "Seguimiento directo: el encargo o el perfil no es elegible.", c)
        return
    goal = "g" + secrets.token_hex(7)
    authority = dict(model=MODEL, provider="local_openai", owner="", channel="", destination="",
                     human=False, ordinary_job=jid, max_followups=1, policy_revision=setting["revision"])
    from .model_questions import freeze
    authority["model_questions"] = freeze(rt.db,job["project_id"])
    card = dict(id="T1", title=job["title"], instructions=job["instructions"],
                criteria=[criterion(v) for v in labels], after=[])
    c.execute("INSERT INTO goals(id,request_key,project,objective,scope,supervisor,profile_rev,"
              "machine,agent,session,created_by,authority,state,revision,plan,created) "
              "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'active',1,?,?)",
              (goal, digest(["ordinary", jid]), job["project_id"], job["title"], job["instructions"],
               MODEL, profile["revision"], target["machine_id"], job["agent_id"], target["thread_id"],
               job["created_by"], enc(authority), enc([card]), time.time()))
    c.execute("INSERT INTO goal_items(goal,name,state,task,job,attempt) VALUES(?,'T1','running',?,?,1)",
              (goal, job["task_id"], jid))
    c.execute("INSERT INTO goal_attempts VALUES(?,'T1',?,'')", (goal, jid))
    rt.db.event(jid, "supervised", "Gemma supervisa el encargo en " + goal, c)


def watch_existing(rt, jid, project, machine, operator):
    """Explicit opt-in for a live ordinary job. Never issue a replacement."""
    with rt.db.tx() as c:
        job = rt.db.job(jid)
        need(job and job["project_id"] == project, "Encargo no disponible.")
        target = json.loads(job["target_json"])
        need(target.get("mode") == "remote_machine" and target.get("machine_id") == machine
             and not target.get("local_deployment"), "Destino no elegible.")
        old = c.execute("SELECT goal FROM goal_attempts WHERE job=?", (jid,)).fetchone()
        if old:
            return old[0]
        from .native_executor import OPEN_PROJECT_SESSION
        need(rt.db.intent(jid, "send_prompt")["detail"].get("session_policy") != OPEN_PROJECT_SESSION,
             "El despacho ya usa selección de sesión. Para fijar el hilo de un objetivo, activa la supervisión antes de enviarlo.")
        need(job["status"] in ("queued","running","uncertain","blocked","starting"),
             "El encargo ya terminó. Consulta su recibo.")
        need(not job["occurrence_id"] and not c.execute("SELECT 1 FROM goal_items WHERE task=?",
             (job["task_id"],)).fetchone(), "La tarea tiene otro seguimiento o programación.")
        attach(rt, c, jid, "gemma")
        rt.db.event(jid, "supervision_attached", "Seguimiento solicitado por " + operator, c)
        return c.execute("SELECT goal FROM goal_attempts WHERE job=?", (jid,)).fetchone()[0]


def remote_report(reader, job, target, saved, intent):
    """Select the agent's retained declaration for this primary job only."""
    from .remote_machines import native_terminal_receipt
    from .remote_closure import digest as receipt_digest
    from .receipt_redaction import export_text

    if not reader or not saved or not isinstance(saved,dict):
        return None
    try:
        remote = reader(target["machine_id"], job["id"])
        closure = (remote or {}).get("closure") or {}
        rc = closure.get("receipt") or {}
        identity = rc.get("identity") or {}
        expected = dict(machine_id=target["machine_id"], project_id=job["project_id"], agent_id=job["agent_id"],
                        task_id=job["task_id"], thread_id=target["thread_id"], dispatch_id=saved["remote_dispatch_id"])
        execution = saved.get("execution") or {}
        if not (remote and remote["primary_job_id"] == job["id"] and remote["id"] == expected["dispatch_id"]
                and closure.get("integrity") is True and identity == closure["identity"] == remote["identity"]
                and all(identity.get(k) == v for k,v in expected.items())
                and intent["detail"].get("remote_dispatch_id") == remote["id"]
                and remote["result"]["receipt_id"] == rc["receipt_id"]
                and rc["technical_status"] == job["status"] and job["status"] in ("succeeded","failed")
                and closure["receipt_sha256"] == receipt_digest(rc)
                and (not execution or execution.get("receipt_sha256") == closure["receipt_sha256"])
                and native_terminal_receipt(remote,rc)):
            return None
        for item in rc["evidence"]:
            if item["kind"] != "result" or not native_terminal_receipt(remote,dict(rc,evidence=[item])):
                continue
            value = json.loads(item["content"])
            report = value["report"]
            criteria = report["criteria"]
            if (not isinstance(criteria,list) or len(criteria) != len(json.loads(job["criteria_json"]))
                    or sorted(x["id"] for x in criteria) != list(range(1,len(criteria)+1))
                    or any(type(x["met"]) is not bool for x in criteria)):
                return None
            return (dict(summary=export_text(report["summary"], (job["nonce"],)),
                         criteria=[dict(id=x["id"],met=x["met"],evidence=export_text(x["evidence"],(job["nonce"],)))
                                   for x in criteria]),closure["receipt_sha256"])
    except (AttributeError, KeyError, TypeError, ValueError, OSError, sqlite3.Error):
        return None
    return None


def next_actor(item, paused, permission):
    if permission:
        return "El operador responsable debe revisar el permiso solicitado en el objetivo."
    if item["job_status"] == "uncertain":
        return "AIO conserva la reserva y espera evidencia del proveedor para este intento. No hay una acción disponible para ti en este intento."
    if paused:
        return "El operador pausó el seguimiento del objetivo."
    state = item["state"]
    if state == "running" and item["note"].startswith("Sin evidencia concluyente"):
        return "AIO volverá a observar la fuente de la misma entrega."
    if state == "checking" or item["note"].startswith(("Esperando al perfil local", "Revisión local inconclusa", "Recuperando la revisión")):
        return "Gemma debe comprobar el recibo."
    if state == "followup":
        return "AIO pedirá al ejecutor sólo los criterios pendientes."
    if state == "waiting" or item["job_status"] == "queued":
        return "AIO espera las dependencias y la disponibilidad del ejecutor."
    if state == "stalled":
        return "El operador puede revisar el motivo y las opciones de la tarjeta."
    if state == "verified":
        return "AIO comprobó los criterios de esta tarea."
    return "AIO espera el retorno del ejecutor."


def project_progress(db, project, permissions=None):
    """Read-only, scoped to existing supervised cards. No provider or activity probe."""
    rows = db.rows(
        "SELECT g.id,g.objective,g.session,g.agent,g.paused,g.state AS goal_state,i.name,i.state,"
        "i.attempt,i.note,i.job,j.status AS job_status FROM goals g JOIN goal_items i ON i.goal=g.id "
        "LEFT JOIN jobs j ON j.id=i.job WHERE g.project=? ORDER BY g.created DESC,i.name", (project,))
    active = [dict(r) for r in rows if r["state"] != "verified" and r["goal_state"] == "active"]
    pending = {r["id"]: {p["job"] for p in permissions.visible(r["id"])} for r in active} if permissions else {}
    for r in active:
        r["next_actor"] = next_actor(r, r["paused"], r["job"] in pending.get(r["id"], ()))
    effects = dict(db.rows("SELECT e.kind,count(DISTINCT e.job_id) FROM events e JOIN goal_attempts a ON a.job=e.job_id "
                           "JOIN goals g ON g.id=a.goal WHERE g.project=? AND e.kind IN "
                           "('supervision_auto_completed','supervision_no_gain') GROUP BY e.kind", (project,)))
    return dict(active=active, automatic=effects.get("supervision_auto_completed", 0),
                first=sum(r["attempt"] == 1 and r["state"] == "verified" for r in rows),
                continued=sum(r["attempt"] > 1 and r["state"] == "verified" for r in rows),
                no_gain=effects.get("supervision_no_gain", 0))
