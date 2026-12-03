"""Read-only presentation helpers for workload, project and execution views."""

from urllib.parse import quote, urlencode

ATTENTION = {
    "question": ("Preguntas del agente", "Responder al mismo trabajo"),
    "decision": ("Decisiones pendientes", "Ver decisión y opciones"),
    "issue": ("Bloqueos e incidencias", "Ver motivo y opciones"),
    "review": ("Entregas por revisar", "Revisar entrega"),
}


def page_of(items, raw, link, size=25):
    # Malformed or obsolete page links are safe to revisit after a filter change.
    page = int(raw) if raw and raw.isascii() and raw.isdigit() and len(raw) < 9 else 1
    last = max(1, (len(items) + size - 1) // size)
    page = min(last, max(1, page))
    start = (page - 1) * size
    return items[start:start + size], {
        "number": page, "last": last, "total": len(items),
        "previous": link(page - 1) if page > 1 else "",
        "next": link(page + 1) if page < last else "",
    }


def url(path, **params):
    return path + ("?" + urlencode({k: v for k, v in params.items() if v}) if any(params.values()) else "")


def delivery_href(card):
    return url("/projects/" + quote(card["project_id"], safe="") + "/control", delivery=card["event"]) + (
        "#delivery-" + quote(card["event"], safe=""))


def recent_deliveries(cards):
    """One recent delivery per project, plus its latest distinct incident."""
    rows, seen = [], set()
    for card in cards:
        key = card["project_id"], bool(card["issue"])
        if key not in seen:
            seen.add(key)
            rows.append(card)
    return rows


def task_step(task):
    job = task["job"]
    if job:
        entry = job.get("attention")
        if entry:
            return entry["action_label"], entry["href"]
        base = "/jobs/" + quote(job["id"], safe="")
        state = task["column"]
        resolution = job.get("history_resolution") or {}
        if job["uncertain"]:
            return "Concilia el envío original", base + "#wait-explanation"
        if resolution.get("state") in ("resolved", "partial", "stale"):
            return "Ver resolución posterior", base + "#history-resolution"
        if job["status"] == "needs_decision":
            return "Consulta la decisión pendiente", base + "#execution-decision"
        if job["acceptance"]["required"] and job["status"] == "succeeded" and job["acceptance"]["state"] != "accepted":
            return "Revisa los criterios y la aceptación", base + "#local-acceptance"
        if job["status"] == "control_published":
            return "Consulta publicación, aviso y retorno", base + "#result"
        if state == "blocked":
            return "Consulta el motivo registrado", base
        if state in ("ready", "running") or task["pending_deps"]:
            return "Consulta el estado y la espera", base + "#wait-explanation"
    upcoming = next((s for s in task["schedules"] if s["state"] == "active" and s["spec"]), None)
    if upcoming:
        return "Ver próxima ocurrencia", "/schedules/" + quote(upcoming["id"], safe="")
    if job:
        return "Ver el resultado conservado", base + "#result"
    return "Ver objetivo y criterios", "/tasks/" + quote(task["id"], safe="")


def remote_ticket(job, labels, acceptance):
    status = job["status"]
    cv, closure = job.get("clarification_view") or {}, job.get("closure") or {}
    resolution = job.get("history_resolution") or {}
    reply = cv.get("question") or {}
    receipt = closure.get("receipt") or {}
    if cv.get("can_answer") and reply.get("question_id"):
        action = "Responder a la pregunta", "#ticket-question"
    elif cv.get("unreadable") or any(a.get("answer_state") == "UNCERTAIN" for a in cv.get("attempts") or ()):
        action = "Conciliar la respuesta original", "#ticket-question"
    elif status in ("unknown", "dispatching", "uncertain", "control_uncertain"):
        action = "Conciliar el envío original", "#ticket-update"
    elif resolution.get("state") in ("resolved", "partial", "stale"):
        action = "Ver resolución posterior", "#history-resolution"
    elif closure.get("can_accept") and closure.get("integrity") and closure.get("acceptance") == "NOT_REVIEWED":
        action = "Revisar criterios y aceptación", "#ticket-result"
    elif receipt:
        action = "Leer el resultado conservado", "#ticket-result"
    else:
        action = "Consultar estado y retorno", "#ticket-update"
    return {
        "state": labels.get(status, "Estado no reconocido"), "observed_at": job.get("updated_at"),
        "observed_label": "Registro actualizado",
        "action": {"label": action[0], "href": action[1]},
        "acceptance": acceptance.get(closure.get("acceptance")) if closure.get("integrity") else None,
    }
