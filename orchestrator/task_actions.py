"""Small task operations on the existing queue. No dispatch or manual status transitions."""
from __future__ import annotations

from .db import TERMINAL
from .scheduling import rev_dict


def priority_available(revision, jobs, reserved_ids):
    """Only untouched queued executions of the current task revision may be reprioritised."""
    pending = [j for j in jobs if j["status"] not in TERMINAL]
    return bool(pending) and all(
        j["status"] == "queued" and j["task_revision"] == revision
        and j["sent_at"] is None and not j["cancel_requested"]
        and j["send_state"] == "planned" and j["id"] not in reserved_ids
        for j in pending)


def reprioritize(db, task_id, *, expected_revision, priority, by, authorized=None):
    """Atomically revise priority and the matching unsent queue snapshots.

    A dispatcher reservation or concurrent edit wins by returning a conflict. Work content,
    dependencies, schedule state, job ids and send intents stay unchanged. Already-sent and
    historical executions retain their original revision and evidence.
    """
    if type(priority) is not int or not -5 <= priority <= 5:
        return {"error": "invalid_priority"}
    with db.tx() as c:
        task = c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if task is None:
            return {"error": "not_found"}
        if str(task["revision"]) != str(expected_revision):
            return {"error": "stale"}
        jobs = c.execute(
            "SELECT j.*, i.state AS send_state FROM jobs j LEFT JOIN intents i"
            " ON i.job_id=j.id AND i.kind='send_prompt' WHERE j.task_id=?", (task_id,)).fetchall()
        reserved = {r["job_id"] for r in c.execute("SELECT job_id FROM reservations")}
        if not priority_available(task["revision"], jobs, reserved):
            return {"error": "not_queued"}
        try:
            revision = rev_dict(db.task_revision(task_id, task["revision"], c))
        except (ValueError, TypeError, KeyError):
            return {"error": "unauthorized"}
        if authorized is not None and not authorized(task, revision):
            return {"error": "unauthorized"}
        previous = revision["priority"]
        if previous == priority:
            return {"revision": task["revision"], "changed": False}
        revision["priority"] = priority
        new_revision = db.revise_task(c, task_id, revision, by)
        message = f"Prioridad {previous} → {priority} por {by}; revisión {new_revision}, sin reenviar"
        for job in jobs:
            if job["status"] != "queued":
                continue
            db.update_job(job["id"], c, priority=priority, task_revision=new_revision)
            c.execute("UPDATE occurrences SET task_revision=? WHERE job_id=?",
                      (new_revision, job["id"]))
            db.event(job["id"], "priority_changed", message, c)
        for s in c.execute("SELECT id FROM schedules WHERE task_id=?", (task_id,)).fetchall():
            db.event(None, "priority_changed", message, c, schedule_id=s["id"])
        return {"revision": new_revision, "changed": True}
