"""Advance approved objectives on the existing clock, never on a GET."""

import hashlib
import json, logging, re, threading, time
from pathlib import Path
from .goals import retained_causes, Goals, CriterionError, GoalError, need, enc, digest, branch, line
from .goal_git import Mailbox, OID, identity, sha, scoped_head, git_proof, git, ancestor
from .goal_commit import requires_attachment, sha_criterion, commit_reference, retained_delivery, previous_text_commit, SCOPE_NOTE
from .goal_model import completion
from .goal_checks import RULES, event_message, observe
from .reviews import contains_secret

ELIGIBLE = """paused=0 AND (state IN ('planning','active') OR
    (state='draft' AND EXISTS (SELECT 1 FROM settings s WHERE s.key='goal-auto-armed:'||goals.id
        AND s.value=CAST(goals.revision AS TEXT))))"""
AUTO_PENDING = "Inicio autónomo pendiente del contraste de Gemma."

log = logging.getLogger(__name__)


class Runtime:
    def __init__(self, cfg, db, reviewer, remotes, *, call=None):
        self.cfg, self.db, self.reviewer, self.remotes = cfg, db, reviewer, remotes
        self.goals = Goals(db, cfg)
        remotes.goal_runtime = self
        from .goal_acp import GoalAcp
        self.new_acp = db.goal_acp = GoalAcp(self)
        self.call = call or completion
        self.lock = threading.Lock()
        self.wake_plan_reading = None
        self.next_reading_check = 0
        db.conn().execute("UPDATE goal_plan_audits SET state='unavailable' WHERE state IN ('working','checking')")
        self.due = {}
        self._thread = None
        db.conn().execute(
            "UPDATE goals SET state='plan_error',note='La planificación se interrumpió; revisa o vuelve a generar el borrador.' WHERE state='planning_call'"
        )
        # A local read-only review may be resumed from the terminal receipt; the attempt
        # marker below bounds calls even across restarts. The executor is never replayed.
        db.conn().execute("UPDATE goal_items SET state='running',note='Recuperando la revisión del recibo.' "
                          "WHERE state='checking' AND goal IN (SELECT id FROM goals WHERE "
                          "supervisor='gemma4-12b-qat' AND json_extract(authority,'$.verification_version')=1)")
        db.conn().execute(
            "UPDATE goal_items SET state='stalled',note='La revisión se interrumpió; concilia el intento registrado.' WHERE state='checking'"
        )

    def wake(self):
        if self.wake_plan_reading and time.monotonic() >= self.next_reading_check:
            from .plan_critique import PENDING
            self.next_reading_check = time.monotonic() + 5
            if self.db.one(PENDING, ("gemma4-12b-qat",time.time())):
                self.wake_plan_reading()
        if not self.lock.acquire(False):
            return
        try:
            if not self.db.one(
                "SELECT 1 FROM goals WHERE "+ELIGIBLE+" LIMIT 1"
            ):
                self.lock.release()
                return
            self._thread = threading.Thread(
                target=self._run, daemon=True, name="approved-goals"
            )
            self._thread.start()
        except BaseException:
            self.lock.release()
            raise

    def _run(self):
        try:
            self.tick()
        finally:
            self.db.discard_thread_connection()
            self.lock.release()

    def options(self):
        return [
            p
            for p in self.reviewer.store.profiles()
            if not p.get("archived") and p["mode"] == "completion"
        ]

    def bindings(self):
        out = []
        for m in self.remotes.list_machines():
            from .remote_web import observed_capabilities

            for p in observed_capabilities(m):
                for b in p["agents"]:
                    if (
                        b.get("dispatch_enabled")
                        and b.get("thread_id")
                        and "dispatch" in b["operations"]
                        and m["status"] == "ready"
                        and b["agent_id"] in m["agents"].get(p["project_id"], [])
                    ):
                        out.append(
                            {
                                "project": p["project_id"],
                                "machine": m["id"],
                                "agent": b["agent_id"],
                                "session": b["thread_id"],
                            }
                        )
        out.extend(dict(project=c.project_id, machine=c.machine_id, agent=c.agent_id,
                        session='', new_checkout=c.goal_new_checkout, new_launcher=c.acp,
                        work_branch=c.goal_new_branch) for c in self.new_acp.profiles.values())
        return out

    def repo(self, q):
        if q.get('new_checkout'):
            return Path(q['new_checkout'])
        if q.get('authority') and json.loads(q['authority']).get('new_checkout'):
            return Path(self.new_acp.config_for(q).goal_new_checkout)
        rt = self.remotes.local_runtime(q["machine"])
        if rt:
            need(
                rt.config.project_id == q["project"]
                and rt.config.agent_id == q["agent"]
                and rt.config.thread_id == q["session"],
                "El propietario del checkout ha cambiado.",
            )
            return Path(rt.config.project_path)
        return None

    def baseline(self, q):
        repo = self.repo(q)
        if not repo:
            return ""
        return sha(repo, "HEAD")

    def tick(self):
        if self.db.paused():
            return
        for row in self.db.rows(
            "SELECT * FROM goals WHERE "+ELIGIBLE+" ORDER BY created"
        ):
            q = dict(row)
            g = q["id"]
            try:
                if q["state"] == "draft":
                    self.start_reviewed(q)
                    continue
                if q["state"] == "planning":
                    with self.db.tx() as c:
                        if not c.execute(
                            "UPDATE goals SET state='planning_call' WHERE id=? AND state='planning'",
                            (g,),
                        ).rowcount:
                            continue
                    from .goal_planning import input_for
                    authority = json.loads(q["authority"])
                    payload = input_for(q["objective"], q["scope"], authority)
                    workflow = authority.get("workflow")
                    planner = authority.get("external_planner")
                    plan_goal = q
                    if planner:
                        need(planner["input_digest"] == digest(payload), "Cambió el contenido confirmado para el plan.")
                        plan_goal = dict(q, supervisor=planner["id"], profile_rev=planner["revision"], external_plan=True,
                                         external_tokens=planner["max_tokens"])
                    repair = (not planner and authority.get("verification_version") == 1 and
                              authority.get("provider") in (None, "ollama", "local_openai"))
                    rid = f"goal-plan:{g}:{q['revision']}"
                    rejected = None
                    for attempt in range(3 if repair else 1):
                        z = self.call(self.reviewer, plan_goal, "plan", payload,
                                      rid if not attempt else f"{rid}:repair:{attempt}")
                        try:
                            if workflow:
                                from .goal_phases import compile_plan
                                plan = compile_plan(z, workflow, (q["objective"], q["scope"]))
                            else:
                                need(isinstance(z, dict) and set(z) == {"tasks"}, "El perfil no devolvió un plan editable.")
                                plan = z["tasks"]
                            if rejected:
                                original, issue = rejected
                                replacement = next((t for t in plan if t.get("id")==issue.task), None)
                                need(replacement and len(replacement.get("criteria", []))==1,
                                     "La reparación debe devolver sólo el criterio señalado.")
                                candidate = replacement["criteria"][0]
                                need(candidate.get("kind")==issue.criterion["kind"] and
                                     candidate.get("label")==issue.criterion["label"] and
                                     candidate.get("path")==issue.criterion.get("path"),
                                     "La reparación debe conservar la regla, la ruta y el requisito.")
                                plan = original
                                next(t for t in plan if t["id"]==issue.task)["criteria"][issue.index] = candidate
                                rejected = None
                            # Keep the authorization tied to a machine-generated revision. Editing it
                            # clears the marker through Goals.save. Both writes commit together.
                            with self.db.tx() as tx:
                                revision = self.goals.save(g, q["revision"], plan, auto=True)
                                if json.loads(self.goals.get(g)["authority"]).get("autonomy") == "yolo":
                                    issues = self.goals.approval_issues(plan, authority)
                                    if issues:
                                        tx.execute("UPDATE goals SET note=? WHERE id=?",("Inicio autónomo detenido. "+" ".join(issues),g))
                                        break
                                    tx.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                                               ("goal-auto-armed:"+g,str(revision)))
                                    tx.execute("UPDATE goals SET note=? WHERE id=? AND revision=? AND state='draft'",
                                               (AUTO_PENDING,g,revision))
                            break
                        except GoalError as exc:
                            if not repair or attempt == 2:
                                raise
                            fresh = self.goals.get(g)
                            if fresh["paused"] or fresh["state"] != "planning_call" or self.db.paused():
                                raise
                            payload["corrección"] = str(exc)
                            if isinstance(exc, CriterionError) and not workflow:
                                rejected = (plan,exc)
                                payload["criterio_a_corregir"] = dict(tarea=exc.task, regla=exc.criterion,
                                    instrucción="Devuelve sólo esta tarjeta y este criterio. Conserva su tipo, etiqueta y ruta.")
                                continue
                            if isinstance(z, dict) and isinstance(z.get("tasks"),list):
                                payload["orden_rechazado"] = [
                                    {"id":step["id"], "requisitos_previos":step["after"]}
                                    for step in z["tasks"][:32] if isinstance(step,dict) and
                                    isinstance(step.get("id"),str) and re.fullmatch(r"[A-Za-z0-9_-]{1,40}",step["id"]) and
                                    isinstance(step.get("after"),list) and len(step["after"])<=32 and
                                    all(isinstance(v,str) and re.fullmatch(r"[A-Za-z0-9_-]{1,40}",v) for v in step["after"])]
                    continue
                self.active(q)
            except Exception as exc:
                msg = (
                    str(exc)
                    if isinstance(exc, GoalError)
                    else "No se pudo verificar la operación; se conserva el estado sin repetir envíos inciertos."
                )
                if q["state"] == "planning":
                    self.db.conn().execute(
                        "UPDATE goals SET state='plan_error',note=? WHERE id=? AND state='planning_call'",
                        (msg, g),
                    )
                else:
                    self.db.conn().execute(
                        "UPDATE goals SET note=? WHERE id=? AND note<>?", (msg, g, msg)
                    )

    def start_reviewed(self, q):
        from .plan_critique import reading
        if self.extend_delivery_checks(q):
            return
        with self.db.tx() as tx:
            current = self.goals.get(q["id"])
            armed = "goal-auto-armed:"+q["id"]
            match = tx.execute("SELECT 1 FROM settings WHERE key=? AND value=?", (armed,str(q["revision"]))).fetchone()
            if (not match or current["revision"] != q["revision"] or current["state"] != "draft"
                    or current["paused"] or self.db.paused() or json.loads(current["authority"]).get("autonomy") != "yolo"):
                return
            audit = reading(self.db,current)
            if audit and audit["state"] in ("pending","busy","working","checking","challenge") and self.reviewer.allow_calls:
                return
            tx.execute("DELETE FROM settings WHERE key=?", (armed,))
            if not audit or audit["state"] != "ready" or not self.reviewer.allow_calls:
                reason = "Gemma no pudo completar el contraste de esta revisión."
            elif audit["findings"]:
                # Add only the operator's verbatim requirement to the relevant task. The
                # critic's free-form replacement never becomes an executable instruction.
                key = "goal-yolo-clarification:"+q["id"]
                plan = json.loads(current["plan"])
                covered = {card["id"]:card for card in plan}
                revised = False
                if not self.db.one("SELECT 1 FROM settings WHERE key=?", (key,)):
                    for finding in audit["findings"]:
                        card = covered.get(finding["target"].partition(".")[0])
                        quote = finding["requirement"]
                        if (card and quote and quote not in card["instructions"] and
                                any(quote in current[field] for field in ("objective","scope"))):
                            addition = "\nRequisito original que debe quedar demostrado: "+quote
                            if len((card["instructions"]+addition).encode())<=31000:
                                card["instructions"] += addition
                                revised = True
                if revised:
                    rev = self.goals.save(q["id"],q["revision"],plan,auto=True)
                    tx.execute("INSERT INTO settings(key,value) VALUES(?,?)",(key,enc({"previous":q["revision"],"revision":rev})))
                    tx.execute("INSERT INTO settings(key,value) VALUES(?,?)",(armed,str(rev)))
                    tx.execute("UPDATE goals SET note=? WHERE id=?",(AUTO_PENDING,q["id"]))
                    return
                reason = "El contraste conserva una objeción material. Revisa las propuestas en esta ficha."
            else:
                try:
                    self.goals.approve(q["id"],q["revision"])
                except GoalError as exc:
                    reason = str(exc)
                else:
                    self.db.event(None,"goal_auto_started",enc(dict(goal=q["id"], revision=q["revision"],
                                  plan_sha256=digest(json.loads(q["plan"])), by=current["created_by"])),tx)
                    return
            tx.execute("UPDATE goals SET note=? WHERE id=?", ("Inicio autónomo detenido. "+reason,q["id"]))

    @staticmethod
    def setup_correction(q, audit):
        """Resolve a review proposal using only a setup already present for the same measurement request."""
        from .goal_checkout import FIELDS
        findings = (audit or {}).get("findings", [])
        if len(findings) != 1 or not findings[0]["target"].startswith("deliver.C"):
            return None
        finding = findings[0]
        try:
            proposal = json.loads(finding.get("replacement", ""))
        except (TypeError, ValueError):
            return None
        if not isinstance(proposal, dict) or set(proposal) != set(FIELDS) or proposal["kind"] != "browser_text":
            return None
        ref = finding["requirement"]
        if not ref or proposal["reference"] != ref or not any(ref in q[k] for k in ("scope", "objective")):
            return None
        if ref in (json.loads(q["authority"]).get("workflow") or {}).get("required_scenarios", []):
            return None  # A journey explicitly fixed by the operator is immutable here.
        checks = next((c["checks"] for c in json.loads(q["plan"]) if c["id"] == "deliver" and c.get("checks")), [])
        matches = [i for i, c in enumerate(checks) if all(c[k] == proposal[k] for k in FIELDS if k != "input")]
        if len(matches) != 1:
            return None
        index = matches[0]
        current = checks[index]
        for other in checks:
            if (other["input"] != current["input"] and other["target"] != current["target"]
                    and all(other[k] == current[k] for k in ("action", "kind", "reference"))
                    and proposal["input"] in (other["input"], other["input"] + " → " + other["action"])):
                return index, other["input"]
        return None

    def can_resume_check_repair(self, q):
        from .plan_critique import reading
        auth = json.loads(q["authority"])
        if (q["state"] != "draft" or q["paused"] or self.db.paused() or not self.reviewer.allow_calls
                or auth.get("autonomy") != "yolo" or not (auth.get("workflow") or {}).get("source")
                or q["supervisor"] != "gemma4-12b-qat" or auth.get("provider") != "local_openai"
                or not q["note"].startswith("Inicio autónomo detenido.")
                or self.db.one("SELECT 1 FROM settings WHERE key=?", ("goal-auto-armed:"+q["id"],))):
            return False
        audit = reading(self.db,q)
        if audit and audit["state"] == "ready" and self.setup_correction(q, audit):
            return not self.db.one("SELECT 1 FROM settings WHERE key=?", ("goal-yolo-setup-repair:"+q["id"],))
        return bool(not self.db.one("SELECT 1 FROM settings WHERE key=?", ("goal-yolo-check-repair:"+q["id"],))
                    and audit and audit["state"]=="ready" and
                    any(f["target"].partition(".")[0]=="deliver" for f in audit["findings"]) and
                    any(t["id"]=="deliver" and 0<len(t.get("checks",[]))<8 for t in json.loads(q["plan"])))

    def extend_delivery_checks(self, q):
        """Repair a disputed delivery check on the armed revision before any dispatch."""
        from .goal_checkout import contracts
        from .goal_planning import input_for
        from .plan_critique import reading

        g, rev = q["id"], q["revision"]
        auth = json.loads(q["authority"])
        if (auth.get("autonomy") != "yolo" or not (auth.get("workflow") or {}).get("source")
                or q["supervisor"] != "gemma4-12b-qat" or auth.get("provider") != "local_openai"
                or not self.reviewer.allow_calls):
            return False
        audit = reading(self.db, q)
        gaps = [f for f in (audit or {}).get("findings", []) if f["target"].partition(".")[0]=="deliver"]
        if not gaps:
            return False
        plan = json.loads(q["plan"])
        card = next((c for c in plan if c["id"]=="deliver"), None)
        if not card or not card.get("checks"):
            return False
        claimed = "goal-yolo-check-repair:"+g
        armed = "goal-auto-armed:"+g
        def eligible(tx):
            fresh = self.goals.get(g)
            return (fresh["revision"]==rev and fresh["state"]=="draft" and not fresh["paused"]
                    and not self.db.paused() and json.loads(fresh["authority"]).get("autonomy")=="yolo"
                    and tx.execute("SELECT 1 FROM settings WHERE key=? AND value=?", (armed,str(rev))).fetchone())
        with self.db.tx() as tx:
            if not eligible(tx):
                return False
            setup = self.setup_correction(q, audit)
            setup_key = "goal-yolo-setup-repair:"+g
            if setup and not tx.execute("SELECT 1 FROM settings WHERE key=?", (setup_key,)).fetchone():
                index, new_input = setup
                before = card["checks"][index]["input"]
                card["checks"][index]["input"] = new_input
                card["checks"] = contracts(card["checks"])
                seq = self.goals.save(g, rev, plan, auto=True)
                record = dict(previous=rev, revision=seq, check=index+1, before=before, after=new_input,
                              findings=gaps)
                tx.execute("INSERT INTO settings(key,value) VALUES(?,?)", (setup_key, enc(record)))
                tx.execute("UPDATE settings SET value=? WHERE key=?", (str(seq),armed))
                tx.execute("UPDATE goals SET note=? WHERE id=?", (AUTO_PENDING,g))
                self.db.event(None,"goal_plan_check_setup_corrected",enc(dict(goal=g,revision=seq,check=index+1)),tx)
                return True
            if len(card["checks"]) >= 8:
                return False
            previous = tx.execute("SELECT value FROM settings WHERE key=?", (claimed,)).fetchone()
            depth = 1
            if previous:
                last = json.loads(previous[0])
                if not isinstance(last,dict) or last.get("revision") != rev or last.get("round") != 1:
                    return False
                depth = 2
            tx.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (claimed,str(rev)))
        payload = input_for(q["objective"],q["scope"],auth)
        payload.update(checks_to_extend=card["checks"], requisitos_señalados=[f["requirement"] for f in gaps])
        payload["medición_pendiente"] = [f["risk"] for f in gaps]
        try:
            result = self.call(self.reviewer,q,"plan",payload,f"goal-plan:{g}:{rev}:extend-checks")
            rows = result["checks"]
            need(isinstance(rows, list) and 1 <= len(rows) <= 4, "Faltan las pruebas adicionales.")
            sources = [q["objective"], q["scope"], *auth["workflow"].get("required_scenarios", [])]
            cited = [f["requirement"] for f in gaps if any(f["requirement"] in s for s in sources)]

            def operation(check):
                return tuple(" ".join(check[k].split()) for k in ("kind","input","action","target","expected"))

            known = {operation(c) for c in card["checks"]}
            additions = []
            for row in rows:
                try:
                    check, = contracts([row])
                except GoalError:
                    continue
                quote = check["reference"]
                identity = operation(check)
                if len(quote) >= 6 and any(quote in r for r in cited) and identity not in known:
                    additions.append(check)
                    known.add(identity)
            need(additions, "La reparación repitió las pruebas existentes.")
            card["checks"] = contracts(card["checks"] + additions)
            with self.db.tx() as tx:
                if not eligible(tx):
                    return True
                seq = self.goals.save(g,rev,plan,auto=True)
                tx.execute("UPDATE settings SET value=? WHERE key=?", (str(seq),armed))
                tx.execute("UPDATE settings SET value=? WHERE key=?", (enc(dict(revision=seq,round=depth,
                           findings=audit["findings"],original_count=len(card["checks"])-len(additions))),claimed))
                tx.execute("UPDATE goals SET note=? WHERE id=?", (AUTO_PENDING,g))
                self.db.event(None,"goal_plan_checks_extended",enc(dict(goal=g,revision=seq,previous=rev,
                              added=len(additions))),tx)
            return True
        except (GoalError, KeyError, ValueError, TypeError):
            # Keep the original draft, audit and ordinary clarification path.
            return False

    def active(self, q):
        g = q["id"]
        cycle = json.loads(q["authority"]).get("cycle")
        definitions = {a["id"]: a for a in json.loads(q["plan"])}
        # Reconcile existing receipts first; one unavailable binding must not stop
        # disjoint cards or the ordinary dispatcher.
        for i in sorted(self.goals.items(g), key=lambda it: it["state"] != "running"):
            a = definitions[i["name"]]
            try:
                if not cycle and i["state"] in ("stalled","followup") and retained_delivery(self,q,i,a):
                    continue
                if i["state"] == "running":
                    self.assess(q, i, a)
                elif i["state"] == "stalled" and not cycle:
                    from .goal_recovery import terminal_retry
                    if self.retry_citation_review(q, i, a):
                        continue
                    if not self.new_acp.auto_setup(q, i):
                        terminal_retry(self, q, i)
                elif i["state"] in ("waiting", "followup"):
                    if any(
                        p["name"] in a["after"] and p["state"] != "verified"
                        for p in self.goals.items(g)
                    ):
                        continue
                    self.admit(q, i, a)
            except Exception as exc:
                note = (
                    str(exc)
                    if isinstance(exc, GoalError)
                    else "Destino o comprobación no disponible. Se conserva el intento; no se duplica el envío."
                )
                self.db.conn().execute(
                    "UPDATE goal_items SET note=? WHERE goal=? AND name=? AND note<>?",
                    (note, g, a["id"], note),
                )
        for d in self.db.rows(
            "SELECT * FROM goal_deliveries WHERE goal=? AND state<>'integrated'", (g,)
        ):
            if d["channel"] == "git" and time.monotonic() >= self.due.get(d["id"], 0):
                self.due[d["id"]] = time.monotonic() + 30
                self.deliver(q, dict(d))
        auth = json.loads(q["authority"])
        self.goals.close(g, checkout=self.repo(q) if (auth.get("workflow") or {}).get("source") else None)

    def retry_citation_review(self, q, item, task):
        # Regrade once after upgrading the verifier, on the original successful receipt only.
        scope_review = item["note"] == SCOPE_NOTE
        if scope_review:
            if not previous_text_commit(self, q, item, task):
                return False
        elif (not item["note"].startswith("Gemma declaró el criterio cumplido pero no aportó una cita")
              or json.loads(q["authority"]).get("verification_version") != 1
              or q["supervisor"] != "gemma4-12b-qat" or not q["session"]
              or not any(c["kind"] == "answer" for c in task["criteria"])):
            return False
        kinds = {c["kind"] for c in task["criteria"]}
        if not scope_review and kinds != {"answer"} and not (
                kinds == {"answer", "receipt"} and json.loads(q["authority"]).get("new_checkout")):
            return False
        marker = "goal_text_scope_recheck" if scope_review else "goal_citation_upgrade"
        jid = item["job"]
        with self.db.tx() as tx:
            if tx.execute("SELECT 1 FROM events WHERE job_id=? AND kind=?", (jid, marker)).fetchone():
                return False
            changed = tx.execute("UPDATE goal_items SET state='running',note='Releyendo las citas del mismo recibo.' "
                                 "WHERE goal=? AND name=? AND job=? AND state='stalled' AND note=? "
                                 "AND EXISTS(SELECT 1 FROM jobs WHERE id=? AND status='succeeded')",
                                 (q["id"], item["name"], jid, item["note"], jid))
            if changed.rowcount:
                self.db.event(jid, marker, "Se conserva el intento original.", tx)
            return bool(changed.rowcount)

    def admit(self, q, i, a):
        cycle = json.loads(q["authority"]).get("cycle")
        if cycle:
            from .goal_cycles import start_version
            start_version(self.db, q, self.repo(q), cycle)
        brief = {
            "project_id": q["project"],
            "agent_id": q["agent"],
            "thread_id": q["session"],
            "title": a["title"],
            "instructions": a["instructions"],
            "criteria": [v["label"] for v in a["criteria"]],
        }
        repo = self.repo(q)
        auth = json.loads(q["authority"])
        if auth.get('new_checkout'):
            if self.new_acp.blocked(q):
                return  # the goal page shows the native operator step
            if not q['session'] and self.db.one('SELECT 1 FROM goal_attempts WHERE goal=?', (q['id'],)):
                return  # an existing first-use attempt owns the only session/new
            target = dict(mode='goal_acp', goal=q['id'], machine=q['machine'], session=q['session'])
        else:
            target = self.remotes._submission(q["machine"], brief, active=True)
        if auth.get("ordinary_job"):
            original = self.db.job(auth["ordinary_job"])
            current_task = self.db.task(original["task_id"])
            need(current_task["revision"] == original["task_revision"], "La tarea tiene otra revisión; revisa la continuación.")
            newer = self.db.one("SELECT 1 FROM jobs WHERE task_id=? AND created_at>? AND id<>? LIMIT 1",
                                (original["task_id"],self.db.job(i["job"])["created_at"],i["job"]))
            need(not newer, "Ya se admitió otro intento de esta tarea; concilia antes de continuar.")
            original_target = json.loads(original["target_json"])
            need(original["task_id"] == i["task"] and all(original_target.get(key) == target.get(key)
                 for key in ("machine_id","thread_id","project_id","agent_id")),
                 "El destino original cambió.")
            target["remote_dependencies"] = original_target.get("remote_dependencies", [])
            if "source_channel" in original_target:
                target["supervised_git_origin"] = original["id"]
                guard = self.remotes.git_channel_guard
                need(guard and guard(original_target["source_channel"])[0], "El canal Git original está detenido o requiere conciliación.")
        if auth.get("work_branch"):
            need(
                repo and identity(repo)[1] == auth["work_branch"],
                "La rama del ejecutor no es la aprobada; no se despacha.",
            )
        need(
            not any(c["kind"].startswith("git_") for c in a["criteria"]) or repo,
            "No hay un checkout verificable para los criterios Git.",
        )
        # Reuse the first base for follow-ups: evidence may refer to a corrected or earlier commit.
        first = self.db.one(
            "SELECT base FROM goal_attempts WHERE goal=? AND name=? ORDER BY rowid LIMIT 1",
            (q["id"], a["id"]),
        )
        base = first["base"] if first else self.baseline(q)
        cause = (
            (
                "Aporta o corrige sólo estos criterios pendientes: "
                + ", ".join(retained_causes(i["cause"]))
            )
            if i["cause"]
            else ""
        )
        if cause and not auth.get("cycle") and (auth.get('new_checkout') or auth.get("ordinary_job")):
            from .goal_recovery import supervised_next
            advice=supervised_next(self,q,i,a)
            if advice: cause += "\nSiguiente paso de recuperación: " + advice
        return self.goals.dispatch(q["id"], a, i, target, base, cause)

    def prior_text(self, q, item, job, criteria):
        """Keep independently attributable text already delivered in this same revision."""
        if item["attempt"] <= 1:
            return {}
        retained = {}
        for index, proof in json.loads(item["result"] or "{}").items():
            if not index.isdecimal() or int(index) >= len(criteria) or not isinstance(proof, dict):
                continue
            criterion = criteria[int(index)]
            if criterion["kind"] not in ("receipt_text", "answer") or proof.get("criterion") != digest(criterion):
                continue
            previous = self.db.one(
                "SELECT j.* FROM goal_attempts a JOIN jobs j ON j.id=a.job "
                "WHERE a.goal=? AND a.name=? AND j.id=? AND j.task_id=? AND j.task_revision=? "
                "AND j.id<>? AND j.status IN ('succeeded','failed')",
                (q["id"], item["name"], proof.get("job"), job["task_id"], job["task_revision"], job["id"]))
            if not previous:
                continue
            if json.loads(q["authority"]).get("new_checkout"):
                ev = json.loads(previous["result_json"] or "{}").get("native_evidence") or {}
                if (ev.get("id") != "acp:"+previous["id"] or not isinstance(ev.get("content"), str)
                        or hashlib.sha256(ev["content"].encode()).hexdigest() != proof.get("receipt")
                        or ev.get("sha256") != proof["receipt"]):
                    continue
                content = json.loads(ev["content"])
                if (content.get("dispatch_id") != previous["id"] or content.get("session_id") != q["session"]
                        or content.get("backend") != "antigravity" or content.get("source") != "acp_agent_report"):
                    continue
                evidence = [ev]
            else:
                remote = self.remotes.queued_remote_job(q["machine"], previous["id"])
                if not remote or remote.get("primary_job_id") != previous["id"]:
                    continue
                closure = self.remotes._closures().get(remote["id"]) or {}
                if not closure.get("integrity") or closure.get("receipt_sha256") != proof.get("receipt"):
                    continue
                receipt = closure.get("receipt") or {}
                ident = receipt.get("identity") or {}
                if not (ident == remote["identity"] and ident.get("thread_id") == q["session"]
                        and ident.get("task_id") == job["task_id"] and ident.get("agent_id") == q["agent"]
                        and ident.get("project_id") == q["project"] and ident.get("machine_id") == q["machine"]
                        and receipt.get("receipt_id") == (remote.get("result") or {}).get("receipt_id")):
                    continue
                evidence = receipt["evidence"]
            for ev in evidence:
                if ev.get("id") != (proof.get("source") or proof.get("id")) or ev.get("kind") != "result":
                    continue
                report = json.loads(ev["content"])
                literal = proof.get("text") if criterion["kind"] == "receipt_text" else proof.get("quote")
                if (isinstance(literal, str) and literal and
                        (literal == criterion["text"] if criterion["kind"] == "receipt_text" else len(literal.strip()) >= 12)
                        and report.get("source") in ("acp_agent_report","native_agent_report")
                        and literal in report["report"]["summary"]):
                    retained[index] = proof
        return retained

    def earlier_answer(self, q, i, a):
        """Candidate for explicit receipt-only review after a failed preflight."""
        auth = json.loads(q['authority'])
        if not (auth.get('single_plan') and auth.get('new_checkout') and not auth.get('destination')
                and not q['paused'] and q['state'] == 'active' and i['state'] == 'stalled'
                and i['attempt'] == 2 and q['session'] and all(c['kind']=='answer' for c in a['criteria'])):
            return None
        return self.db.one(
            "SELECT p.* FROM jobs j JOIN goal_attempts a ON a.goal=? AND a.name=? "
            "JOIN jobs p ON p.id=a.job AND p.task_id=j.task_id AND p.task_revision=j.task_revision "
            "WHERE j.id=? AND j.status='error' AND p.status='succeeded' AND p.created_at<j.created_at",
            (q['id'],i['name'],i['job']))

    def review_earlier_answer(self,q,i,a):
        from .task_supervision import available
        old = self.earlier_answer(q,i,a)
        need(old and available(self,q), 'Falta un recibo anterior elegible o el supervisor local está ocupado.')
        current = self.db.job(i['job'])
        _,cfg,target = self.new_acp.context(current)
        last = self.new_acp.executor(cfg)._row(current['id'])
        need(last and target['session']==q['session']==last['session'] and last['state']=='PRE_SEND_REJECTED'
             and last['launcher']==cfg.acp and last['cwd']==cfg.goal_new_checkout
             and json.loads(last['result_json']).get('code') in ('acp_eof','acp_timeout'),
             'La continuación no tiene un rechazo anterior al prompt en la misma sesión.')
        closure = self.new_acp.reconcile(q,old)
        ev, = closure['receipt']['evidence']
        summary = json.loads(ev['content'])['report']['summary']
        evidence = [dict(id=ev['id'],kind='result',content=summary)]
        questions = [dict(index=n,criterion=c['label']) for n,c in enumerate(a['criteria'])]
        rid = 'goal-text-recheck:'+i['job']+':'+closure['receipt_sha256']
        decision = self.call(self.reviewer,q,'evidence',dict(evidence=evidence,criteria=questions),rid)
        rows = decision.get('items',[])
        need(len(rows)==len(questions) and all(type(v.get('index')) is int for v in rows)
             and {v['index'] for v in rows}==set(range(len(rows))), 'La revisión no cubre todos los criterios.')
        proof = {}
        for v in rows:
            n=v['index']
            need(v.get('status')=='met' and v.get('source')==ev['id'] and isinstance(v.get('quote'),str)
                 and len(v['quote'].strip())>=12 and v['quote'] in summary, 'Faltan pruebas de la entrega original.')
            proof[str(n)] = dict(kind='texto del agente',job=old['id'],id=ev['id'],quote=v['quote'],
                                 criterion=digest(a['criteria'][n]),receipt=closure['receipt_sha256'])
        retained = self.prior_text(q,dict(i,result=enc(proof)),current,a['criteria'])
        need(retained==proof and self.goals.outcome(q['id'],a,i['job'],retained,[],'',
             rechecked=('stalled',old['id'])), 'El recibo o la tarjeta cambiaron.')
        self.goals.close(q['id'], checkout=self.repo(q) if (json.loads(q["authority"]).get("workflow") or {}).get("source") else None)

    def assess(self, q, i, a):
        j = self.db.job(i["job"])
        need(j, "No se puede conciliar el encargo original.")
        closure = None
        if json.loads(q['authority']).get('new_checkout') and j['status'] != 'cancelled':
            closure = self.new_acp.reconcile(q, j)
            # First-use reconciliation may have just bound the real provider ID.
            q = self.goals.get(q['id'])
            j = self.db.job(j['id'])
        if j["status"] not in ("succeeded", "failed", "cancelled", "error"):
            return
        if j["status"] in ("cancelled", "error"):
            self.db.conn().execute(
                "UPDATE goal_items SET state='stalled',note=? WHERE job=?",
                (j["status_detail"] if self.db.one("SELECT 1 FROM events WHERE job_id=? AND kind='acp_prompt_unsent'",
                                                   (j["id"],)) else 'Ejecución cancelada o con error; no se reenvía.', j["id"]),
            )
            return
        if closure is None:
            rem = self.remotes.queued_remote_job(q["machine"], j["id"])
            need(
                rem
                and rem["identity"]["task_id"] == j["task_id"]
                and rem["identity"]["dispatch_id"] == rem["id"]
                and all(
                    rem["identity"][k] == q[v]
                    for k, v in [
                        ("project_id", "project"),
                        ("machine_id", "machine"),
                        ("agent_id", "agent"),
                        ("thread_id", "session"),
                    ]
                ),
                "Falta un retorno del ejecutor y sesión de este objetivo.",
            )
            closure = self.remotes._closures().get(rem["id"])
            rc = closure.get("receipt")
            need(
                closure["integrity"]
                and rc
                and rc["identity"] == rem["identity"]
                and rc["technical_status"] == j["status"]
                and rc["receipt_id"] == (rem.get("result") or {}).get("receipt_id"),
                "El recibo final no concuerda con el encargo; no se reenvía.",
            )
        else:
            rc = closure['receipt']
        base = self.db.one("SELECT base FROM goal_attempts WHERE job=?", (j["id"],))[
            "base"
        ]
        auth = json.loads(q["authority"])
        if auth.get("cycle"):
            from .goal_cycles import assess
            return assess(self, q, i, a, j, closure, base)
        repo = self.repo(q)
        if repo and auth.get("work_branch"):
            need(
                identity(repo)[1] == auth["work_branch"],
                "La rama entregada no es la aprobada.",
            )
        strict_commit = any(sha_criterion(c) for c in a["criteria"]) or (
            auth.get("destination") and any(c["kind"].startswith("artifact_") for c in a["criteria"]))
        sha_ref=commit_reference(repo,base,rc) if strict_commit and auth.get("work_branch") else None
        head = (sha_ref["head"] if sha_ref else "") if strict_commit else (scoped_head(repo, base, rc) if repo and base else "")
        proof = self.prior_text(q, i, j, a["criteria"])
        missing = []
        questions = []
        unavailable = []
        unsupported = []
        key = ('goal-check', j['id'])
        if time.monotonic() < self.due.get(key, 0):
            return
        for n, c in enumerate(a["criteria"]):
            if str(n) in proof:
                continue
            if c["kind"] in RULES:
                if c.get("text") == "phase_observation" and c["kind"] == "artifact_test":
                    from .goal_phases import observe as observe_phase
                    observed = observe_phase(repo,auth,a,c,q["id"], attempt=i["attempt"])
                else:
                    observed = observe(c, repo, auth, head if strict_commit else "", closure["receipt_sha256"])
                if (c["kind"] == "artifact_test" and c["text"] == "zip_package" and observed["status"] == "met"
                        and self.db.one("SELECT 1 FROM goal_package_trials WHERE goal=? AND path=? AND sha256=? AND outcome='failed'",
                                        (q["id"], c["path"], observed["sha256"]))):
                    observed.update(status="contradicted", observed="Son los mismos bytes del paquete que falló la prueba funcional.")
                event = dict(index=n, criterion=digest(c), job=j["id"], receipt=closure["receipt_sha256"], **observed)
                kind = f"goal_check_{n}"
                previous = self.db.one("SELECT message FROM events WHERE job_id=? AND kind=? ORDER BY id DESC LIMIT 1",
                                       (j["id"],kind))
                message = event_message(event)
                if not previous or previous[0] != message:
                    self.db.event(j["id"],kind,message)
                if observed.get("intervention"):
                    self.db.conn().execute("UPDATE goal_items SET state='stalled',note=? WHERE job=? AND state='running'",
                                           ("Falta una capacidad para esta prueba: "+observed["observed"],j["id"]))
                    return
                if observed['status'] == 'met':
                    proof[str(n)] = dict(kind='Comprobado por AIO', **event)
                elif observed['status'] == 'unknown':
                    unavailable.append(c['label'])
                else:
                    missing.append(c['label'] + ' — ' + observed['observed'])
                continue
            if sha_criterion(c):
                if sha_ref:proof[str(n)]={**sha_ref,"receipt":closure["receipt_sha256"]}
                else:missing.append(c["label"])
                continue
            if c["kind"] == "receipt_text":
                # A literal in the deliverable verifies the text, not a claim of
                # having run a test. Never search the fixed input or transport metadata.
                matches = []
                for ev in rc["evidence"]:
                    if ev["kind"] != "result":
                        continue
                    try:
                        rr = json.loads(ev["content"])
                        report = rr["report"]
                        if rr.get("source") in (
                            "acp_agent_report",
                            "native_agent_report",
                        ) and c["text"] in report.get("summary", ""):
                            matches.append(ev["id"])
                    except (KeyError, ValueError, TypeError):
                        continue
                if matches:
                    proof[str(n)] = {
                        "kind": "texto entregado", "job": j["id"], "criterion": digest(c),
                        "source": matches[0],
                        "text": c["text"],
                        "receipt": closure["receipt_sha256"],
                    }
                else:
                    missing.append(c["label"])
                continue
            if auth.get("new_checkout") and requires_attachment(c) and all(
                    ev["kind"] == "result" for ev in rc["evidence"]):
                # This ACP channel retains the agent's report, never an independent attachment.
                unsupported.append(c["label"])
                continue
            if c["kind"] in ("receipt", "answer"):
                questions.append({"index": n, "criterion": c["label"]})
                continue
            p = git_proof(repo, base, head, c) if repo else None
            if p:
                proof[str(n)] = p
            else:
                missing.append(c["label"])
        allowed = auth.get("allowed_paths", [])
        if head and allowed:
            raw = git(
                repo,
                "diff",
                "--no-renames",
                "--name-only",
                "-z",
                base,
                head,
                "--",
                binary=True,
            )
            names = [n.decode("utf-8") for n in raw.split(b"\x00") if n]
            if any(
                not any(n == p or n.startswith(p + "/") for p in allowed) for n in names
            ):
                if previous_text_commit(self, q, i, a) != head:
                    self.db.conn().execute("UPDATE goal_items SET state='stalled',note=? WHERE job=?",
                                           (SCOPE_NOTE, j["id"]))
                    return
                # An operator already continued this task after the previous receipt.
                # Grade only the current answer. Never export or integrate the rejected SHA.
                head = ""
                if not self.db.one("SELECT 1 FROM events WHERE job_id=? AND kind='goal_excluded_commit'", (j["id"],)):
                    self.db.event(j["id"], "goal_excluded_commit",
                                  "El commit anterior sigue fuera de alcance. Se comprueba sólo el texto del recibo.")
        if auth["destination"] and not head:
            missing.append(
                "Identificar el commit de entrega en la rama de trabajo aprobada."
            )
        if unavailable:
            self.due[key] = time.monotonic() + 30
            note = "Sin evidencia concluyente. AIO volverá a leer la fuente sin reenviar: " + ", ".join(unavailable)
            self.db.conn().execute("UPDATE goal_items SET note=? WHERE goal=? AND name=? AND job=? AND state='running' AND note<>?",
                                   (note,q['id'],i['name'],j['id'],note))
            return
        if questions and j["status"] == "failed":
            from .goal_recovery import diagnosis
            if diagnosis(self.db, q, i) == "report":
                # ACP retained a parser diagnostic, not a textual deliverable from the agent.
                missing.extend(v["criterion"] for v in questions)
                questions = []
        if questions:
            evidence = [
                {"id": v["id"], "kind": v["kind"], "content": v["content"]}
                for v in rc["evidence"]
                if v["kind"] in ("tests", "implementation", "result", "capture")
            ]
            text_ids = set()
            if any(a["criteria"][v["index"]]["kind"] == "answer" for v in questions):
                for source in evidence:
                    if source["kind"] == "result":
                        try:
                            value = json.loads(source["content"])
                            text = value["report"]["summary"]
                            if value["source"] in ("acp_agent_report", "native_agent_report") and isinstance(text, str):
                                source["content"] = text
                                text_ids.add(source["id"])
                        except (KeyError,TypeError,ValueError):
                            continue
            if (auth.get("ordinary_job") or auth.get("single_plan") or
                    (auth.get("verification_version") and q["supervisor"] == "gemma4-12b-qat")) and self.call is completion:
                from .task_supervision import available
                key = ("slot", j["id"])
                if time.monotonic() < self.due.get(key, 0):
                    return
                if not available(self, q):
                    self.due[key] = time.monotonic() + 30
                    self.db.conn().execute("UPDATE goal_items SET note=? WHERE job=? AND state='running' AND note<>?",
                        ("Esperando al perfil local para contrastar el recibo.", j["id"],
                         "Esperando al perfil local para contrastar el recibo."))
                    return
            local_retry = auth.get("verification_version") == 1 and q["supervisor"] == "gemma4-12b-qat"
            rid = "goal-review:" + j["id"] + ":" + closure["receipt_sha256"]
            review_input = {"criteria": questions, "evidence": evidence}
            if (local_retry and len(evidence) == 1 and evidence[0]["id"] in text_ids
                    and all(a["criteria"][v["index"]]["kind"] == "answer" for v in questions)):
                review_input["answer_source"] = evidence[0]["id"]
                review_input["task_context"] = {"título":a["title"], "instrucciones":a["instructions"]}
                rid += ":citas"
            with self.db.tx() as tx:
                if local_retry:
                    calls = tx.execute("SELECT at FROM events WHERE job_id=? AND kind='goal_local_review' AND message=? "
                                       "ORDER BY id",(j["id"],rid)).fetchall()
                    if len(calls) >= 2:
                        tx.execute("UPDATE goal_items SET state='stalled',note='Dos revisiones locales sin decisión fiable; se conserva el recibo.' "
                                   "WHERE job=? AND state='running'",(j["id"],))
                        return
                    if calls and time.time() < calls[-1][0] + 15:
                        return
                if not tx.execute("UPDATE goal_items SET state='checking' WHERE goal=? AND name=? AND job=? AND state='running'",
                                  (q["id"],a["id"],j["id"])).rowcount:
                    return
                if local_retry:
                    self.db.event(j["id"],"goal_local_review",rid,tx)
                    if calls:
                        rid += ":recheck"
            try:
                need(
                    not contains_secret(evidence),
                    "El recibo contiene datos protegidos; no se transmite.",
                )
                z = self.call(
                    self.reviewer,
                    q,
                    "evidence",
                    review_input,
                    rid,
                )
                rows = z.get("items")
                need(
                    isinstance(rows, list)
                    and len(rows) == len(questions)
                    and {v["index"] for v in rows} == {v["index"] for v in questions},
                    "Respuesta de revisión incompleta.",
                )
                er = {v["id"]: v for v in evidence}
                need(all(type(v["index"]) is int for v in rows), "Índice de criterio no válido.")
                for v in rows:
                    n = v["index"]
                    need(v.get("status") in ("met","missing","contradicted"), "Estado de revisión no válido.")
                    source = er.get(v.get("source"))
                    quote = v.get("quote")
                    if (
                        v.get("status") == "met"
                        and source
                        and isinstance(quote, str)
                        and len(quote.strip()) >= 12
                        and quote in source["content"]
                        and ((a["criteria"][n]["kind"] == "answer" and source["id"] in text_ids)
                             or (a["criteria"][n]["kind"] == "receipt" and source["kind"] != "result"))
                    ):
                        proof[str(n)] = {
                            "kind": "texto del agente" if a["criteria"][n]["kind"] == "answer" else "evidencia atribuida",
                            "job": j["id"], "criterion": digest(a["criteria"][n]),
                            "id": v["source"],
                            "quote": quote,
                            "receipt": closure["receipt_sha256"],
                        }
                    else:
                        need(not (v.get("status")=="met" and a["criteria"][n]["kind"]=="answer"),
                             "Gemma declaró el criterio cumplido pero no aportó una cita verificable.")
                        contradicted = (v.get("status") == "contradicted" and source and isinstance(quote,str)
                                        and len(quote.strip()) >= 12 and quote in source["content"])
                        message = {"index":n, "criterion":digest(a["criteria"][n]), "job":j["id"],
                                   "receipt":closure["receipt_sha256"], "status":"contradicted" if contradicted else "missing",
                                   "source":source["id"] if contradicted else "", "observed":quote[:400] if contradicted
                                   else "La evidencia aportada no sustenta el criterio.", "by":"Gemma"}
                        self.db.event(j["id"],f"goal_check_{n}",event_message(message))
                        missing.append(a["criteria"][n]["label"])
            except Exception:
                if local_retry and not calls:
                    self.db.conn().execute("UPDATE goal_items SET state='running',note='Revisión local inconclusa; se volverá a leer el mismo recibo.' "
                                           "WHERE job=? AND state='checking'",(j["id"],))
                    return
                self.db.conn().execute(
                    "UPDATE goal_items SET state='stalled',note='Revisión sin decisión fiable; conserva el intento y su recibo.' WHERE job=?",
                    (j["id"],),
                )
                raise
            self.db.conn().execute(
                "UPDATE goal_items SET state='running' WHERE job=? AND state='checking'",
                (j["id"],),
            )
        if j["status"] == "failed":
            from .goal_recovery import diagnosis, advise
            code=diagnosis(self.db,q,i)
            help_text=advise(code)
            if code in ("permission","interrupted","blocked"):
                self.db.conn().execute("UPDATE goal_items SET state='stalled',note=?,result=? "
                                       "WHERE goal=? AND name=? AND job=? AND state='running'",
                                       (help_text,enc(proof),q["id"],i["name"],j["id"]))
                return
            if (auth.get("ordinary_job") or auth.get("single_plan")) and not self._partial_native(rc, q, missing):
                self.db.conn().execute("UPDATE goal_items SET state='stalled',note=?,result=? WHERE job=? AND state='running'",
                    ("Fallo técnico: revisa el recibo antes de otra acción.", enc(proof), j["id"]))
                return
            if not (auth.get("ordinary_job") or auth.get("single_plan")):
                missing.append(help_text or "Resolver el fallo técnico acreditado en el recibo.")
        if unsupported:
            from .goal_recovery import MISSING_ATTACHMENT
            self.db.conn().execute("UPDATE goal_items SET state='stalled',note=?,result=?,cause=? "
                                   "WHERE goal=? AND name=? AND job=? AND state='running'",
                                   (MISSING_ATTACHMENT, enc(proof), enc(unsupported + missing),
                                    q["id"], i["name"], j["id"]))
            return
        self.goals.outcome(q["id"], a, j["id"], proof, missing, head)

    @staticmethod
    def _partial_native(receipt, goal, missing):
        """Only an attributable normal end with explicitly unfinished criteria can continue."""
        if not missing:
            return False
        for ev in receipt["evidence"]:
            if ev["kind"] != "result":
                continue
            try:
                data = json.loads(ev["content"])
                report = data["report"]
                ended = ((data["source"] == "acp_agent_report" and data["session_id"] == goal["session"]
                          and data["stop_reason"] == "end_turn" and data["permission_blocked"] is False)
                         or (data["source"] == "native_agent_report" and data["thread_id"] == goal["session"]
                             and data["turn_status"] == "completed"))
                return (ended and report.get("declared_outcome") in ("completed","failed")
                        and not report.get("report_error") and any(row.get("met") is False for row in report["criteria"]))
            except (KeyError,TypeError,ValueError):
                continue
        return False

    def deliver(self, q, d):
        cfg = self.cfg.goal_channels.get(q["project"])
        need(
            cfg and cfg["recipient"] == d["owner"],
            "Aviso pendiente: canal del responsable no configurado.",
        )
        m = Mailbox(cfg)
        evt = json.loads(d["payload"])
        if d["state"] == "pending":
            m.publish(d["id"], evt)
            self.db.conn().execute(
                "UPDATE goal_deliveries SET state='published' WHERE id=? AND state='pending'",
                (d["id"],),
            )
            return
        at = m.refresh()
        ack = m.read_receipt(at, "goal-events/ack/" + d["id"] + ".json")
        if ack:
            self.record(q, d, ack, integrated=False)
        done = m.read_receipt(at, "goal-events/done/" + d["id"] + ".json")
        if done:
            self.record(q, d, done, integrated=True)

    def record(self, q, d, r, *, integrated):
        expected = "integrated" if integrated else "received"
        need(
            isinstance(r, dict)
            and r.get("schema") == "aio-goal-receipt/1"
            and r.get("event") == d["id"]
            and r.get("recipient") == d["owner"]
            and r.get("state") == expected,
            "El acuse no coincide con evento, destino y responsable.",
        )
        if not integrated:
            self.db.conn().execute(
                "UPDATE goal_deliveries SET state='received',receipt=? WHERE id=? AND state IN ('pending','published')",
                (enc(r), d["id"]),
            )
            return
        need(
            self.db.one("SELECT state FROM goal_deliveries WHERE id=?", (d["id"],))[
                "state"
            ]
            in ("received", "integrated"),
            "No consta recepción previa del evento.",
        )
        need(
            r.get("destination") == d["destination"]
            and isinstance(r.get("checks"), list)
            and r["checks"]
            and all(isinstance(s, str) and s.strip() for s in r["checks"]),
            "Falta comprobación integrada atribuible al responsable.",
        )
        evt = json.loads(d["payload"])
        if d["destination"]:
            repo = self.repo(q)
            need(
                repo is not None
                and OID.fullmatch(r.get("merged", ""))
                and OID.fullmatch(evt.get("head", "")),
                "No hay commits integrables.",
            )
            dest = "refs/heads/" + branch(d["destination"])
            if d["channel"] == "git":
                # Read the exact approved remote destination, not the writer's branch/worktree.
                tracking = "refs/aio-integrated/" + digest([q["project"], dest])[:32]
                git(
                    repo,
                    "fetch",
                    "--no-tags",
                    "--no-recurse-submodules",
                    "--no-write-fetch-head",
                    "origin",
                    dest + ":" + tracking,
                )
                dest = tracking
            need(
                ancestor(repo, evt["head"], r["merged"])
                and ancestor(repo, r["merged"], sha(repo, dest)),
                "El commit entregado o la integración no consta en el destino aprobado.",
            )
        self.db.conn().execute(
            "UPDATE goal_deliveries SET state='integrated',receipt=? WHERE id=? AND state='received'",
            (enc(r), d["id"]),
        )
