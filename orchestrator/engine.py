"""Per-job LangGraph workflow. Deterministic: no model calls to coordinate or wait.

Checkpoints (SqliteSaver, durability="sync", thread_id = job id) record graph progress.
External effects are guarded separately by intents committed in the app store *before*
each effect; checkpoints alone never make an external effect atomic.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
import logging
import time
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from .config import Agent, Config, Project
from .db import DB, now, unsent_intent
from .faults import Faults
from .herdr import Herdr, HerdrError, HerdrTimeout, HerdrUnavailable
from .text import clean
from . import herdr_recovery

log = logging.getLogger("orchestrator.engine")

SLICE_S = 300  # bounded time inside a polling node before checkpointing and looping
READY = ("idle", "done")
FINAL_OUTPUT_WAIT_S = 20.0
FINAL_OUTPUT_QUIET_S = 1.0


class JobState(TypedDict, total=False):
    job_id: str
    route: str
    outcome: str
    reason: str
    evidence: dict


def build_prompt(job, project: Project, *, clarification_context=None) -> str:
    criteria = json.loads(job["criteria_json"])
    result_path = project.result_dir / f"{job['id']}.json"
    lines = [
        f"[ORQ {job['id']} nonce={job['nonce']}]",
        f"Encargo autorizado desde AIOrchestrator para el proyecto {project.path}.",
        "",
        "Tarea:",
        job["instructions"].strip(),
        "",
        "Criterios de aceptación:",
        *[f"{i}. {c}" for i, c in enumerate(criteria, 1)],
        "",
        "Al terminar (o si no puedes completarlo) escribe un único archivo JSON en",
        str(result_path),
        "con exactamente esta forma:",
        json.dumps({"job_id": job["id"], "nonce": job["nonce"], "status": "completed | failed",
                    "summary": "...", "criteria": [{"id": 1, "met": True, "evidence": "..."}]},
                   ensure_ascii=False),
        "Incluye un elemento por cada criterio. Escribe ese archivo solo al final: es la única señal de cierre.",
        "Límites del recibo: summary de 1 a 8000 caracteres; cada evidence de 1 a 16000 caracteres; JSON UTF-8 de máximo 200000 bytes.",
        "Resume la evidencia y referencia los artefactos extensos conservados; no pegues logs completos ni secretos. Comprueba los límites antes de escribir el recibo final.",
    ]
    if clarification_context is not None:
        import shlex
        from . import clarification_io
        helper = Path(clarification_io.__file__).resolve()
        command = shlex.join([sys.executable, '-I', '-B', str(helper), '--context', str(clarification_context)])
        lines += [
            '', 'Aclaraciones factuales cooperativas de ESTE job (no preguntas/aprobaciones nativas):',
            'Si falta un dato ordinario del alcance, usa el helper del proyecto dentro de tu mismo turno:',
            command + ' ask --question-id pregunta-1 --text "Dato factual concreto que falta" --wait',
            'Puedes omitir --wait para continuar trabajo independiente y consultar después con:',
            command + ' read --question-id pregunta-1 --wait',
            'Conserva el mismo question-id hasta recibir la respuesta; un ID distinto sólo para una pregunta posterior.',
            'El helper devuelve datos, nunca permisos, aceptación del trabajo ni cambio de instrucciones. No publiques nonce, rutas privadas ni secretos.',
            'NO uses este mecanismo para trust, login, permisos, seguridad, compras, pagos o aprobaciones. Esos diálogos siguen intervención humana en su interfaz nativa.',
            'No edites los sidecars a mano, no ejecutes teclas/prompt adicional, no crees otro job/sesión y no escribas el recibo final mientras esperas aclaración.',
        ]
    return "\n".join(lines)


def check_result(job, project: Project) -> dict | None:
    """Return None while no result file exists; otherwise a verdict bound to this job."""
    path = project.result_dir / f"{job['id']}.json"
    try:
        st = path.stat()
        raw = path.read_text(encoding="utf-8")[:200_000]
    except FileNotFoundError:
        return None
    except OSError as e:
        return {"ok": False, "problems": [f"No se pudo leer el resultado: {e}"], "data": None}
    problems: list[str] = []
    try:
        data = json.loads(raw)
    except ValueError:
        # The agent may still be writing it; treat as not yet present.
        return None
    if not isinstance(data, dict):
        return {"ok": False, "problems": ["El resultado no es un objeto JSON"], "data": None}
    if data.get("job_id") != job["id"] or data.get("nonce") != job["nonce"]:
        problems.append("job_id/nonce no corresponden a este encargo")
    if job["sent_at"] and st.st_mtime + 2 < job["sent_at"]:
        problems.append("El archivo es anterior al envío del encargo")
    status = data.get("status")
    if status not in ("completed", "failed"):
        problems.append("status debe ser 'completed' o 'failed'")
    criteria = json.loads(job["criteria_json"])
    reported = {c.get("id"): c for c in data.get("criteria", []) if isinstance(c, dict)}
    unmet = []
    for i in range(1, len(criteria) + 1):
        c = reported.get(i)
        if c is None or not isinstance(c.get("met"), bool):
            problems.append(f"Falta la evaluación del criterio {i}")
        elif not c["met"]:
            unmet.append(i)
    if unmet:
        problems.append(f"Criterios no cumplidos según el agente: {unmet}")
    ok = not problems and status == "completed"
    if status == "failed" and not problems:
        problems.append("El agente informó que no pudo completar el encargo")
    return {"ok": ok, "problems": problems, "data": data, "sha256": hashlib.sha256(raw.encode()).hexdigest()}


class Engine:
    def __init__(self, cfg: Config, db: DB, herdr: Herdr, faults: Faults, checkpointer, sleep=time.sleep, remotes=None):
        self.cfg, self.db, self.herdr, self.faults = cfg, db, herdr, faults
        self.sleep = sleep
        self.remotes = remotes
        self.graph = self._build().compile(checkpointer=checkpointer)

    # ------------------------------------------------------------------ graph
    def _build(self) -> StateGraph:
        g = StateGraph(JobState)
        g.add_node("prepare", self.n_prepare)
        g.add_node("defer_dependencies", lambda s: {"route": "end"})
        g.add_edge("defer_dependencies", END)
        g.add_node("remote_dispatch", self.n_remote_dispatch)
        g.add_edge("remote_dispatch", END)
        g.add_node("control_delivery", self.n_control_delivery)
        g.add_edge("control_delivery", END)
        g.add_node("send", self.n_send)
        g.add_node("resolve_uncertain", self.n_resolve_uncertain)
        g.add_node("monitor", self.n_monitor)
        g.add_node("resolve_stuck", self.n_resolve_stuck)
        g.add_node("resolve_target", self.n_resolve_target)
        g.add_node("resolve_cancel", self.n_resolve_cancel)
        g.add_node("finalize", self.n_finalize)
        g.add_edge(START, "prepare")
        routes = ["prepare", "send", "resolve_uncertain", "monitor", "resolve_stuck", "resolve_target", "resolve_cancel", "finalize"]
        for n in routes[:-1]:
            g.add_conditional_edges(n, lambda s: s["route"], routes + ["control_delivery", "remote_dispatch", "defer_dependencies"])
        g.add_conditional_edges("finalize", lambda s: s["route"], {"end": END, "resolve_cancel": "resolve_cancel"})
        return g

    def config(self, job_id: str) -> dict:
        return {"configurable": {"thread_id": job_id}, "recursion_limit": 100_000}

    def state(self, job_id: str):
        return self.graph.get_state(self.config(job_id))

    def run(self, job_id: str, mode: str, resume: dict | None = None):
        """mode: 'new' (fresh encargo), 'recover' (continue from checkpoint), 'answer' (interrupt reply)."""
        if mode == "new":
            inp = {"job_id": job_id}
        elif mode == "recover":
            inp = None
        elif mode == "answer":
            inp = Command(resume=resume)
        else:
            raise ValueError(mode)
        self.graph.invoke(inp, self.config(job_id), durability="sync")
        snap = self.state(job_id)
        if snap.interrupts:
            it = snap.interrupts[0]
            return "interrupted", it.id, it.value
        return "done", None, None

    # ---------------------------------------------------------------- helpers
    def _ctx(self, job_id: str):
        job = self.db.job(job_id)
        return job, self.cfg.projects[job["project_id"]], self.cfg.agents[job["agent_id"]]

    def _set(self, job_id: str, **fields) -> None:
        self.db.update_job(job_id, **fields)

    def _herdr_down(self, job_id: str, e: HerdrError) -> None:
        job = self.db.job(job_id)
        detail = f"Herdr no accesible ({e.code}); reintentando sin reenviar"
        if job["status_detail"] != detail:
            self.db.event(job_id, "herdr_unavailable", detail)
            self._set(job_id, status_detail=detail)
        self.sleep(min(10.0, self.cfg.poll_interval_s * 3))

    def _capture(self, job_id: str, name: str, force: bool = False) -> str | None:
        job = self.db.job(job_id)
        if not force and job["output_at"] and now() - job["output_at"] < 8:
            return None
        try:
            text = clean(self.herdr.agent_read(name, 200))
        except HerdrError:
            return None
        self._set(job_id, output_text=text, output_at=now())
        return text

    def _final_output(self, job, name: str) -> None:
        """Best-effort terminal tail while this job still owns its destination.

        Receipt validity is independent. No reads after release, and no historical
        repair: completed capture diagnostics make checkpoint replay idempotent.
        """
        jid = job["id"]
        intent = self.db.intent(jid, "send_prompt")
        detail = intent["detail"]
        previous = detail.get("final_output_capture", {})
        if previous.get("state") not in (None, "waiting"):
            return
        started = previous.get("started_at", now())
        deadline = time.monotonic() + max(0.0, min(FINAL_OUTPUT_WAIT_S, FINAL_OUTPUT_WAIT_S - (now() - started)))
        samples = 0

        def owned(c=None):
            c = c or self.db.conn()
            current = c.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()
            held = {row["resource"] for row in c.execute("SELECT resource FROM reservations WHERE job_id=?", (jid,))}
            return current and current["status"] not in ("succeeded", "failed", "cancelled") and set(self.db.resources(job)) <= held

        def record(state):
            with self.db.tx() as c:
                current = c.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()
                if not current or current["status"] in ("succeeded", "failed", "cancelled"):
                    return
                latest = self.db.intent(jid, "send_prompt")
                self.db.set_intent(jid, "send_prompt", latest["state"], {**latest["detail"],
                    "final_output_capture": {"state":state, "started_at":started, "checked_at":now(),
                                             "samples":samples, "limit_s":FINAL_OUTPUT_WAIT_S,
                                             "binding":"terminal_and_conversation" if (detail.get("conversation") or {}).get("id") else "terminal_only"}}, c)
                if state != "waiting":
                    self.db.event(jid, "final_output_capture", "Captura de salida: " + state + "; independiente del recibo", c)

        def remaining():
            value = deadline - time.monotonic()
            if value <= 0:
                raise HerdrTimeout("capture_budget", "Presupuesto agotado")
            return value

        def same_target(info):
            if not info or any(info.get(k) != detail[k] for k in ("pane_id", "terminal_id")):
                return False
            conversation = detail.get("conversation") or {}
            if conversation.get("id"):
                current = self.herdr.conversation_of(info.get("pane_id"), info) or {}
                return current.get("id") == conversation["id"] and not current.get("ambiguous")
            return True  # legacy/agents without a native conversation id: terminal binding only

        if not owned():
            record("ownership_lost")
            return
        if intent["state"] == "planned":
            record("not_sent")
            return
        if detail.get("herdr_name") != name or detail.get("herdr_socket") != self.herdr.socket or not all(detail.get(k) for k in ("pane_id", "terminal_id")):
            record("identity_unverified")
            return
        record("waiting")
        self._set(jid, status_detail="Recibo o cierre registrado; esperando una captura de salida asentada, sin liberar la reserva")
        last_text, stable_since = None, None
        while time.monotonic() < deadline:
            if not owned():
                record("ownership_lost")
                return
            try:
                before = self.herdr.agent_get(name, timeout=remaining())
                if not same_target(before):
                    record("target_changed")
                    return
                if before.get("agent_status") == "blocked":
                    record("blocked")
                    return
                if not owned():
                    record("ownership_lost")
                    return
                text = clean(self.herdr.agent_read(name, 200, timeout=remaining()))
                after = self.herdr.agent_get(name, timeout=remaining())
                if not same_target(after):
                    record("target_changed")
                    return  # never persist a read from a changed destination
                remaining()  # an over-budget read is not a settled capture
            except HerdrError as e:
                record("timeout" if isinstance(e, HerdrTimeout) else "read_error")
                return
            if not text.strip():
                stable_since = None
                self.sleep(min(max(self.cfg.poll_interval_s, 0.1), max(0, deadline - time.monotonic())))
                continue  # a blank viewport must not erase the last useful capture
            with self.db.tx() as c:
                if not owned(c):
                    valid = False
                else:
                    valid = True
                    self.db.update_job(jid, c, output_text=text, output_at=now(), agent_status=after.get("agent_status"))
            if not valid:
                record("ownership_lost")
                return
            samples += 1
            ready = before.get("agent_status") in READY and after.get("agent_status") in READY
            if ready:
                if last_text != text or stable_since is None:
                    stable_since = time.monotonic()
                elif time.monotonic() - stable_since >= FINAL_OUTPUT_QUIET_S:
                    record("settled")
                    return
            else:
                stable_since = None
            last_text = text
            self.sleep(min(max(self.cfg.poll_interval_s, 0.1), max(0, deadline - time.monotonic())))
        record("timeout")

    def _ensure_agent(self, job, project: Project, agent: Agent):
        """Return ('ready', info) | ('wait', detail) | ('blocked', detail). Never sends a prompt."""
        name = agent.herdr_name(project.id)
        info = self.herdr.agent_get(name)
        if info is None:
            inst = self.db.instance(name)
            pane = None
            if inst and inst["pane_id"]:
                p = self.herdr.pane_get(inst["pane_id"])
                if p is not None and p.get("agent_status") in (None, "unknown") and not p.get("agent"):
                    pane = inst["pane_id"]
            label = f"orq-{project.id}-{agent.id}"
            if pane is None:
                # Covers a crash between workspace_create and save_instance: reuse instead of duplicating.
                pane = self._find_free_pane(label)
                if pane is not None:
                    self.db.save_instance(name, agent.id, project.id, workspace_id=pane[1], pane_id=pane[0])
                    self.db.event(job["id"], "herdr", f"Se reutiliza el workspace {pane[1]} existente ({label})")
                    pane = pane[0]
            if pane is None:
                self.db.set_intent(job["id"], "ensure_agent", "in_flight",
                                   {"stage": "workspace_create", "label": label, "cwd": str(project.path), "at": now()})
                res = self.herdr.workspace_create(str(project.path), label, agent.env)
                pane = res["root_pane"]["pane_id"]
                self.db.save_instance(name, agent.id, project.id, workspace_id=res["workspace"]["workspace_id"],
                                      pane_id=pane, terminal_id=res["root_pane"].get("terminal_id"))
                self.db.event(job["id"], "herdr", f"Workspace {res['workspace']['workspace_id']} creado, pane {pane}")
                self.sleep(1.5)  # let the new shell reach its prompt
            self.db.set_intent(job["id"], "ensure_agent", "in_flight", {"stage": "agent_start", "pane_id": pane, "at": now()})
            try:
                res = self.herdr.agent_start(name, agent.kind, pane, agent.args, self.cfg.agent_start_timeout_ms)
                info = res["agent"]
                self.db.event(job["id"], "herdr", f"Agente {name} arrancado en {pane}")
            except HerdrTimeout:
                info = self.herdr.agent_get(name)
                if info is None:
                    self.db.set_intent(job["id"], "ensure_agent", "planned", {"last_error": "timeout"})
                    return "wait", "Arranque del agente sin respuesta; se comprobará de nuevo"
            except HerdrError as e:
                if e.code != "agent_not_ready":
                    self.db.set_intent(job["id"], "ensure_agent", "planned", {"last_error": e.code})
                    self.db.event(job["id"], "herdr_error", f"agent start: {e.code}: {e.message}")
                    return "wait", f"No se pudo arrancar el agente ({e.code})"
                info = self.herdr.agent_get(name)
                if info is None:
                    return "wait", "Agente no detectado tras el arranque"
            self.db.set_intent(job["id"], "ensure_agent", "done",
                               {"herdr_name": name, "pane_id": info.get("pane_id"),
                                "terminal_id": info.get("terminal_id"), "at": now()})
        elif self.db.intent(job["id"], "ensure_agent")["state"] != "done":
            self.db.set_intent(job["id"], "ensure_agent", "done",
                               {"herdr_name": name, "pane_id": info.get("pane_id"), "reused": True,
                                "terminal_id": info.get("terminal_id"), "at": now()})
        self.db.save_instance(name, agent.id, project.id, workspace_id=info.get("workspace_id"),
                              pane_id=info.get("pane_id"), terminal_id=info.get("terminal_id"))
        status = info.get("agent_status")
        self._set(job["id"], agent_status=status)
        if status in READY:
            return "ready", info
        if status == "blocked":
            return "blocked", "El agente espera una aprobación o respuesta (no se aprueba automáticamente)"
        if status == "working":
            return "wait", "Agente ocupado con otro trabajo; se espera a que quede libre"
        return "wait", f"Estado del agente: {status}"

    @staticmethod
    def target(job) -> dict:
        return json.loads(job["target_json"]) if job["target_json"] else {"mode": "managed"}

    def _target_problem(self, job, project: Project, agent: Agent) -> tuple[str | None, dict]:
        """For a pinned destination, verify Herdr server/agent/terminal/conversation identity. Never retargets."""
        tgt = self.target(job)
        if tgt.get("mode") != "pinned":
            return None, {}
        name = agent.herdr_name(project.id)
        ev = {"expected": {k: tgt.get(k) for k in ("herdr_socket", "herdr_name", "terminal_id", "conversation_id")}}
        if tgt.get("herdr_name") != name or tgt.get("herdr_socket") not in (None, self.herdr.socket):
            return "El destino fijado no corresponde a este servidor Herdr, agente o proyecto", ev
        info = self.herdr.agent_get(name)
        if info is None:
            return "El agente fijado ya no existe en Herdr; no se elige otra sesión", ev
        ev["observed"] = {"terminal_id": info.get("terminal_id"), "pane_id": info.get("pane_id")}
        if info.get("terminal_id") != tgt.get("terminal_id"):
            return "La terminal del destino cambió (reinicio o sesión nueva); no se envía a otra sesión", ev
        if tgt.get("conversation_id"):
            conv = self.herdr.conversation_of(info.get("pane_id"), info)
            ev["observed"]["conversation"] = conv
            if conv is None or conv.get("id") is None:
                return "No se puede verificar la conversación nativa fijada", ev
            if conv["id"] != tgt["conversation_id"]:
                return "La conversación nativa del agente cambió; no se envía a otra conversación", ev
        return None, ev

    def _find_free_pane(self, label: str) -> tuple[str, str] | None:
        """(pane_id, workspace_id) of a plain shell pane in an orchestrator-labelled workspace."""
        for ws in self.herdr.workspace_list():
            if ws.get("label") != label:
                continue
            for p in self.herdr.pane_list(ws["workspace_id"]):
                if not p.get("agent") and p.get("agent_status") in (None, "unknown"):
                    return p["pane_id"], ws["workspace_id"]
        return None

    def _block(self, job_id: str, name: str, reason: str) -> None:
        job = self.db.job(job_id)
        self._capture(job_id, name)
        try:
            # The approval dialog is drawn on the visible screen, not in scrollback.
            excerpt = clean(self.herdr.agent_read_visible(name), 6000)
        except HerdrError:
            excerpt = job["blocked_excerpt"] or ""
        if job["blocked_reason"] != reason:
            self.db.event(job_id, "blocked", reason)
        self._set(job_id, status="blocked", blocked_reason=reason, blocked_excerpt=excerpt,
                  status_detail="Esperando a que una persona resuelva el permiso o la pregunta en Herdr")

    def _unblock(self, job_id: str, status: str) -> None:
        job = self.db.job(job_id)
        if job["blocked_reason"]:
            self.db.event(job_id, "unblocked", "El bloqueo se resolvió fuera del orquestador")
        self._set(job_id, status=status, blocked_reason=None, blocked_excerpt=None)

    # ------------------------------------------------------------------ nodes
    def n_remote_dispatch(self, s: JobState) -> JobState:
        """One deterministic handoff to the shared queue's remote effect ledger.

        The manager owns intention persistence, delivery/reconciliation and final
        reservation release. No Herdr lookup, result-file polling, local capture
        or repeat loop runs here. A lost answer stays uncertain, never a new job.
        """
        jid = s['job_id']
        original = self.db.job(jid)
        if json.loads(original['target_json']).get('mode') == 'goal_acp':
            try:
                self.db.goal_acp.dispatch(jid)
            except (ValueError, OSError, TypeError, AttributeError):
                # Preserve a possible claim. The goal clock reconciles this exact journal entry.
                self.db.update_job(jid, status='uncertain',
                                   status_detail='No se confirmó el despacho ACP del objetivo; no se reenvía.')
            return {'route':'end'}
        try:
            target = self.db.remote_target(self.db.job(jid))
            if target is None:
                raise ValueError('Missing remote identity')
        except (ValueError, TypeError):
            self.db.update_job(jid, status='blocked', status_detail='Destino remoto inválido; no se usa un destino local')
            return {'route': 'end'}
        if self.remotes is None:
            self.db.update_job(jid, status='blocked', status_detail='Gestor remoto no disponible; conserva la reserva y concilia antes de continuar')
            return {'route': 'end'}
        try:
            self.remotes.dispatch_queued(jid)
        except Exception:
            # Do not let Dispatcher retry this node on its generic local-error
            # path or expose a transport exception containing private details.
            current = self.db.job(jid)
            if current['status'] not in ('succeeded', 'failed', 'cancelled'):
                self.db.update_job(jid, status='uncertain', status_detail='La gestión remota no confirmó el resultado; concilia el mismo despacho sin reenviarlo')
                self.db.event(jid, 'remote_uncertain', 'Respuesta remota incierta; se conserva el intento y su reserva')
        return {'route': 'end'}

    def n_control_delivery(self, s: JobState) -> JobState:
        from .control_delivery import deliver
        job = self.db.job(s['job_id'])
        from .control_followup import pin_source
        project = self.cfg.projects[job['project_id']]
        from .control_job_result import pin_return
        deliver(self.db, project, job['id'], followup_binding=pin_source(self.cfg, project),
                job_result_binding=pin_return(self.cfg, project, job['id']))
        return {'route': 'end'}

    def n_prepare(self, s: JobState) -> JobState:
        jid = s["job_id"]
        job = self.db.job(jid)
        if self.db.defer_unaccepted_dependencies(jid):
            return {'route': 'defer_dependencies'}
        if json.loads(job['target_json'] or '{}').get('mode') in ('remote_machine','goal_acp'):
            return {'route': 'remote_dispatch'}  # before local cfg/agent lookup: remote-only identities are valid
        if self.cfg.projects[job['project_id']].mode == 'control' or json.loads(job['target_json'] or '{}').get('mode') == 'control':
            return {'route': 'control_delivery'}
        deadline = time.monotonic() + SLICE_S
        while time.monotonic() < deadline:
            job, project, agent = self._ctx(jid)
            if job["cancel_requested"] and self.db.intent(jid, "send_prompt")["state"] == "planned":
                return {"route": "finalize", "outcome": "cancelled", "reason": "Cancelado antes del envío"}
            if self.db.intent(jid, "send_prompt")["state"] != "planned":
                return {"route": "send"}  # an earlier attempt exists: reconcile, never resend blindly
            try:
                problem, ev = self._target_problem(job, project, agent)
                if problem:
                    return {"route": "resolve_target", "reason": problem, "evidence": ev}
                verdict, info = self._ensure_agent(job, project, agent)
            except HerdrUnavailable as e:
                self._herdr_down(jid, e)
                continue
            except HerdrError as e:
                self.db.event(jid, "herdr_error", f"{e.code}: {e.message}")
                self.sleep(self.cfg.poll_interval_s * 3)
                continue
            name = agent.herdr_name(project.id)
            if verdict == "ready":
                self._unblock(jid, "preparing")
                self._set(jid, status_detail="Agente listo")
                return {"route": "send"}
            if verdict == "blocked":
                self._block(jid, name, info)
            else:
                if job["status"] != "waiting_agent" or job["status_detail"] != info:
                    self.db.event(jid, "waiting", info)
                self._unblock(jid, "waiting_agent")
                self._set(jid, status_detail=info)
            self.sleep(self.cfg.poll_interval_s)
        return {"route": "prepare"}

    def _reconcile_send(self, job, project: Project, agent: Agent) -> tuple[str, dict]:
        evidence: dict = {"checked_at": now()}
        res = check_result(job, project)
        if res is not None and res.get("data") and res["data"].get("nonce") == job["nonce"]:
            evidence["result_file"] = True
            return "sent", evidence
        try:
            text = self.herdr.agent_read(agent.herdr_name(project.id), 400)
        except HerdrError as e:
            evidence["read_error"] = e.code
            return "unknown", evidence
        marker = f"nonce={job['nonce']}"
        evidence["marker_in_transcript"] = marker in text
        if marker in text:
            return "sent", evidence
        try:
            info = self.herdr.agent_get(agent.herdr_name(project.id))
        except HerdrError as e:
            evidence["status_error"] = e.code
            return "unknown", evidence
        evidence["agent_status"] = info.get("agent_status") if info else None
        if info and info.get("agent_status") == "working":
            # Full history is only readable once idle; wait instead of concluding.
            return "wait", evidence
        return "unknown", evidence

    def n_send(self, s: JobState) -> JobState:
        jid = s["job_id"]
        job, project, agent = self._ctx(jid)
        name = agent.herdr_name(project.id)
        intent = self.db.intent(jid, "send_prompt")
        if intent["state"] == "done":
            return {"route": "monitor"}
        if intent["state"] in ("in_flight", "uncertain"):
            verdict, ev = self._reconcile_send(job, project, agent)
            detail = {**intent["detail"], "reconcile": ev}
            first = intent["detail"].get("reconcile_started") or now()
            if verdict == "wait" and now() - first < 1800:
                if not intent["detail"].get("reconcile_started"):
                    self.db.set_intent(jid, "send_prompt", intent["state"], {**detail, "reconcile_started": first})
                    self.db.event(jid, "reconciling", "Agente trabajando: se concilia cuando quede inactivo")
                self._set(jid, status_detail="Conciliando envío: esperando a que el agente quede inactivo")
                self.sleep(self.cfg.poll_interval_s)
                return {"route": "send"}
            if verdict == "sent":
                with self.db.tx() as c:
                    self.db.set_intent(jid, "send_prompt", "done", {**detail, "confirmed_by": "reconciliation"}, c)
                    self.db.update_job(jid, c, status="running", sent_at=job["sent_at"] or intent["detail"].get("at"),
                                       status_detail="Envío confirmado por conciliación")
                    self.db.event(jid, "reconciled", "El encargo ya había llegado al agente; no se reenvía", c)
                return {"route": "monitor"}
            with self.db.tx() as c:
                self.db.set_intent(jid, "send_prompt", "uncertain", detail, c)
                self.db.update_job(jid, c, status="uncertain",
                                   status_detail="No se puede determinar si el encargo llegó al agente")
                self.db.event(jid, "uncertain", "Envío incierto: requiere decisión humana; no se relanza", c)
            return {"route": "resolve_uncertain"}

        # planned: re-check readiness right before the effect
        try:
            info = self.herdr.agent_get(name)
        except HerdrError:
            return {"route": "prepare"}
        if info is None or info.get("agent_status") not in READY:
            return {"route": "prepare"}
        try:
            problem, _ = self._target_problem(job, project, agent)
            conv = self.herdr.conversation_of(info.get("pane_id"), info)
        except HerdrError:
            return {"route": "prepare"}
        if problem:
            return {"route": "prepare"}  # prepare routes to the human decision
        project.result_dir.mkdir(parents=True, exist_ok=True)
        sent_at = now()
        with self.db.tx() as c:
            # Same lock as db.cancel(): a cancel committed before this point always wins over the send.
            cur = c.execute("SELECT j.cancel_requested, i.state FROM jobs j JOIN intents i ON i.job_id=j.id"
                            " AND i.kind='send_prompt' WHERE j.id=?", (jid,)).fetchone()
            go = not cur["cancel_requested"] and cur["state"] == "planned"
            if go and self.db.defer_unaccepted_dependencies(jid, c):
                return {"route": "defer_dependencies"}
            if go:
                from .ticket_preparation import annex, note_digest, read_note
                current = self.db.job(jid)
                note = read_note(self.db, current) if self.cfg.prepare_tickets else ''
                prompt = build_prompt(current, project) + annex(note)
                note_identity = {"ticket_note_sha256": note_digest(note)} if note else {}
                self.db.set_intent(jid, "send_prompt", "in_flight",
                                   {**note_identity, "at": sent_at, "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                                    "herdr_socket": self.herdr.socket, "herdr_name": name,
                                    "pane_id": info.get("pane_id"), "terminal_id": info.get("terminal_id"),
                                    "conversation": conv, "attempt": (job["attempts"] or 0) + 1}, c)
                c.execute("UPDATE jobs SET attempts=attempts+1 WHERE id=?", (jid,))
                self.db.update_job(jid, c, status="sending", sent_at=sent_at, status_detail="Enviando a Herdr")
                self.db.event(jid, "sending", f"Intención de envío registrada (agente {name})", c)
        if not go:
            return {"route": "prepare"}  # prepare finalizes the cancellation without sending
        self.faults.crash_if("crash_before_send", 70)
        try:
            self.herdr.agent_prompt(name, prompt)
        except HerdrError as e:
            # agent_blocked / not found / server unreachable are rejected before any input is written.
            if e.code in ("agent_blocked", "agent_not_found", "agent_not_running") or isinstance(e, HerdrUnavailable):
                with self.db.tx() as c:
                    self.db.set_intent(jid, "send_prompt", "planned", {"rejected": e.code, "at": now()}, c)
                    self.db.update_job(jid, c, status="preparing", sent_at=None, status_detail=f"Envío rechazado: {e.code}")
                    self.db.event(jid, "send_rejected", f"Herdr rechazó el envío sin escribir ({e.code})", c)
                return {"route": "prepare"}
            with self.db.tx() as c:
                self.db.set_intent(jid, "send_prompt", "uncertain",
                                   {**self.db.intent(jid, "send_prompt")["detail"], "error": e.code}, c)
                self.db.event(jid, "send_unknown", f"Respuesta de envío perdida ({e.code}); se concilia", c)
            return {"route": "send"}
        self.faults.crash_if("crash_after_send", 71)
        with self.db.tx() as c:
            self.db.set_intent(jid, "send_prompt", "done",
                               {**self.db.intent(jid, "send_prompt")["detail"], "acked_at": now()}, c)
            self.db.update_job(jid, c, status="running", status_detail="Encargo entregado al agente")
            self.db.event(jid, "sent", "Herdr confirmó la entrega del encargo", c)
        return {"route": "monitor"}

    def n_resolve_uncertain(self, s: JobState) -> JobState:
        jid = s["job_id"]
        intent = self.db.intent(jid, "send_prompt")
        answer = interrupt({"kind": "uncertain_send", "job_id": jid,
                            "question": "No se sabe si el encargo llegó al agente. Revisa la salida y decide.",
                            "evidence": intent["detail"].get("reconcile", {}),
                            "choices": ["recheck", "confirm_sent", "resend"]})
        choice = answer["choice"]
        if choice == "recheck":
            return {"route": "send"}
        if choice == "confirm_sent":
            with self.db.tx() as c:
                self.db.set_intent(jid, "send_prompt", "done", {**intent["detail"], "confirmed_by": answer["by"]}, c)
                self.db.update_job(jid, c, status="running", status_detail=f"Envío confirmado por {answer['by']}")
            return {"route": "monitor"}
        if choice == "resend":
            with self.db.tx() as c:
                self.db.set_intent(jid, "send_prompt", "planned", {"previous": intent["detail"],
                                                                    "resend_authorized_by": answer["by"]}, c)
                self.db.update_job(jid, c, status="preparing", sent_at=None,
                                   status_detail=f"Reenvío autorizado por {answer['by']}")
            return {"route": "prepare"}
        # A pre-upgrade persisted answer can still resume this node. Never turn
        # its removed cancel choice (or another invalid choice) into a terminal.
        return {"route": "resolve_cancel"}

    def n_monitor(self, s: JobState) -> JobState:
        jid = s["job_id"]
        deadline = time.monotonic() + SLICE_S
        while time.monotonic() < deadline:
            job, project, agent = self._ctx(jid)
            name = agent.herdr_name(project.id)
            res = check_result(job, project)
            if res is not None:
                self._set(jid, result_json=json.dumps(res, ensure_ascii=False))
                return {"route": "finalize", "outcome": "succeeded" if res["ok"] else "failed",
                        "reason": "; ".join(res["problems"]) or "Criterios cumplidos"}
            # Check local receipts above even while the passive Herdr read is
            # delayed. A read timeout says nothing about the remote process.
            try:
                observation = herdr_recovery.observe(self.db, jid)
            except herdr_recovery.RecoveryStateError:
                herdr_recovery.invalid_notice(self.db, jid)
                self.sleep(self.cfg.poll_interval_s)
                continue
            delay = observation.next_check - now()
            if delay > 0:
                self.sleep(min(self.cfg.poll_interval_s, delay))
                continue
            try:
                info = self.herdr.agent_get(name)
            except HerdrError as exc:
                herdr_recovery.failed(self.db, jid, observation, exc,
                                      at=now(), interval=self.cfg.poll_interval_s)
                self.sleep(self.cfg.poll_interval_s)
                continue
            if not herdr_recovery.succeeded(self.db, jid, observation, at=now()):
                # A newer monitor observation or terminal transition won.
                self.sleep(self.cfg.poll_interval_s)
                continue
            if info is None:
                return {"route": "resolve_stuck", "reason": "agent_lost"}
            tgt = self.target(job)
            if tgt.get("mode") == "pinned" and info.get("terminal_id") != tgt.get("terminal_id"):
                return {"route": "resolve_stuck", "reason": "agent_lost"}
            status = info.get("agent_status")
            if status != job["agent_status"]:
                self.db.event(jid, "agent_status", f"Herdr: {job['agent_status']} → {status}")
                self._set(jid, agent_status=status)
            if status == "blocked":
                self._block(jid, name, "Permiso o pregunta pendiente en el agente (resuélvelo en Herdr)")
            else:
                if job["status"] != "running":
                    self._unblock(jid, "running")
                    self._set(jid, status_detail="El agente trabaja en el encargo")
                if status == "working":
                    if job["settled_at"]:
                        self._set(jid, settled_at=None)
                elif status in READY:
                    if not job["settled_at"]:
                        self._set(jid, settled_at=now(), status_detail="Agente inactivo sin resultado vinculado aún")
                    elif now() - job["settled_at"] > self.cfg.no_result_grace_s:
                        self._capture(jid, name, force=True)
                        return {"route": "resolve_stuck", "reason": "no_result"}
            self._capture(jid, name)
            self.sleep(self.cfg.poll_interval_s)
        return {"route": "monitor"}

    def n_resolve_stuck(self, s: JobState) -> JobState:
        jid = s["job_id"]
        lost = s.get("reason") == "agent_lost"
        self._set(jid, status="needs_decision")
        answer = interrupt({
            "kind": "agent_lost" if lost else "no_result", "job_id": jid,
            "question": ("El agente ya no está en Herdr (¿reinicio o restauración de sesión?). No se relanza solo."
                         if lost else
                         "El agente está inactivo y no hay resultado vinculado al encargo. Inactivo no es éxito."),
            "choices": ["keep_waiting", "mark_failed"]})
        if answer["choice"] == "keep_waiting":
            self._set(jid, settled_at=None, status="running", status_detail=f"Seguir esperando ({answer['by']})")
            return {"route": "monitor"}
        return {"route": "finalize", "outcome": "failed",
                "reason": f"Marcado como fallido por {answer['by']}: {'agente perdido' if lost else 'sin resultado'}"}

    def n_resolve_target(self, s: JobState) -> JobState:
        jid = s["job_id"]
        reason = s.get("reason") or "Destino no verificable"
        job = self.db.job(jid)
        if job["blocked_reason"] != reason:
            self.db.event(jid, "target_blocked", reason)
        self._set(jid, status="needs_decision", blocked_reason=reason, status_detail=reason)
        answer = interrupt({"kind": "target_changed", "job_id": jid,
                            "question": f"{reason}. Restablece el destino en Herdr y vuelve a comprobar, o cancela.",
                            "evidence": s.get("evidence", {}), "choices": ["recheck", "cancel"]})
        if answer["choice"] == "recheck":
            self._set(jid, status="preparing", blocked_reason=None, status_detail=f"Recomprobación ({answer['by']})")
            return {"route": "prepare"}
        return {"route": "finalize", "outcome": "cancelled",
                "reason": f"Cancelado por {answer['by']} (destino cambiado, no enviado)"}

    def n_resolve_cancel(self, s: JobState) -> JobState:
        """Park an unsafe legacy cancellation in a real, restartable interrupt."""
        jid = s["job_id"]
        answer = interrupt({"kind": "cancellation_unverified", "job_id": jid,
                            "question": "La cancelación no acredita ausencia de envío. Se conservan el intento y las reservas. Vuelve a comprobar la evidencia del mismo encargo, sin reenviarlo.",
                            "choices": ["recheck"]})
        if answer.get("choice") != "recheck":
            return {"route": "resolve_cancel"}
        job = self.db.job(jid)
        row = self.db.one("SELECT state,detail_json FROM intents WHERE job_id=? AND kind='send_prompt'", (jid,))
        if row and unsent_intent(row["state"], job["sent_at"], job["attempts"], self.db.rejected_attempts(jid)):
            return {"route": "finalize", "outcome": "cancelled", "reason": "Cancelación conciliada antes del envío"}
        try:
            valid = row and isinstance(json.loads(row["detail_json"]), dict)
        except (TypeError, ValueError):
            valid = False
        if valid and row["state"] in ("in_flight", "uncertain", "done"):
            return {"route": "send"}  # existing send reconciles/monitors these states; no new prompt
        return {"route": "resolve_cancel"}

    def n_finalize(self, s: JobState) -> JobState:
        jid = s["job_id"]
        job, project, agent = self._ctx(jid)
        if job["status"] not in ("succeeded", "failed", "cancelled"):
            if s.get("outcome") != "cancelled":
                self._final_output(job, agent.herdr_name(project.id))
            with self.db.tx() as c:
                # A replay/concurrent terminal transition must never capture or close twice.
                current = c.execute("SELECT status,sent_at,attempts FROM jobs WHERE id=?", (jid,)).fetchone()
                if current["status"] in ("succeeded", "failed", "cancelled"):
                    return {"route": "end"}
                if s.get("outcome") == "cancelled":
                    send = c.execute("SELECT state FROM intents WHERE job_id=? AND kind='send_prompt'", (jid,)).fetchone()
                    if not unsent_intent(send["state"] if send else None, current["sent_at"],
                                         current["attempts"], self.db.rejected_attempts(jid, c)):
                        self.db.update_job(jid, c, status="needs_decision",
                                           status_detail="Cancelación no acreditada; intento y reservas conservados")
                        return {"route": "resolve_cancel"}
                self.db.update_job(jid, c, status=s["outcome"], status_detail=s.get("reason"), finished_at=now(),
                                   blocked_reason=None)
                self.db.release(jid, c)
                self.db.event(jid, s["outcome"], s.get("reason") or s["outcome"], c)
        return {"route": "end"}
