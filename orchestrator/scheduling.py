"""Scheduling: the clock only materialises occurrences into the existing queue.

One in-process APScheduler drives independent coalesced jobs (max_instances=1 each):
queue timing, passive return reads and the optional managed Git notifier.
The process-level flock in __main__ guarantees a single orchestrator process, and every fire is one
BEGIN IMMEDIATE transaction that inserts the occurrence (UNIQUE schedule_id+scheduled_for), its queued job
and the schedule's advanced next_fire together, so a repeated or concurrent tick cannot duplicate work.
Sending to Herdr stays exclusively in the dispatcher/engine.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone

from .db import DB, PRE_SEND, new_id, now
from .timing import Spec, SpecError, due_between, first_after, local_label

log = logging.getLogger("orchestrator.scheduling")

MIN_INTERVAL_S = 300
MIN_GRACE_S = 60


class CloneConflict(SpecError):
    """The source revision changed before a local copy was committed."""


class ScheduleTickError(RuntimeError):
    """Some due schedules failed; successful occurrences have already committed."""


def activation_after(spec: Spec, t: float) -> float:
    """Instants strictly after this value are eligible when a schedule is (re)activated or re-timed."""
    return t - (spec.grace_s if spec.kind == "once" else min(spec.grace_s, 60)) - 1e-6


class Scheduler:
    def __init__(self, db: DB, clock=time.time, on_enqueue=lambda: None, tick_s: float = 5.0, on_tick=None, on_bridge_tick=None, on_remote_tick=None):
        self.db, self.clock, self.on_enqueue, self.tick_s = db, clock, on_enqueue, tick_s
        self.on_tick = on_tick
        self.on_bridge_tick = on_bridge_tick
        self.on_remote_tick = on_remote_tick
        self._aps = None
        self._lock = threading.Lock()
        self.last_tick: float | None = None
        self.last_error: str | None = None

    # ------------------------------------------------------------ clock
    def start(self) -> None:
        from apscheduler.schedulers.background import BackgroundScheduler

        self._aps = BackgroundScheduler(timezone=timezone.utc, job_defaults={
            "coalesce": True, "max_instances": 1, "misfire_grace_time": None})
        self._aps.add_job(self._safe_tick, "interval", seconds=self.tick_s, id="orq-tick",
                          next_run_time=datetime.now(timezone.utc))
        if self.on_tick is not None:
            # Same scheduler/process, separate coalesced job: a slow read must
            # never block due-time calculation or create another CONTROL watcher.
            self._aps.add_job(self._safe_passive_tick, "interval", seconds=self.tick_s,
                              id="orq-return-read", next_run_time=datetime.now(timezone.utc))
        if self.on_bridge_tick is not None:
            self._aps.add_job(self._safe_bridge_tick, "interval", seconds=self.tick_s,
                              id="orq-managed-bridge", next_run_time=datetime.now(timezone.utc))
        if self.on_remote_tick is not None:
            self._aps.add_job(self._safe_remote_tick, "interval", seconds=self.tick_s,
                              id="orq-remote-return", next_run_time=datetime.now(timezone.utc))
        self._aps.start()

    def shutdown(self) -> None:
        if self._aps is not None:
            self._aps.shutdown(wait=False)

    @property
    def running(self) -> bool:
        return bool(self._aps and self._aps.running)

    def _safe_tick(self) -> None:
        try:
            self.tick()
            self.last_error = None
        except ScheduleTickError as e:
            # Contains only a count and fixed instructions, never retained data.
            log.error("scheduler tick: %s", e)
            self.last_error = str(e)
        except Exception as e:  # keep the clock alive; the error is shown in the UI
            log.exception("scheduler tick")
            self.last_error = f"{type(e).__name__}: {e}"

    def _safe_passive_tick(self) -> None:
        try:
            if self.on_tick is not None:
                self.on_tick()
        except Exception:
            # Do not expose adapter exceptions or let them stop the queue clock.
            log.error("Passive return read failed; retained cursors unchanged")

    def _safe_bridge_tick(self) -> None:
        try:
            if self.on_bridge_tick is not None:
                self.on_bridge_tick()
        except Exception:
            log.error("Managed bridge tick failed; durable intent must be reconciled")

    def _safe_remote_tick(self) -> None:
        try:
            if self.on_remote_tick is not None:
                self.on_remote_tick()
        except Exception:
            log.error("Remote return read failed; existing dispatches are never resent")

    def tick(self, at: float | None = None) -> dict:
        t = self.clock() if at is None else at
        out = {"queued": 0, "missed": 0, "skipped": 0, "consolidated": 0}
        failed = 0
        with self._lock:
            due = self.db.rows("SELECT id FROM schedules WHERE state='active' AND next_fire_utc IS NOT NULL"
                               " AND next_fire_utc <= ? ORDER BY next_fire_utc", (t,))
            for row in due:
                try:
                    counts = self._fire(row["id"], t)
                except Exception:
                    # _fire has its own transaction. A failed occurrence is
                    # rolled back, but cannot starve later due schedules.
                    failed += 1
                    self._schedule_error(row["id"])
                    continue
                for k, v in counts.items():
                    out[k] += v
        self.last_tick = t
        if out["queued"]:
            # Wake for committed work even when another schedule failed.
            self.on_enqueue()
        if failed:
            # Preserve tick's failure contract, after completing independent
            # work. _safe_tick must not clear the visible error after a partial
            # success. Never pass raw exception/retained contents to the UI.
            raise ScheduleTickError(
                f"{failed} programación(es) no pudieron materializarse; revisa su historial. "
                "Las demás programaciones vencidas se han comprobado.")
        return out

    def _schedule_error(self, sid: str) -> None:
        message = ("No se pudo materializar esta programación; su fecha y registros se conservan. "
                   "Revisa sus datos antes de esperar otro disparo. Las demás programaciones continúan.")
        try:
            # One fixed notice per consecutive failure episode, also across
            # restarts/concurrent schedulers. No schema or activation changes.
            with self.db.tx() as c:
                last = c.execute("SELECT kind FROM events WHERE schedule_id=? ORDER BY id DESC LIMIT 1",
                                 (sid,)).fetchone()
                if last is None or last["kind"] != "schedule_error":
                    self.db.event(None, "schedule_error", message, c, schedule_id=sid)
        except Exception:
            # Diagnostic persistence must not recreate the same starvation.
            # The aggregate error is still reported by _safe_tick.
            log.error("Failed to retain a schedule error notice; other due schedules will be checked")

    def _fire(self, sid: str, t: float) -> dict:
        out = {"queued": 0, "missed": 0, "skipped": 0, "consolidated": 0}
        db = self.db
        with db.tx() as c:
            s = c.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()
            if s is None or s["state"] != "active" or s["next_fire_utc"] is None or s["next_fire_utc"] > t:
                return out
            spec = Spec.from_json(s["spec_json"])
            due, dropped = due_between(spec, s["next_fire_utc"], t)
            task_rev = c.execute("SELECT revision FROM tasks WHERE id=?", (s["task_id"],)).fetchone()["revision"]

            def occ(cand, status, reason, coalesced=0):
                oid = new_id("o")
                cur = c.execute(
                    "INSERT OR IGNORE INTO occurrences(id, schedule_id, task_id, task_revision, schedule_revision,"
                    " scheduled_for, local_label, status, reason, coalesced, created_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (oid, sid, s["task_id"], task_rev, s["revision"], cand.utc, cand.local, status, reason,
                     coalesced, now()))
                return oid if cur.rowcount else None

            for g in (x for x in due if not x.exists):
                if occ(g, "skipped", "Hora local inexistente por cambio de hora: se omite"):
                    out["skipped"] += 1
                    db.event(None, "dst_gap", f"Omitida {g.local}: no existe en {spec.tz}", c, schedule_id=sid)
            real = [x for x in due if x.exists]
            if real:
                latest = real[-1]
                earlier = len(real) - 1 + dropped
                late = t - latest.utc
                if late > spec.grace_s:
                    if occ(latest, "missed", f"Retraso {int(late)} s > tolerancia {spec.grace_s} s; no se ejecuta",
                           earlier):
                        out["missed"] += 1
                        db.event(None, "missed", f"{latest.local} vencida fuera de tolerancia"
                                 + (f" (+{earlier} anteriores consolidadas)" if earlier else ""), c, schedule_id=sid)
                else:
                    pending = c.execute(
                        "SELECT o.id, o.job_id FROM occurrences o JOIN jobs j ON j.id=o.job_id"
                        " JOIN intents i ON i.job_id=j.id AND i.kind='send_prompt'"
                        f" WHERE o.schedule_id=? AND o.status='queued' AND j.status IN ({','.join('?' * len(PRE_SEND))})"
                        " AND i.state='planned' AND j.cancel_requested=0 ORDER BY o.scheduled_for LIMIT 1",
                        (sid, *PRE_SEND)).fetchone()
                    if pending is not None:
                        n = len(real) + dropped
                        c.execute("UPDATE occurrences SET coalesced=coalesced+? WHERE id=?", (n, pending["id"]))
                        db.event(pending["job_id"], "consolidated",
                                 f"{n} disparo(s) hasta {latest.local} consolidados en esta ocurrencia pendiente", c)
                        db.event(None, "consolidated", f"{n} disparo(s) consolidados en {pending['id']}", c,
                                 schedule_id=sid)
                        out["consolidated"] += n
                    else:
                        oid = occ(latest, "queued", None, earlier)
                        if oid:
                            rev = db.task_revision(s["task_id"], task_rev, c)
                            task = c.execute("SELECT project_id FROM tasks WHERE id=?", (s["task_id"],)).fetchone()
                            jid, _ = db.create_job(
                                dedup_key=f"occ:{oid}", project_id=task["project_id"], agent_id=rev["agent_id"],
                                title=rev["title"], instructions=rev["instructions"],
                                criteria=json.loads(rev["criteria_json"]), created_by=s["created_by"],
                                task_id=s["task_id"], task_revision=task_rev, occurrence_id=oid,
                                priority=rev["priority"], target=json.loads(rev["target_json"]), c=c)
                            c.execute("UPDATE occurrences SET job_id=? WHERE id=?", (jid, oid))
                            db.event(jid, "scheduled", f"Generado por la programación {sid} para {latest.local}"
                                     + (f" (+{earlier} disparos anteriores consolidados)" if earlier else ""), c)
                            db.event(None, "queued", f"{latest.local} → {jid}", c, schedule_id=sid)
                            out["queued"] += 1
                c.execute("UPDATE schedules SET last_fire_utc=? WHERE id=?", (latest.utc, sid))
            nxt = first_after(spec, t)
            if nxt is None:
                c.execute("UPDATE schedules SET state='finished', next_fire_utc=NULL, updated_at=? WHERE id=?",
                          (now(), sid))
                db.event(None, "finished", "Sin más ejecuciones previstas", c, schedule_id=sid)
            else:
                c.execute("UPDATE schedules SET next_fire_utc=?, updated_at=? WHERE id=?", (nxt.utc, now(), sid))
        return out


# ---------------------------------------------------------------- operations
def _next_on_activation(spec: Spec, t: float) -> float | None:
    c = first_after(spec, activation_after(spec, t))
    return c.utc if c else None


def create(db: DB, *, create_key: str, project_id: str, rev: dict, spec: Spec, activate: bool, by: str,
           at: float, clone_from: tuple[str, str] | None = None) -> tuple[str, bool]:
    spec.validate()
    if clone_from:
        activate = False  # A clone is always inert; activation is a separate existing action.
    existing = db.one("SELECT id FROM schedules WHERE create_key=?", (create_key,))
    if existing:
        return existing["id"], False
    nxt = _next_on_activation(spec, at)
    if activate and nxt is None:
        raise SpecError("No queda ninguna ejecución futura (o la fecha ya superó la tolerancia)")
    with db.tx() as c:
        if c.execute("SELECT 1 FROM schedules WHERE create_key=?", (create_key,)).fetchone():
            return c.execute("SELECT id FROM schedules WHERE create_key=?", (create_key,)).fetchone()["id"], False
        if clone_from:
            source_id, expected = clone_from
            source = c.execute("SELECT s.revision, t.revision AS task_revision, t.id AS task_id"
                               " FROM schedules s JOIN tasks t ON t.id=s.task_id WHERE s.id=?", (source_id,)).fetchone()
            if source is None or expected != f"{source['task_revision']}.{source['revision']}":
                raise CloneConflict("La programación original cambió; vuelve a abrir Clonar. No se ha guardado nada.")
            old = db.task_revision(source["task_id"], source["task_revision"], c)
            if json.loads(old["target_json"]).get("mode") == "remote_machine":
                raise CloneConflict("El origen no corresponde a esta copia local; no se ha guardado nada.")
        tid = db.create_task(c, project_id=project_id, origin="schedule", created_by=by, rev=rev)
        sid = new_id("s")
        t0 = now()
        c.execute("INSERT INTO schedules(id, task_id, create_key, revision, spec_json, state, next_fire_utc,"
                  " created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (sid, tid, create_key, 1, spec.to_json(), "active" if activate else "paused", nxt, by, t0, t0))
        c.execute("INSERT INTO schedule_revisions(schedule_id, revision, spec_json, created_by, created_at)"
                  " VALUES (?,?,?,?,?)", (sid, 1, spec.to_json(), by, t0))
        db.event(None, "created", f"Creada por {by} ({'activa' if activate else 'pausada'})", c, schedule_id=sid)
        if clone_from:
            db.event(None, "cloned", f"Copia independiente de {source_id}, revisión {expected}; original e historial conservados",
                     c, schedule_id=sid)
    return sid, True


REV_FIELDS = ("title", "objective", "agent_id", "target", "priority", "depends_on", "instructions", "criteria", "acceptance_required")


def rev_dict(row) -> dict:
    return {"title": row["title"], "objective": row["objective"], "agent_id": row["agent_id"],
            "target": json.loads(row["target_json"]), "priority": row["priority"],
            "depends_on": json.loads(row["depends_on_json"]), "instructions": row["instructions"],
            "criteria": json.loads(row["criteria_json"]), "acceptance_required": bool(row["acceptance_required"])}


def edit(db: DB, sid: str, *, expected_revision: str, rev: dict, spec: Spec, by: str, at: float) -> dict:
    """New task revision if content changed; new schedule revision if timing changed. Already-sent work is
    never touched. Unsent pending occurrences of an older task revision are superseded (cancelled, kept)."""
    spec.validate()
    rev = {"acceptance_required": False, **rev}
    with db.tx() as c:
        s = c.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()
        if s is None:
            return {"error": "not_found"}
        cur_task_rev = c.execute("SELECT revision FROM tasks WHERE id=?", (s["task_id"],)).fetchone()["revision"]
        if expected_revision != f"{cur_task_rev}.{s['revision']}":
            return {"error": "stale"}
        old = rev_dict(db.task_revision(s["task_id"], cur_task_rev, c))
        out = {"task_revision": cur_task_rev, "schedule_revision": s["revision"], "superseded": []}
        if {k: old[k] for k in REV_FIELDS} != {k: rev[k] for k in REV_FIELDS}:
            n = db.revise_task(c, s["task_id"], rev, by)
            out["task_revision"] = n
            pend = c.execute(
                "SELECT o.id, o.job_id FROM occurrences o JOIN jobs j ON j.id=o.job_id"
                " JOIN intents i ON i.job_id=j.id AND i.kind='send_prompt'"
                f" WHERE o.schedule_id=? AND o.status='queued' AND o.task_revision < ?"
                f" AND j.status IN ({','.join('?' * len(PRE_SEND))}) AND i.state='planned'",
                (sid, n, *PRE_SEND)).fetchall()
            for p in pend:
                res = db.cancel(p["job_id"], by, f"Reemplazada por la revisión {n} de la tarea", c)
                if res in ("cancelled", "requested"):
                    c.execute("UPDATE occurrences SET status='superseded', reason=? WHERE id=?",
                              (f"Revisión {n} de la tarea creada por {by} antes del envío", p["id"]))
                    out["superseded"].append(p["id"])
            db.event(None, "task_revised", f"Tarea {s['task_id']} revisión {n} por {by}"
                     + (f"; reemplazadas sin enviar: {', '.join(out['superseded'])}" if out["superseded"] else ""),
                     c, schedule_id=sid)
        if spec.to_json() != s["spec_json"]:
            n = s["revision"] + 1
            # Never re-target an instant this schedule already fired.
            after = activation_after(spec, at)
            if s["last_fire_utc"] is not None:
                after = max(after, s["last_fire_utc"])
            c_next = first_after(spec, after)
            nxt = c_next.utc if c_next else None
            c.execute("INSERT INTO schedule_revisions(schedule_id, revision, spec_json, created_by, created_at)"
                      " VALUES (?,?,?,?,?)", (sid, n, spec.to_json(), by, now()))
            state = s["state"]
            if state == "finished" and nxt is not None:
                state = "paused"
            c.execute("UPDATE schedules SET revision=?, spec_json=?, next_fire_utc=?, state=?, updated_at=?"
                      " WHERE id=?", (n, spec.to_json(), nxt, state if nxt is not None else "finished", now(), sid))
            out["schedule_revision"] = n
            db.event(None, "rescheduled", f"Horario revisión {n} por {by}; próxima: "
                     + (local_label(nxt, spec.tz) if nxt else "ninguna"), c, schedule_id=sid)
        return out


def pause(db: DB, sid: str, by: str) -> str:
    with db.tx() as c:
        s = c.execute("SELECT state FROM schedules WHERE id=?", (sid,)).fetchone()
        if s is None or s["state"] != "active":
            return "not_active"
        c.execute("UPDATE schedules SET state='paused', updated_at=? WHERE id=?", (now(), sid))
        db.event(None, "paused", f"Pausada por {by}; los trabajos ya en marcha continúan", c, schedule_id=sid)
        return "ok"


def resume(db: DB, sid: str, by: str, at: float) -> str:
    with db.tx() as c:
        s = c.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()
        if s is None or s["state"] != "paused":
            return "not_paused"
        spec = Spec.from_json(s["spec_json"])
        if spec.kind == "once":
            nxt = s["next_fire_utc"] if s["next_fire_utc"] is not None else _next_on_activation(spec, at)
            if nxt is not None and at - nxt > spec.grace_s:
                return "expired"
        else:
            skipped = len(due_between(spec, s["next_fire_utc"], at)[0]) if s["next_fire_utc"] else 0
            c2 = first_after(spec, at)
            nxt = c2.utc if c2 else None
            if skipped:
                db.event(None, "paused_skips", f"{skipped} instante(s) durante la pausa no se ejecutan", c,
                         schedule_id=sid)
        if nxt is None:
            return "expired"
        c.execute("UPDATE schedules SET state='active', next_fire_utc=?, updated_at=? WHERE id=?", (nxt, now(), sid))
        db.event(None, "resumed", f"Reanudada por {by}; próxima: {local_label(nxt, spec.tz)}", c, schedule_id=sid)
        return "ok"


def skip_next(db: DB, sid: str, by: str) -> str:
    with db.tx() as c:
        s = c.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()
        if s is None or s["next_fire_utc"] is None or s["state"] not in ("active", "paused"):
            return "nothing"
        spec = Spec.from_json(s["spec_json"])
        cand = next((x for x in due_between(spec, s["next_fire_utc"], s["next_fire_utc"])[0]), None)
        label = cand.local if cand else local_label(s["next_fire_utc"], spec.tz)
        task_rev = c.execute("SELECT revision FROM tasks WHERE id=?", (s["task_id"],)).fetchone()["revision"]
        c.execute("INSERT OR IGNORE INTO occurrences(id, schedule_id, task_id, task_revision, schedule_revision,"
                  " scheduled_for, local_label, status, reason, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (new_id("o"), sid, s["task_id"], task_rev, s["revision"], s["next_fire_utc"], label, "skipped",
                   f"Omitida por {by}", now()))
        nxt = first_after(spec, s["next_fire_utc"])
        if nxt is None:
            c.execute("UPDATE schedules SET state='finished', next_fire_utc=NULL, updated_at=? WHERE id=?",
                      (now(), sid))
        else:
            c.execute("UPDATE schedules SET next_fire_utc=?, updated_at=? WHERE id=?", (nxt.utc, now(), sid))
        db.event(None, "skipped", f"{by} omitió {label}", c, schedule_id=sid)
        return "ok"


def cancel_occurrence(db: DB, oid: str, by: str) -> str:
    with db.tx() as c:
        o = c.execute("SELECT * FROM occurrences WHERE id=?", (oid,)).fetchone()
        if o is None or o["job_id"] is None:
            return "not_found"
        res = db.cancel(o["job_id"], by, None, c)
        if res in ("cancelled", "requested"):
            db.event(None, "occurrence_cancelled", f"{by} canceló {o['local_label']} ({o['job_id']})", c,
                     schedule_id=o["schedule_id"])
        return res
