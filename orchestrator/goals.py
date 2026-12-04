"""Objective-level supervision. The approved manifest is data, never a shell script."""

from __future__ import annotations
import hashlib, json, re, secrets, time
from pathlib import PurePosixPath
from .reviews import contains_secret


class GoalError(ValueError):
    pass


class CriterionError(GoalError):
    def __init__(self, task, index, criterion, error):
        self.task, self.index = task, index
        self.criterion = criterion
        super().__init__(f"{task} · criterio {index+1} ({criterion['kind']}, {criterion['label']}): {error}")


def need(value, message):
    if not value:
        raise GoalError(message)


def enc(v):
    return json.dumps(
        v, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False
    )


CHECKOUT_CHANGED = "La carpeta de producto cambió, falta evidencia vigente o esta versión falló la prueba en destino."


def retained_causes(raw):
    # Early checkout deliveries stored this one diagnostic as plain text.
    if raw == CHECKOUT_CHANGED:
        return [raw]
    result = json.loads(raw or "[]")
    need(isinstance(result,list) and all(isinstance(reason,str) for reason in result),
         "No se pueden verificar los motivos conservados para continuar.")
    return result


def digest(v):
    return hashlib.sha256(enc(v).encode()).hexdigest()


def line(v, limit=1000):
    need(
        isinstance(v, str)
        and v.strip()
        and len(v.encode()) <= limit
        and not any(ord(c) < 32 and c not in "\n\t" for c in v)
        and not contains_secret(v),
        "Texto vacío, demasiado largo o contiene datos protegidos.",
    )
    return v.strip()


def goal_description(value, field):
    label = {"objective": "¿Qué resultado necesitas?", "scope": "Alcance y restricciones"}[field]
    need(isinstance(value, str) and value.strip(), f"Completa el campo «{label}».")
    # HTML forms serialize textarea line breaks as CRLF, including on confirmation.
    text = value.replace("\r\n", "\n")
    need(len(text.encode()) <= 8000, f"«{label}» supera el límite de 8.000 bytes UTF-8.")
    try:
        return line(text, 8000)
    except GoalError:
        raise GoalError(f"«{label}» contiene caracteres de control o datos protegidos.") from None


def path(v):
    p = PurePosixPath(line(v, 300))
    need(
        str(p) == v
        and not p.is_absolute()
        and p.parts
        and not any(
            s in (".", "..") or s.startswith((".", "-")) or "\\" in s or ":" in s
            for s in p.parts
        ),
        "Ruta relativa no válida.",
    )
    return v


def branch(v):
    need(
        isinstance(v, str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,150}", v)
        and v not in ("main", "master", "HEAD")
        and not any(x in v for x in ("..", "//", "@{", "/."))
        and not v.endswith(("/", ".", ".lock")),
        "Indica una rama de trabajo autorizada, no la principal.",
    )
    return v


def manifest(v):
    need(isinstance(v, list) and v, "El plan necesita al menos una tarea.")
    seen = set()
    from .goal_checks import RULES, validate
    normalized = []
    for a in v:
        need(
            isinstance(a, dict)
            and set(a) - {"case","scenarios","checks"} == {"id", "title", "instructions", "criteria", "after"},
            "Una tarea no cumple el formato del plan.",
        )
        k = a["id"]
        need(
            isinstance(k, str)
            and re.fullmatch("[A-Za-z][A-Za-z0-9_-]{0,39}", k)
            and k not in seen,
            "Identificador de tarea repetido o inválido.",
        )
        deps = a["after"]
        need(
            isinstance(deps, list)
            and all(isinstance(s, str) and s in seen for s in deps)
            and len(set(deps)) == len(deps),
            "Coloca cada dependencia antes de su tarea, sin ciclos.",
        )
        cs = a["criteria"]
        need(isinstance(cs, list) and cs, "Falta un criterio.")
        criteria = []
        for c in cs:
            need(
                isinstance(c, dict)
                and c.get("kind")
                in ("git_text", "git_changed", "git_commit", "receipt", "receipt_text", "answer", *RULES),
                "Tipo de comprobación desconocido.",
            )
            kind = c["kind"]
            keys = {"label", "kind"} | (
                {"path", "text"}
                if kind == "git_text" or kind.startswith("artifact_")
                else {"path"}
                if kind == "git_changed"
                else {"text"}
                if kind == "receipt_text"
                else set()
            )
            need(set(c) == keys, "El criterio incluye campos desconocidos.")
            z = {"label": line(c["label"], 1600), "kind": kind}
            if "path" in keys:
                z["path"] = path(c["path"])
            if "text" in keys:
                z["text"] = line(c["text"], 4000)
            if kind in RULES:
                need(z.get("text") != "phase_observation" or "case" in a, "Prueba reservada para fases configuradas.")
                try:
                    validate(z)
                except GoalError as exc:
                    raise CriterionError(k,len(criteria),z,exc) from exc
            criteria.append(z)
        normalized.append(
            dict(
                id=k,
                title=line(a["title"], 450),
                instructions=line(a["instructions"], 31000),
                criteria=criteria,
                after=deps,
            )
        )
        if "case" in a:
            from .goal_phases import case
            normalized[-1]["case"] = case(a["case"])
        if "checks" in a:
            from .goal_checkout import contracts
            normalized[-1]["checks"] = contracts(a["checks"])
        if "scenarios" in a:
            from .goal_phases import scenarios
            normalized[-1]["scenarios"] = scenarios(a["scenarios"])
        seen.add(k)
    return normalized


PACKAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS goal_package_trials(
 goal TEXT NOT NULL REFERENCES goals(id), path TEXT NOT NULL, sha256 TEXT NOT NULL, job TEXT NOT NULL,
 outcome TEXT NOT NULL, observed TEXT NOT NULL, actor TEXT NOT NULL, at REAL NOT NULL,
 PRIMARY KEY(goal,path,sha256));
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS goal_policy(project TEXT PRIMARY KEY, owner TEXT NOT NULL,destination TEXT NOT NULL,channel TEXT NOT NULL,revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS goals(id TEXT PRIMARY KEY, request_key TEXT NOT NULL UNIQUE, project TEXT NOT NULL, objective TEXT NOT NULL,scope TEXT NOT NULL, supervisor TEXT NOT NULL, profile_rev INTEGER NOT NULL, machine TEXT NOT NULL, agent TEXT NOT NULL, session TEXT NOT NULL,created_by TEXT NOT NULL, authority TEXT NOT NULL, state TEXT NOT NULL, revision INTEGER NOT NULL, plan TEXT NOT NULL, paused INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '',created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS goal_items(goal TEXT NOT NULL REFERENCES goals(id), name TEXT NOT NULL, state TEXT NOT NULL,task TEXT,job TEXT, attempt INTEGER DEFAULT 0, cause TEXT DEFAULT '', result TEXT DEFAULT '{}',note TEXT DEFAULT '', PRIMARY KEY(goal,name));
CREATE TABLE IF NOT EXISTS goal_deliveries(id TEXT PRIMARY KEY,goal TEXT NOT NULL REFERENCES goals(id),item TEXT NOT NULL,revision INTEGER NOT NULL,owner TEXT NOT NULL,destination TEXT NOT NULL, channel TEXT NOT NULL,payload TEXT NOT NULL,state TEXT NOT NULL DEFAULT 'pending',receipt TEXT NOT NULL DEFAULT '', UNIQUE(goal,item,revision));
CREATE TABLE IF NOT EXISTS goal_attempts(goal TEXT NOT NULL,name TEXT NOT NULL,job TEXT NOT NULL UNIQUE,base TEXT NOT NULL, PRIMARY KEY(goal,name,job));
"""


class Goals:
    def __init__(self, db, cfg=None):
        self.db = db
        self.cfg = cfg

    def get(self, g):
        q = self.db.one("SELECT * FROM goals WHERE id=?", (g,))
        need(q, "Objetivo inexistente.")
        return dict(q)

    def policy(self, p):
        s = self.db.one("SELECT * FROM goal_policy WHERE project=?", (p,))
        return (
            dict(s)
            if s
            else {
                "project": p,
                "owner": "",
                "destination": "",
                "channel": "",
                "revision": 0,
            }
        )

    def configure(self, p, owner, dest, channel, revision):
        owner = line(owner, 100) if owner else ""
        if dest:
            branch(dest)
        need(
            channel in ("", "manual", "git") and (not channel or owner),
            "Indica responsable y canal.",
        )
        with self.db.tx() as c:
            cur = self.policy(p)
            need(
                int(revision) == cur["revision"], "Ajustes modificados en otra sesión."
            )
            c.execute(
                "INSERT OR REPLACE INTO goal_policy VALUES(?,?,?,?,?)",
                (p, owner, dest, channel, int(revision) + 1),
            )

    def draft(
        self,
        *,
        key,
        p,
        objective,
        scope,
        pid,
        pr,
        machine,
        agent,
        session,
        by,
        authority,
    ):
        objective = goal_description(objective, "objective")
        scope = goal_description(scope, "scope")
        need(
            re.fullmatch(r"[A-Za-z0-9_-]{16,120}", key), "Clave de solicitud no válida."
        )
        g = "g" + secrets.token_hex(7)
        with self.db.tx() as c:
            old = c.execute(
                "SELECT * FROM goals WHERE request_key=?", (key,)
            ).fetchone()
            if old:
                need(
                    all(
                        old[k] == v
                        for k, v in dict(
                            project=p,
                            objective=objective,
                            scope=scope,
                            supervisor=pid,
                            profile_rev=pr,
                            machine=machine,
                            agent=agent,
                            session=(old["session"] if not session and authority.get("new_checkout") else session),
                            created_by=by,
                            authority=enc(authority),
                        ).items()
                    ),
                    "La solicitud ya corresponde a otro objetivo.",
                )
                return old["id"]
            c.execute(
                "INSERT INTO goals(id,request_key,project,objective,scope,supervisor,profile_rev,machine,agent,session,created_by,authority,state,revision,plan,created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'planning',1,'[]',?)",
                (
                    g,
                    key,
                    p,
                    objective,
                    scope,
                    pid,
                    pr,
                    machine,
                    agent,
                    session,
                    by,
                    enc(authority),
                    time.time(),
                ),
            )
        return g

    @staticmethod
    def check_files(plan, auth):
        from .goal_checks import within
        from pathlib import Path
        from .goal_phases import check_plan
        check_plan(plan, auth.get("workflow"))
        roots = auth.get("allowed_paths", [])
        checkout = auth.get("new_checkout")
        for task in plan:
            for criterion in task["criteria"]:
                kind = criterion["kind"]
                if auth.get("delivery_only"):
                    need(not kind.startswith("git_"), "Entrega sin Git: elige una prueba de archivo o de recibo.")
                if auth.get("autonomy")=="yolo" and criterion.get("path"):
                    need(within(criterion["path"],roots), f"{task['id']}: la comprobación debe estar dentro de las rutas autorizadas.")
                if kind.startswith("artifact_"):
                    need(within(criterion["path"], roots), "El archivo del comprobador debe estar dentro de las rutas explícitas del objetivo.")
                rel = criterion.get("path")
                if rel:
                    need(rel not in auth.get("allowed_directories", []), f"{task['id']}: indica un archivo dentro de {rel}.")
                if rel and checkout and within(rel, roots):
                    root = Path(checkout)
                    target = root / rel
                    need(target.resolve().is_relative_to(root) and not target.is_dir(),
                         f"{task['id']}: indica un archivo concreto dentro de {rel}; una carpeta no acredita la entrega.")

    def amend_pending(self, g, rev, plan, without, by):
        normalized = manifest(plan)
        with self.db.tx() as c:
            q = self.get(g)
            need(q["state"] == "active" and q["paused"] and q["created_by"] == by
                 and q["revision"] == int(rev), "Pausa el objetivo y revisa la versión actual.")
            need(not json.loads(q["authority"]).get("cycle"), "El plan de este ciclo ya fue aprobado.")
            old = json.loads(q["plan"])
            need([t["id"] for t in normalized] == [t["id"] for t in old],
                 "La corrección conserva todas las tarjetas y su orden.")
            rows = {i["name"]:i for i in self.items(g)}
            for before, after in zip(old, normalized):
                item = rows[before["id"]]
                need(before["after"] == after["after"], "La corrección conserva las dependencias.")
                need(before == after or (item["state"] == "waiting" and not item["job"] and not item["attempt"]
                     and not c.execute("SELECT 1 FROM goal_attempts WHERE goal=? AND name=?", (g,before["id"])).fetchone()),
                     "Una tarjeta ya despachada conserva sus instrucciones y criterios.")
            auth = json.loads(q["authority"])
            original = dict(auth)
            if without and auth["destination"]:
                need(not c.execute("SELECT 1 FROM goal_deliveries WHERE goal=? AND state<>'not_required'",(g,)).fetchone(),
                     "Ya existe una entrega para integración. Conserva su destino.")
                auth.update(destination="", owner="", channel="", delivery_only=True)
            self.check_files(normalized, auth)
            need(old != normalized or original != auth, "No hay cambios en las tarjetas pendientes.")
            c.execute("INSERT INTO settings(key,value) VALUES(?,?)",
                      (f"goal-plan-before:{g}:{rev}", enc(dict(plan=old,authority=original,by=by))))
            c.execute("UPDATE goals SET plan=?,authority=?,revision=revision+1,note=? WHERE id=?",
                      (enc(normalized), enc(auth), "Plan corregido; se conservan los intentos anteriores.", g))

    def save(self, g, rev, plan, *, auto=False):
        normalized = manifest(plan)
        z = enc(normalized)
        with self.db.tx() as c:
            old = self.get(g)
            self.check_files(normalized, json.loads(old["authority"]))
            if old["state"] == "draft" and old["plan"] == z:
                return old["revision"]
            need(
                old["state"] in ("planning", "planning_call", "plan_error", "draft")
                and int(rev) == old["revision"],
                "El borrador cambió o ya se aprobó.",
            )
            c.execute(
                "UPDATE goals SET plan=?,revision=revision+1,state='draft',note='' WHERE id=?",
                (z, g),
            )
        return int(rev) + 1

    @staticmethod
    def approval_issues(plan, auth):
        from .goal_commit import requires_attachment
        issues = []
        for task in plan:
            for criterion in task["criteria"]:
                label = criterion["label"]
                if criterion["kind"] == "answer" and not re.search(r"\w", label.rsplit(":", 1)[-1]):
                    issues.append(f"{task['id']}: concreta qué debe demostrar la respuesta escrita.")
                if auth.get("new_checkout") and requires_attachment(criterion):
                    issues.append(f"{task['id']}: «{label}» exige evidencia externa. Este destino ACP sólo adjunta "
                                  "el informe del agente. Elige una prueba de archivo o valora la respuesta escrita "
                                  "si eso cumple el requisito.")
        return issues

    def approve(self, g, rev, *, cycle=None):
        with self.db.tx() as c:
            q = self.get(g)
            need(
                q["revision"] == int(rev), "El plan cambió; revisa la versión visible."
            )
            if q["state"] in ("active", "complete", "await_accept", "ready_review"):
                return
            need(q["state"] == "draft", "No hay plan listo para aprobar.")
            approved = manifest(json.loads(q["plan"]))
            authority = json.loads(q["authority"])
            if cycle:
                need(cycle["plan"] == digest(approved), "El plan aprobado ha cambiado.")
                authority.update(cycle=cycle, human=True)
                c.execute("UPDATE goals SET authority=? WHERE id=?", (enc(authority), g))
            self.check_files(approved, authority)
            issues = self.approval_issues(approved, authority)
            need(not issues, " ".join(issues))
            for a in approved:
                c.execute(
                    "INSERT INTO goal_items(goal,name,state) VALUES(?,?,'waiting')",
                    (g, a["id"]),
                )
            c.execute("UPDATE goals SET state='active',note='' WHERE id=?", (g,))

    def items(self, g):
        return [
            dict(v)
            for v in self.db.rows(
                "SELECT * FROM goal_items WHERE goal=? ORDER BY rowid", (g,)
            )
        ]

    def pause(self, g, on):
        with self.db.tx() as c:
            q = self.get(g)
            need(q["state"] == "active", "El objetivo no está en ejecución.")
            c.execute("UPDATE goals SET paused=? WHERE id=?", (int(on), g))

    def dispatch(self, g, a, r, target, base, cause=""):
        with self.db.tx() as c:
            q = self.get(g)
            i = c.execute(
                "SELECT * FROM goal_items WHERE goal=? AND name=?", (g, a["id"])
            ).fetchone()
            if (
                not i
                or q["paused"]
                or q["state"] != "active"
                or i["state"] not in ("waiting", "followup")
            ):
                return
            if any(
                x["name"] in a["after"] and x["state"] != "verified"
                for x in self.items(g)
            ):
                return
            auth = json.loads(q["authority"])
            cycle = auth.get("cycle")
            if cycle:
                from .goal_cycles import gate, limit_reason, remaining, stop
                reason = gate(self.cfg, self.db, q, cycle)
                if reason:
                    raise GoalError(reason)
                if i["attempt"]:
                    reason = limit_reason(auth, i, remaining(self.db, g))
                    if reason:
                        stop(self.db, g, reason)
                        c.execute("UPDATE goal_items SET state='stalled',note=? WHERE goal=? AND name=?",
                                  (reason, g, i["name"]))
                        return
                if c.execute("SELECT 1 FROM goal_items WHERE goal=? AND name<>? AND state NOT IN ('waiting','verified')",
                             (g, a["id"])).fetchone():
                    return
                if i["attempt"]:
                    need(i["state"] == "followup" and c.execute(
                        "SELECT 1 FROM jobs j JOIN events e ON e.job_id=j.id WHERE j.id=? AND (j.status='succeeded' OR (j.status='failed' AND EXISTS (SELECT 1 FROM events c WHERE c.job_id=j.id AND c.kind='goal_cycle_commit'))) AND e.kind='goal_cycle_test'",
                        (i["job"],)).fetchone(), "Falta la comprobación atribuible al intento anterior.")
            criteria = [x["label"] for x in a["criteria"]]
            instructions = (
                "OBJETIVO APROBADO: "
                + q["objective"]
                + "\nALCANCE: "
                + q["scope"]
                + "\nDestino de integración (no lo escribas): "
                + (auth["destination"] or "sin integración Git")
                + "\nTu tarea: "
                + ("Corrige únicamente los puntos pendientes indicados abajo." if cycle and cause else a["instructions"])
                + "\nEntrega el resultado y pruebas por criterio. "
                + ("Guarda los archivos en el alcance aprobado. No hagas commits, push ni integración."
                   if auth.get("delivery_only") or (cycle and cycle.get("commit_owner") == "aio") else "Para cambios Git entrega el SHA completo de tu commit en tu rama de trabajo.")
                + " No modifiques otras ramas o sesiones."
            )
            if cycle and cycle.get("commit_owner") == "aio":
                instructions += " AIO comprobará los archivos y registrará el commit del intento; no declares un SHA propio."
            if auth.get("ordinary_job"):
                original = self.db.job(auth["ordinary_job"])
                need(original and i["task"] == original["task_id"], "El encargo original cambió.")
                instructions = ("Continúa el mismo encargo. Conserva lo ya realizado; comprueba antes los efectos.\n"
                                "Instrucciones y límites originales:\n" + original["instructions"])
            if auth.get("allowed_paths"):
                instructions += (
                    "\nRutas de escritura aprobadas, relativas a la raíz del checkout: "
                    + enc(auth["allowed_paths"])
                    + ". Usa estas rutas literalmente desde el directorio inicial. "
                    "El nombre del proyecto no añade un prefijo. Si necesitas otra ruta, "
                    "informa de la discrepancia antes de escribir."
                )
            from .goal_checks import RULES
            rules = [c for c in a['criteria'] if c['kind'] in RULES]
            if rules:
                instructions += "\nComprobaciones aprobadas de AIO: " + enc(rules)
            if "case" in a:
                from .goal_phases import evidence_instructions
                instructions += evidence_instructions(auth["workflow"], a, g)
                if a.get("checks"):
                    instructions += f" Incluye attempt={i['attempt'] + 1} en el informe y las trazas de este intento."
            from .goal_advice import retained
            advice = retained(self.db, q, a)
            if advice:
                instructions += "\nSugerencia de Gemma (contexto auxiliar):\n" + advice
            if cause:
                instructions += "\nContinuación del mismo encargo: " + cause
            task = i["task"] or self.db.create_task(
                c,
                project_id=q["project"],
                origin="supervised",
                created_by=q["created_by"],
                rev=dict(
                    title=a["title"],
                    objective=q["objective"],
                    agent_id=q["agent"],
                    target=target,
                    instructions=instructions,
                    criteria=criteria,
                ),
            )
            n = i["attempt"] + 1
            jid, _ = self.db.create_job(
                dedup_key=f"goal:{g}:{q['revision']}:{a['id']}:{n}",
                project_id=q["project"],
                agent_id=q["agent"],
                title=a["title"],
                created_by=q["created_by"],
                instructions=instructions,
                criteria=criteria,
                task_id=task,
                task_revision=original["task_revision"] if auth.get("ordinary_job") else 1,
                target=target,
                c=c,
            )
            c.execute(
                "INSERT INTO goal_attempts VALUES(?,?,?,?)", (g, a["id"], jid, base)
            )
            if cycle and cycle.get("commit_owner") == "aio":
                from .goal_cycle_commit import EDIT_EVENT
                from .goal_cycles import start_version
                edit_base = start_version(self.db, q, cycle["checkout"], cycle)
                self.db.event(jid, EDIT_EVENT, enc(dict(head=edit_base)), c)
            c.execute(
                "UPDATE goal_items SET task=?,job=?,attempt=?,state='running',note='' WHERE goal=? AND name=?",
                (task, jid, n, g, a["id"]),
            )
            return jid

    def outcome(self, g, a, jid, proof, missing, head, *, rechecked=None):
        with self.db.tx() as c:
            q = self.get(g)
            i = c.execute(
                "SELECT * FROM goal_items WHERE goal=? AND name=?", (g, a["id"])
            ).fetchone()
            expected="running"
            if rechecked:
                expected,source_job=rechecked
                need(expected in ("stalled","followup") and not missing and (head or (
                         not json.loads(q['authority']).get('destination') and expected=='stalled'
                         and set(proof)=={str(n) for n in range(len(a['criteria']))}
                         and all(c['kind']=='answer' and proof[str(n)].get('job')==source_job
                                 for n,c in enumerate(a['criteria'])))) and
                     c.execute("SELECT 1 FROM goal_attempts a JOIN jobs j ON j.id=a.job WHERE a.goal=? AND a.name=? AND a.job=? AND j.status='succeeded'",
                               (g,a["id"],source_job)).fetchone(), "No consta entrega terminal verificable de esta tarea.")
            if not i or i["job"] != jid or i["state"] != expected or q["paused"] or q["state"]!="active":
                return False
            if i["attempt"] > 1 and missing and not set(proof).difference(json.loads(i["result"] or "{}")):
                self.db.event(jid, "supervision_no_gain", "La continuación evaluada no acreditó criterios adicionales.", c)
            if missing:
                cause = enc(missing)
                auth = json.loads(q["authority"])
                at_limit = "max_followups" in auth and i["attempt"] > auth["max_followups"]
                limit_note = ""
                if auth.get("cycle"):
                    from .goal_cycles import limit_reason, remaining, stop
                    limit_note = limit_reason(auth, i, remaining(self.db, g))
                    if limit_note:
                        stop(self.db, g, limit_note)
                        at_limit = True
                damaged = False
                if auth.get("verification_version") == 1 and any(v["kind"].startswith("artifact_") for v in a["criteria"]):
                    failed_checks, damaged = c.execute("""
                        SELECT count(DISTINCT CASE WHEN json_valid(e.message) THEN
                            CASE WHEN json_extract(e.message,'$.status')='contradicted' THEN e.job_id END END),
                            coalesce(max(NOT json_valid(e.message)),0)
                        FROM events e JOIN goal_attempts a ON a.job=e.job_id
                        WHERE a.goal=? AND a.name=? AND e.kind GLOB 'goal_check_[0-9]*'
                        """,(g,a["id"])).fetchone()
                    at_limit = at_limit or failed_checks >= 3
                state = "stalled" if damaged or at_limit or auth.get("one_attempt") or i["cause"] == cause else "followup"
                if damaged:
                    detail = "Historial de comprobación incompleto: "
                elif at_limit:
                    detail = limit_note + " " if limit_note else "Límite de continuaciones alcanzado: "
                elif state == "stalled":
                    detail = "Sin avance nuevo: "
                else:
                    detail = "Falta comprobar: "
                c.execute(
                    "UPDATE goal_items SET state=?,cause=?,result=?,note=? WHERE goal=? AND name=?",
                    (
                        state,
                        cause,
                        enc(proof),
                        detail + ", ".join(missing),
                        g,
                        a["id"],
                    ),
                )
                return
            auth = json.loads(q["authority"])
            if not rechecked and i["attempt"] > 1 and auth.get("max_followups") == 1:
                interventions = c.execute(
                    "SELECT 1 FROM goal_attempts a JOIN events e ON e.job_id=a.job WHERE a.goal=? AND a.name=? "
                    "AND e.kind IN ('supervision_manual_continuation','acp_permission_allowed_once','acp_permission_denied') LIMIT 1",
                    (g, a["id"])).fetchone()
                if not interventions and not auth.get("one_attempt"):
                    self.db.event(jid, "supervision_auto_completed", "Criterios comprobados tras el seguimiento automático.", c)
            event = dict(
                project=q["project"],
                goal=g,
                item=a["id"],
                work_branch=auth.get("work_branch", ""),
                revision=q["revision"],
                job=rechecked[1] if rechecked else jid,
                head=head,
                destination=auth["destination"],
                owner=auth["owner"],
                proof=digest(proof),
            )
            eid = digest(event)
            c.execute(
                "INSERT OR IGNORE INTO goal_deliveries(id,goal,item,revision,owner,destination,channel,payload) VALUES(?,?,?,?,?,?,?,?)",
                (
                    eid,
                    g,
                    a["id"],
                    q["revision"],
                    auth["owner"],
                    auth["destination"],
                    auth["channel"],
                    enc(event),
                ),
            )
            if not auth["owner"] and not auth["destination"]:
                c.execute(
                    "UPDATE goal_deliveries SET state='not_required' WHERE id=?", (eid,)
                )
            c.execute(
                "UPDATE goal_items SET state='verified',result=?,note='Criterios comprobados' WHERE goal=? AND name=?",
                (enc(proof), g, a["id"]),
            )

            return True

    def packages(self, q):
        """Latest verified delivery for each downloadable path, with its byte-bound trial."""
        auth = json.loads(q["authority"])
        workflow = auth.get("workflow") or {}
        if not auth.get("new_checkout") or auth.get("destination") or auth.get("owner"):
            return []
        from .goal_checks import within
        rows = {i["name"]: i for i in self.items(q["id"])}
        packages = {}
        for task in json.loads(q["plan"]):
            item = rows.get(task["id"])
            for index, rule in enumerate(task["criteria"]):
                if task.get("checks") and rule.get("text") == "phase_observation":
                    rel = workflow["source"]
                    packages.pop(rel, None)
                    if item and item["state"] == "verified":
                        proof = json.loads(item["result"]).get(str(index), {})
                        if (proof.get("status") == "met" and proof.get("job") == item["job"]
                                and proof.get("criterion") == digest(rule) and proof.get("functional_checks")
                                and re.fullmatch("[0-9a-f]{64}", proof.get("source_sha256",""))):
                            sha = proof["source_sha256"]
                            trial = self.db.one("SELECT outcome, observed FROM goal_package_trials WHERE goal=? AND path=? AND sha256=?", (q["id"],rel,sha))
                            packages[rel] = dict(checkout=True, executor_tested=True, item=item["name"],index=index,
                                                 path=rel,job=item["job"],sha=sha,outcome=trial[0] if trial else "",
                                                 observed=trial[1] if trial else "")
                    continue
                if rule["kind"] != "artifact_test" or rule["text"] != "zip_package":
                    continue
                rel = rule["path"]
                if not within(rel, auth.get("allowed_paths", [])):
                    continue
                packages.pop(rel, None)
                if not item or item["state"] != "verified":
                    continue
                proof = json.loads(item["result"]).get(str(index), {})
                if (proof.get("status") != "met" or proof.get("job") != item["job"]
                        or proof.get("criterion") != digest(rule) or proof.get("source") != rel
                        or not re.fullmatch("[0-9a-f]{64}", proof.get("sha256", ""))):
                    continue
                trial = self.db.one("SELECT outcome, observed FROM goal_package_trials WHERE goal=? AND path=? AND sha256=?",
                                    (q["id"], rel, proof["sha256"]))
                checks = json.loads(item["result"]).values()
                executor_tested = bool(auth.get("workflow")) and any(
                    x.get("package_sha256")==proof["sha256"] and x.get("status")=="met"
                    and x.get("job")==item["job"] and x.get("evidence_sha256") for x in checks)
                packages[rel] = dict(executor_tested=executor_tested,item=item["name"], index=index, path=rel, job=item["job"], sha=proof["sha256"],
                                     outcome=trial["outcome"] if trial else "", observed=trial["observed"] if trial else "")
        return list(packages.values())

    def needs_package_trial(self, q):
        workflow = json.loads(q["authority"]).get("workflow") or {}
        return any(p["outcome"] != "passed" and
                   (p["outcome"] == "failed" or not p["executor_tested"] or workflow.get("destination_test"))
                   for p in self.packages(q))

    def package_trial(self, g, rev, actor, job, sha, rel, outcome, observed, extra_scenarios=""):
        observed = line(observed, 3000)
        need(outcome in ("passed", "failed"), "Resultado de prueba no válido.")
        with self.db.tx() as c:
            q = self.get(g)
            need(actor == q["created_by"] and not q["paused"], "Sólo el responsable puede registrar esta prueba.")
            need(q["revision"] == rev and q["state"] in ("functional", "complete", "await_accept"),
                 "La entrega cambió. Revisa la ficha actual.")
            packages = self.packages(q)
            package = next((p for p in packages if (p["job"],p["sha"],p["path"]) == (job,sha,rel)), None)
            need(package and not package["outcome"], "El paquete cambió o ya tiene una prueba registrada.")
            workflow = json.loads(q["authority"]).get("workflow")
            need(not extra_scenarios.strip() or (outcome == "failed" and workflow and workflow.get("package")),
                 "Añade recorridos sólo al registrar un fallo de un ZIP con pruebas por fases.")
            c.execute("INSERT INTO goal_package_trials VALUES(?,?,?,?,?,?,?,?)",
                      (g,rel,sha,job,outcome,observed,actor,time.time()))
            self.db.event(job,"goal_package_trial",enc(dict(outcome=outcome,sha256=sha,observed=observed)),c)
            if outcome == "passed":
                if all(p is package or p["outcome"] == "passed" for p in packages):
                    state = "await_accept" if json.loads(q["authority"]).get("human") else "complete"
                    c.execute("UPDATE goals SET state=?,note=? WHERE id=?", (state,"Prueba funcional registrada.",g))
                return
            plan = json.loads(q["plan"])
            original = next(t for t in plan if t["id"] == package["item"])
            card = dict(id="F"+secrets.token_hex(5),title="Corregir la entrega de "+rel,
                        after=[t["id"] for t in plan if not any(t["id"] in n["after"] for n in plan)],
                        instructions=("Corrige el defecto reproducido del producto y entrega el paquete actualizado en "+rel+
                                      ". Observación del operador sobre el paquete anterior: "+observed+
                                      "\nContrasta la entrada real con la salida del paquete. Distingue pruebas controladas, "
                                      "pruebas con el proveedor real y comprobaciones pendientes en el equipo del usuario. "
                                      "No sustituyas el servicio o el contenido solicitado por una simulación. "
                                      "Mantén los requisitos y límites aprobados. Entrega en el checkout local sin commit ni integración Git."),
                        criteria=[original["criteria"][package["index"]]])
            if workflow:
                from .goal_phases import rules
                from .goal_phases import scenarios
                checks = list(original.get("scenarios", []))
                checks.extend(v.strip() for v in extra_scenarios.splitlines() if v.strip())
                if checks:
                    card["scenarios"] = scenarios(checks)
                if "checks" in original:
                    card["checks"] = original["checks"]
                    card["instructions"] = ("Corrige el fallo observado en la carpeta aprobada: "+observed+
                                            ". Repite las pruebas del objetivo sobre la versión corregida.")
                card["case"] = original["case"]
                card["criteria"] = rules(workflow,card)
            plan = manifest([*plan, card])
            self.check_files(plan, json.loads(q["authority"]))
            c.execute("INSERT INTO goal_items(goal,name,state) VALUES(?,?,'waiting')",(g,card["id"]))
            c.execute("UPDATE goals SET revision=revision+1,plan=?,state='active',note=? WHERE id=?",
                      (enc(plan),"Prueba funcional fallida. Se conserva la entrega anterior y se corrige el mismo objetivo.",g))

    def close(self, g, *, checkout=None):
        with self.db.tx() as c:
            q = self.get(g)
            its = self.items(g)
            if (
                q["state"] != "active"
                or q["paused"]
                or not its
                or any(i["state"] != "verified" for i in its)
            ):
                return
            auth = json.loads(q["authority"])
            if (auth["destination"] or auth["owner"]) and c.execute(
                "SELECT 1 FROM goal_deliveries WHERE goal=? AND state<>'integrated'",
                (g,),
            ).fetchone():
                return
            workflow = auth.get("workflow") or {}
            if workflow.get("source"):
                delivery = next(iter(self.packages(q)), None)
                from .goal_checkout import current_version
                match = bool(delivery and checkout and str(checkout) == auth.get("new_checkout")
                             and current_version(checkout, delivery) == "vigente" and delivery["outcome"] != "failed")
                if not match:
                    last = json.loads(q["plan"])[-1]["id"]
                    row = next(i for i in its if i["name"] == last)
                    note = CHECKOUT_CHANGED
                    again = not auth.get("one_attempt") and row["attempt"] <= auth.get("max_followups", 1) and note not in retained_causes(row["cause"])
                    c.execute("UPDATE goal_items SET state=?,cause=?,note=? WHERE goal=? AND name=? AND state='verified'",
                              ("followup" if again else "stalled",enc([note]),note,g,last))
                    return
            pending_trial = self.needs_package_trial(q)
            c.execute(
                "UPDATE goals SET state=? WHERE id=?",
                ("ready_review" if auth.get("cycle") else "functional" if pending_trial else "await_accept" if auth.get("human") else "complete", g),
            )
