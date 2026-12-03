"""Read-only views of the existing task/schedule/job records. Never dispatches work."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from urllib.parse import urlencode

from .db import ACTIVE, TERMINAL
from . import history_resolution, local_acceptance, schedule_projection, execution_projection, workspace_scope
from .task_actions import priority_available
from .timing import describe, local_label, zone

COLUMNS = (("pending", "Pendiente"), ("scheduled", "Programada"), ("ready", "En cola"),
           ("running", "En curso"), ("blocked", "Bloqueada"), ("review", "Requiere comprobación"), ("done", "Éxito técnico"), ("history", "Fallo resuelto después"), ("finished", "Horario finalizado"))
EXECUTION_FILTERS = {
    "running": ("reserved", "preparing", "waiting_agent", "sending", "running", "resuming"),
    "queued": ("queued",),
}


def payload(raw, default=None):
    try:
        return json.loads(raw) if raw else default
    except (ValueError, TypeError):
        return default


def snapshot(db, cfg, params, at, machines=(), resolution_manager=None):
    """A consistent read snapshot, not a new store. No 100/200-job window for live counts."""
    scope = workspace_scope.catalog(cfg, machines)
    c = db.conn()
    c.execute("BEGIN")
    try:
        tasks = [dict(r) for r in c.execute(
            "SELECT t.*, r.title, r.objective, r.agent_id, r.priority, r.depends_on_json, r.target_json"
            " FROM tasks t JOIN task_revisions r ON r.task_id=t.id AND r.revision=t.revision"
            " ORDER BY r.priority DESC, t.created_at DESC, t.id")]
        jobs = [dict(r) for r in c.execute(
            "SELECT rowid AS queue_order, id, task_id, task_revision, occurrence_id, project_id, agent_id, title, priority, status,"
            " status_detail, blocked_reason, decision_json, result_json, created_at, updated_at, sent_at, finished_at,"
            " cancel_requested, (SELECT state FROM intents WHERE job_id=jobs.id AND kind='send_prompt') AS send_state"
            " FROM jobs ORDER BY created_at DESC, rowid DESC")]
        for job in jobs:
            full = c.execute("SELECT * FROM jobs WHERE id=?", (job['id'],)).fetchone()
            current_acceptance = local_acceptance.view(db, full, c)
            job['acceptance'] = {k: current_acceptance[k] for k in ('required', 'state', 'label')}
            job['dependency_satisfied'] = db.dependency_succeeded(full)
            job['history_resolution'] = history_resolution.project(db, job['id'], manager=resolution_manager)
        schedules = [dict(r) for r in c.execute("SELECT * FROM schedules ORDER BY created_at, id")]
        reservations = {r["resource"]: r["job_id"] for r in c.execute("SELECT * FROM reservations")}
        paused = db.paused()
    finally:
        c.execute("ROLLBACK")
    latest, open_jobs, by_task = {}, {}, {}
    for j in jobs:
        latest.setdefault(j["task_id"], j)
        if j["status"] not in TERMINAL or j["status"] in ("control_uncertain", "control_blocked"):
            open_jobs.setdefault(j["task_id"], []).append(j)
        j["result"], j["receipt_unknown"] = execution_projection.read_object(j["result_json"])
        j["decision"], j["decision_unknown"] = execution_projection.read_object(j["decision_json"])
        # The engine keeps decision_json until the graph finishes. A resolved prompt is
        # historical once running/preparing resumes, not a new unresolved delivery.
        j["uncertain"] = j["status"] in ("uncertain", "control_uncertain") or (
            j["status"] in ("needs_decision", "resuming") and (j["send_state"] == "uncertain" or j["decision"].get("kind") == "uncertain_send"))
    for s in schedules:
        s["spec"] = schedule_projection.read_spec(s["spec_json"])
        s["description"] = describe(s["spec"]) if s["spec"] else schedule_projection.UNREADABLE
        by_task.setdefault(s["task_id"], []).append(s)
    control_issues = {j["project_id"] for j in jobs if j["status"] in ("control_uncertain", "control_blocked")}
    cards = []
    for t in tasks:
        t["schedules"] = by_task.get(t["id"], [])
        t["last_job"] = last = latest.get(t["id"])
        t["open_jobs"] = current = open_jobs.get(t["id"], [])
        t["priority_editable"] = priority_available(t["revision"], current, set(reservations.values()))
        t["job"] = current[0] if current else last
        t["recurring"] = any(s["spec"] is not None and s["spec"].kind != "once" for s in t["schedules"])
        t["pending_deps"] = [d for d in payload(t["depends_on_json"], [])
                             if not latest.get(d, {}).get("dependency_satisfied", False)]
        t["project_label"] = cfg.projects[t["project_id"]].label if t["project_id"] in cfg.projects else t["project_id"]
        t["agent_label"] = cfg.agents[t["agent_id"]].label if t["agent_id"] in cfg.agents else t["agent_id"]
        t["target"] = payload(t["target_json"], {})
        t["priority_authorized"] = workspace_scope.priority_allowed(
            cfg, t["project_id"], t["agent_id"], t["target"], scope["remote_agents"])
        t["column"] = "pending"
        # An old active/uncertain execution must not disappear behind a newer terminal execution.
        blocked = next((j for j in current if j["uncertain"] or j["status"] in ("blocked", "error", "control_blocked")
                        or (j["status"] == "needs_decision" and j["decision"].get("kind") != "no_result")), None)
        review = next((j for j in current if j["status"] == "needs_decision"), None)
        running = next((j for j in current if j["status"] in ACTIVE), None)
        if blocked:
            t["column"], t["job"] = "blocked", blocked
        elif review:
            t["column"], t["job"] = "review", review
        elif running:
            t["column"], t["job"] = "running", running
        elif current and t["project_id"] in control_issues:
            t["column"] = "blocked"
        elif current:
            t["column"] = "pending" if t["pending_deps"] else "ready"
        elif last and last['acceptance']['required'] and last['status'] == 'succeeded' and last['acceptance']['state'] != 'accepted':
            t['column'] = 'review'
        elif any(s["spec"] is None for s in t["schedules"]):
            t["column"] = "review"  # unknown timing is not scheduled/finished/success
        elif any(s["state"] == "active" for s in t["schedules"]):
            t["column"] = "scheduled"
        elif last and last["task_revision"] == t["revision"] and last.get("history_resolution", {}) and last["history_resolution"]["resolved"]:
            t["column"] = "history"  # documentary resolution, never success/acceptance
        elif last and last["task_revision"] == t["revision"] and last["status"] in ("failed", "control_uncertain", "control_blocked"):
            t["column"] = "blocked"
        elif last and last["status"] == "control_published" and not t["recurring"]:
            t["column"] = "review"
        elif t["recurring"] and t["schedules"] and all(s["state"] == "finished" for s in t["schedules"]):
            t["column"] = "finished"  # exhausted schedule, not accepted or successful delivery
        elif last and last["task_revision"] == t["revision"] and last["status"] == "succeeded" and not t["recurring"] and last["result"].get("ok") is True:
            t["column"] = "done"
        elif last and last["task_revision"] == t["revision"] and last["status"] == "succeeded" and not t["recurring"]:
            t["column"] = "review"  # imported state without linked accepted evidence is not closure
        cards.append(t)
    # Match priority/age ordering of the dispatcher's queue. This is not a promise of dispatch:
    # dependencies, project/agent reservations and permissions still govern eligibility.
    cards.sort(key=lambda t: (-t["priority"], min(((j["created_at"], j["queue_order"]) for j in t["open_jobs"]),
                                                default=(t["created_at"], 0)), t["id"]))
    filters = {k: str(params.get(k, "")) for k in ("project", "agent", "priority", "q")}
    filters["state"] = params.get("state", "") if params.get("state") in dict(COLUMNS) else ""
    execution = params.get("execution", "") if params.get("execution") in EXECUTION_FILTERS else ""
    filters["execution"] = execution
    execution_task_ids = {j["task_id"] for j in jobs if j["status"] in EXECUTION_FILTERS.get(execution, ())}
    def matches(t):
        return (not filters["project"] or t["project_id"] == filters["project"]) and (
            not filters["agent"] or t["agent_id"] == filters["agent"]) and (
            not filters["priority"] or str(t["priority"]) == filters["priority"]) and (
            not filters["q"] or filters["q"].casefold() in " ".join(
                str(t.get(k, "")) for k in ("id", "title", "objective", "project_label", "agent_label")).casefold()) and (
            not filters["state"] or t["column"] == filters["state"]) and (
            not execution or t["id"] in execution_task_ids)
    selected = [t for t in cards if matches(t)]
    ids = {t["id"] for t in selected}
    selected_jobs = [j for j in jobs if j["task_id"] in ids]
    selected_schedules = [s for s in schedules if s["task_id"] in ids]
    counts = {key: sum(t["column"] == key for t in selected) for key, _ in COLUMNS}
    attention = [j for j in selected_jobs if j["status"] in ("blocked", "uncertain", "needs_decision", "error")]
    execution_rows = [j for j in selected_jobs if j["status"] in EXECUTION_FILTERS[execution]] if execution else []
    metrics = {**{key: sum(j["status"] in statuses for j in selected_jobs)
                  for key, statuses in EXECUTION_FILTERS.items()},
               "blocked": sum(j["status"] == "blocked" for j in selected_jobs),
               "uncertain": sum(j["uncertain"] for j in selected_jobs)}
    def link(path="/tasks", **changes):
        query = {**filters, **{k: params[k] for k in ("date", "period", "tz") if params.get(k)}, **changes}
        return path + ("?" + urlencode({k: v for k, v in query.items() if v != ""}) if any(v != "" for v in query.values()) else "")
    return dict(**scope, cards=selected, all_cards=cards, jobs=selected_jobs, schedules=selected_schedules,
                execution_rows=execution_rows,
                reservations=reservations, paused=paused, filters=filters, counts=counts,
                metrics=metrics, attention=attention, columns=COLUMNS, view_link=link,
                total_tasks=len(cards), observed_at=at,
                unreadable_schedules=[s for s in selected_schedules if s["spec"] is None],
                unreadable_executions=[j for j in selected_jobs if j["receipt_unknown"] or j["decision_unknown"]])


def agenda(db, cards, schedules, params, at, default_tz):
    """Calendar of planned instants and recorded occurrences; never invents task durations."""
    tz = str(params.get("tz", default_tz))
    z = zone(tz)
    start_date = date.fromisoformat(params["date"]) if params.get("date") else datetime.fromtimestamp(at, z).date()
    period = "week" if params.get("period") == "week" else "day"
    days = 7 if period == "week" else 1
    start = datetime.combine(start_date, datetime.min.time(), z).timestamp()
    end = datetime.combine(start_date + timedelta(days=days), datetime.min.time(), z).timestamp()
    ids = {t["id"]: t for t in cards}
    entries, keys = [], set()
    for o in db.rows("SELECT o.*, j.status AS job_status, j.sent_at FROM occurrences o"
                     " LEFT JOIN jobs j ON j.id=o.job_id WHERE o.scheduled_for>=? AND o.scheduled_for<?"
                     " ORDER BY o.scheduled_for, o.id", (start, end)):
        if o["task_id"] not in ids:
            continue
        e = dict(o)
        e.update(task=ids[o["task_id"]], kind="recorded", at=o["scheduled_for"],
                 label=local_label(o["scheduled_for"], tz), href=f"/jobs/{o['job_id']}" if o["job_id"] else f"/schedules/{o['schedule_id']}")
        entries.append(e)
        keys.add((o["schedule_id"], o["scheduled_for"]))
    truncated = False
    projection_unknown = []
    for s in schedules:
        if s["spec"] is None or s["state"] != "active" or s["next_fire_utc"] is None:
            continue
        planned, limited, unknown = schedule_projection.project(
            s["spec"], max(start, s["next_fire_utc"]) - 1e-6, limit=300, until=end)
        if unknown:
            projection_unknown.append(s)
            continue
        truncated = truncated or limited
        for candidate in planned:
            if (s["id"], candidate.utc) in keys:
                continue
            entries.append(dict(task=ids[s["task_id"]], kind="planned", at=candidate.utc,
                                label=local_label(candidate.utc, tz), local_label=candidate.local,
                                exists=candidate.exists, href=f"/schedules/{s['id']}", schedule_id=s["id"]))
    entries.sort(key=lambda e: (e["at"], e["task"]["id"]))
    return dict(entries=entries, tz=tz, date=start_date.isoformat(), period=period,
                prev_date=(start_date - timedelta(days=days)).isoformat(),
                next_date=(start_date + timedelta(days=days)).isoformat(), truncated=truncated,
                projection_unknown=projection_unknown)
