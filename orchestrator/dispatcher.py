"""Single dispatcher: reserves agent+project, runs one graph thread per job, recovers on start."""
from __future__ import annotations

import json
import logging
import threading
import traceback

from .db import ACTIVE, DB
from .engine import Engine

log = logging.getLogger("orchestrator.dispatcher")


class Dispatcher:
    def __init__(self, db: DB, engine: Engine, poll_s: float):
        self.db, self.engine, self.poll_s = db, engine, poll_s
        self._active: set[str] = set()
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._wake = threading.Event()

    # -------------------------------------------------------------- lifecycle
    def start(self) -> None:
        self.recover()
        threading.Thread(target=self._loop, name="dispatcher", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def wake(self) -> None:
        self._wake.set()

    def busy(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._active

    def request_recovery(self, jid: str, request_key: str, fingerprint: str, by: str) -> bool:
        """Explicit same-owner recovery. Durable before launch; never a new job."""
        from . import job_recovery
        with self._lock:
            if not job_recovery.record(self.db, self.engine.cfg, jid, request_key, fingerprint, by,
                                       busy=jid in self._active, stopping=self._stop.is_set()):
                return False  # the first request may have acted; never replay it
            try:
                self._recover_job(self.db.job(jid), resume_error=True)
                state = 'started' if jid in self._active else ('parked' if self.db.job(jid)['status'] == 'needs_decision' else 'blocked')
            except Exception:
                self._recovery_error(jid)
                state = 'blocked'
            job_recovery.outcome(self.db, jid, request_key, state)
            return True

    def recover(self) -> None:
        """Continue every owned job from its checkpoint; never re-dispatch as a new encargo."""
        for job in self.db.jobs(ACTIVE, limit=10_000):
            if self.busy(job["id"]):
                continue
            try:
                self._recover_job(job)
            except Exception:
                # A malformed retained job/checkpoint must not prevent the web,
                # scheduler or unrelated owners from recovering. Never reset the
                # failed record, release its reservations or infer an unsent job.
                self._recovery_error(job["id"])

    @staticmethod
    def _target(job) -> dict:
        target = json.loads(job['target_json'] or '{}')
        if not isinstance(target, dict):
            raise ValueError('Invalid retained target')
        return target

    def _recovery_error(self, jid: str) -> None:
        message = ('Recuperación de este encargo bloqueada; datos, decisiones, intenciones y reservas conservados. '
                   'Concilia su registro y checkpoint antes de reanudar; no se repite el envío. '
                   'Los demás encargos continúan por sus reglas existentes.')
        # Persist only a fixed diagnostic, never exception text/target contents.
        # A transaction deduplicates simultaneous observations and repeated boots
        # while retaining the original job and all prior events byte-for-byte.
        with self.db.tx() as c:
            last = c.execute("SELECT kind FROM events WHERE job_id=? AND kind IN ('recovery','recovery_error') "
                             "ORDER BY id DESC LIMIT 1", (jid,)).fetchone()
            if last is None or last['kind'] != 'recovery_error':
                self.db.event(jid, 'recovery_error', message, c)
                log.error('Recovery blocked for job %s; retained state unchanged; see operational diagnostics', jid)

    def _recover_job(self, job, *, resume_error=False) -> None:
        jid = job["id"]
        target = self._target(job)
        if target.get('mode') in ('remote_machine', 'goal_acp'):
            # Remote graphs intentionally end after one ledger handoff. END
            # does not mean remote execution or objective acceptance ended.
            self.db.event(jid, 'recovery', 'Conciliación del mismo despacho remoto; no se crea otra entrega')
            self.launch(jid, 'new')
            return
        snap = self.engine.state(jid)
        if not snap.created_at:
            self.db.event(jid, "recovery", "Sin checkpoint: el grafo empieza desde el principio")
            self.launch(jid, "new")
        elif snap.interrupts:
            dec = self.db.pending_decision(jid)
            original_answer = (resume_error and job['status'] == 'error' and dec is not None
                               and dec['interrupt_id'] == snap.interrupts[0].id
                               and dec['choice'] in snap.interrupts[0].value.get('choices', []))
            if (job["status"] == "resuming" and dec is not None) or original_answer:
                self.db.event(jid, "recovery", "Se reaplica la decisión pendiente al interrupt")
                self.launch(jid, "answer", {"choice": dec["choice"], "by": dec["decided_by"],
                                            "decision_id": dec["id"]})
            else:
                self._park(jid, snap.interrupts[0].id, snap.interrupts[0].value)
        elif snap.next:
            self.db.event(jid, "recovery", f"Reanudación desde checkpoint en {list(snap.next)}")
            self.launch(jid, "recover")
        else:
            self.db.event(jid, "recovery", "Grafo terminado sin estado final; revisar")
            self.db.update_job(jid, status="error", status_detail="Grafo terminado sin estado final")

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                supervise=getattr(self.db,'wake_goals',None)
                if supervise:supervise()
                prepare = getattr(self.db, 'prepare_remote_sessions', None)
                if prepare:
                    prepare()
                while True:
                    # A graph may return a never-sent job to the queue after a
                    # prerequisite changes. Do not reserve it before that graph exits.
                    with self._lock:
                        active = tuple(self._active)
                    jid = self.db.reserve_next(exclude_job_ids=active)
                    if jid is None:
                        break
                    self.launch(jid, "new")
                for job in self.db.jobs(("resuming",)):
                    try:
                        if self.busy(job["id"]):
                            continue
                        self._target(job)
                        dec = self.db.pending_decision(job["id"])
                        if dec is not None and self.engine.state(job["id"]).interrupts:
                            self.launch(job["id"], "answer", {"choice": dec["choice"], "by": dec["decided_by"],
                                                              "decision_id": dec["id"]})
                    except Exception:
                        self._recovery_error(job["id"])
            except Exception:
                log.exception("dispatcher loop")
            self._wake.wait(self.poll_s)
            self._wake.clear()

    # ------------------------------------------------------------------- runs
    def launch(self, job_id: str, mode: str, resume: dict | None = None) -> bool:
        with self._lock:
            if job_id in self._active:
                return False
            self._active.add(job_id)
        try:
            threading.Thread(target=self._run, args=(job_id, mode, resume), name=f"job-{job_id}", daemon=True).start()
        except BaseException:
            with self._lock:
                self._active.discard(job_id)
            raise
        return True

    def _park(self, job_id: str, interrupt_id: str, value: dict) -> None:
        payload = {"interrupt_id": interrupt_id, **value}
        self.db.update_job(job_id, status="needs_decision", decision_json=json.dumps(payload, ensure_ascii=False),
                           status_detail=value.get("question"))

    def _run(self, job_id: str, mode: str, resume: dict | None) -> None:
        attempts = 0
        try:
            while True:
                try:
                    outcome, iid, value = self.engine.run(job_id, mode, resume)
                    if resume and resume.get("decision_id"):
                        self.db.mark_decision_applied(resume["decision_id"])
                    if outcome == "interrupted":
                        self._park(job_id, iid, value)
                        self.db.event(job_id, "interrupt", f"Esperando decisión: {value.get('kind')}")
                    else:
                        self.db.update_job(job_id, decision_json=None)
                    return
                except Exception as e:
                    attempts += 1
                    log.error("job %s failed in graph: %s\n%s", job_id, e, traceback.format_exc())
                    self.db.event(job_id, "engine_error", f"{type(e).__name__}: {e}"[:500])
                    if attempts >= 5:
                        self.db.update_job(job_id, status="error",
                                           status_detail="Error interno repetido; se reanudará al reiniciar")
                        return
                    self._stop.wait(5 * attempts)
                    # After an exception the checkpoint holds the last completed step: resume from it.
                    mode, resume = ("answer", resume) if self.engine.state(job_id).interrupts and resume else ("recover", None)
        finally:
            with self._lock:
                self._active.discard(job_id)
            self.wake()
