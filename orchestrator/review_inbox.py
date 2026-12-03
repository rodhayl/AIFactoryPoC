"""Read-only projections over execution records and the separate shadow-review store."""
import json
from urllib.parse import urlencode

from .reviews import ReviewError, source_identity, stored_result
from .db import ACTIVE, TERMINAL

CATEGORIES = {"pending": "Sin revisar", "available": "Revisión disponible", "partial": "Parcial",
              "incomplete": "Incompleta", "insufficient": "Necesita evidencia", "conflict": "Evidencia contradictoria",
              "error": "Error o interrupción", "running": "Evaluación en curso", "stale": "Desactualizada",
              "unverified": "Vigencia no comprobada"}
PROGRESS = {"complete": "Completa según revisión", "partial": "Parcial", "incomplete": "Incompleta",
            "undetermined": "Indeterminada", "not_started": "No iniciada", "in_progress": "En curso",
            "cancelled": "Cancelada", "stale": "Desactualizada"}
TECHNICAL = ("queued", *ACTIVE, *TERMINAL)


def freshness(review, current_source):
    """Validity now, not a mutation of the stored historical result. Profile edits are separate."""
    result = review.get("result") or {}
    result = result if isinstance(result, dict) else {}
    audit = result.get("audit") or {}
    source = audit.get("source") if isinstance(audit, dict) else None
    if not isinstance(source, dict) or source.get("schema") != "review-source/1" or not source.get("hash"):
        return "unverified"
    if current_source is None or current_source != source or review["state"] == "stale" or result.get("progress") == "stale":
        return "stale"
    return "current"


def review_summary(review, current_source, profiles):
    if review is None:
        return {"category": "pending", "freshness": "not_reviewed", "review": None, "progress": None}
    result = review.get("result") or {}
    result = result if isinstance(result, dict) else {}
    valid = freshness(review, current_source)
    progress = result.get("progress")
    if valid == "stale": category = "stale"
    elif review["state"] in ("error", "interrupted"): category = "error"
    elif review["state"] == "running": category = "running"
    elif valid == "unverified": category = "unverified"
    elif any(c.get("conflict") for c in result.get("criteria", []) if isinstance(c, dict)): category = "conflict"
    elif progress == "undetermined": category = "insufficient"
    elif progress in ("partial", "incomplete"): category = progress
    else: category = "available"
    current_profile = profiles.get(review["profile_id"])
    return {"category": category, "freshness": valid, "review": review, "progress": progress,
            "profile_changed": current_profile is None or current_profile["revision"] != review["profile_revision"],
            "current_profile_revision": current_profile["revision"] if current_profile else None}


def _latest(store, jobs, simulated, provider):
    """Latest per execution *within* the selected origin/provider, never a latest-overall shortcut."""
    if not jobs: return {}
    rows = store.conn().execute(
        "SELECT * FROM reviews WHERE job_id IN (" + ",".join("?" for _ in jobs) + ") AND simulated=? ORDER BY created_at DESC,id DESC",
        (*jobs, int(simulated)))
    latest = {}
    for row in rows:
        if row["job_id"] in latest: continue
        record = dict(row)
        record["result"] = stored_result(record["result"])
        audit = (record["result"] or {}).get("audit") or {}
        # Never attribute historical reviews to today's possibly edited profile provider.
        if provider and audit.get("provider") != provider: continue
        latest[row["job_id"]] = record
    return latest


def inbox(db, store, filters=None, *, page=1, page_size=40):
    filters = {k: str(v) for k, v in (filters or {}).items() if v != ""}
    if set(filters) - {"project", "job", "technical", "category", "provider", "origin"}:
        raise ReviewError("Filtro desconocido.")
    if any(len(v) > 100 for v in filters.values()) or type(page) is not int or not 1 <= page <= 100000 or not 1 <= page_size <= 100:
        raise ReviewError("Filtro o página fuera de rango.")
    origin = filters.get("origin", "model")
    if origin not in ("model", "simulation") or filters.get("category", "") not in ("", *CATEGORIES):
        raise ReviewError("Origen o resultado no válido.")
    filters["origin"] = origin
    clauses, args = [], []
    for key, column in (("project", "project_id"), ("job", "id"), ("technical", "status")):
        if filters.get(key):
            clauses.append(column + "=?")
            args.append(filters[key])
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    profiles = {p["id"]: p for p in store.profiles()}
    items, matched, offset = [], 0, 0
    start = (page - 1) * page_size
    while True:
        jobs = db.rows("SELECT id,task_id,task_revision,project_id,title,status,created_at FROM jobs" + where +
                       " ORDER BY created_at DESC,id DESC LIMIT 100 OFFSET ?", (*args, offset))
        if not jobs: break
        ids = [j["id"] for j in jobs]
        selected = _latest(store, ids, origin == "simulation", filters.get("provider", ""))
        other = _latest(store, ids, origin != "simulation", "")
        for j in jobs:
            identity = source_identity(db, j["id"])
            summary = review_summary(selected.get(j["id"]), identity, profiles)
            if filters.get("category") and summary["category"] != filters["category"]: continue
            if matched >= start:
                items.append({"job": dict(j), **summary,
                              "other": review_summary(other.get(j["id"]), identity, profiles)})
            matched += 1
            if len(items) > page_size: break
        if len(items) > page_size or len(jobs) < 100: break
        offset += len(jobs)
    def link(n): return "/reviews?" + urlencode({**filters, "page": n})
    return {"items": items[:page_size], "filters": filters, "page": page,
            "next_url": link(page + 1) if len(items) > page_size else None,
            "previous_url": link(page - 1) if page > 1 else None,
            "origin": origin, "categories": CATEGORIES, "progress_labels": PROGRESS,
            "technical_states": TECHNICAL}
