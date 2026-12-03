"""Read-only discovery: observed Herdr sessions do not become configured destinations."""
from __future__ import annotations

import time
from collections import Counter

from .herdr import HerdrError


STATUS_LABELS = {
    "idle": "Inactivo", "done": "Turno terminado", "working": "Trabajando",
    "blocked": "Espera una respuesta o permiso", "unknown": "Desconocido",
}


def _text(record, *keys):
    for key in keys:
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def discover(herdr, cfg, reservations, paused, filters, *, clock=time.time):
    """One CLI list, projected without writes, prompts, pane reads or process inspection.

    Only the exact managed name relates a session to a configured agent/project pair.
    Paths, kinds and similar names are information, never authority or dispatch inputs.
    No successful snapshot is reused after an error.
    """
    observed, seen, warnings = [], set(), []
    query_ok = True
    try:
        records = herdr.agent_list()
        if not isinstance(records, list):
            raise ValueError("invalid agent list")
    except (HerdrError, ValueError, KeyError, TypeError):
        records, query_ok = [], False
        warnings.append("No se pudo consultar Herdr. Se conserva la configuración; el estado de los agentes es desconocido.")
    partial = False
    for record in records:
        if not isinstance(record, dict):
            partial = True
            continue
        # Whitelist display fields. Do not expose arbitrary CLI payloads, prompts or secrets.
        row = {
            "name": _text(record, "name", "agent"),
            "kind": _text(record, "kind", "agent_kind"),
            "status": _text(record, "agent_status"),
            "pane": _text(record, "pane_id"),
            "terminal": _text(record, "terminal_id"),
            "workspace": _text(record, "workspace_id"),
            "cwd": _text(record, "cwd"),
        }
        if not any(row[k] for k in ("name", "pane", "terminal")):
            partial = True
            continue
        key = tuple(row.values())
        if key in seen:
            continue
        seen.add(key)
        observed.append(row)
    if partial:
        warnings.append("Herdr devolvió registros incompletos. Se muestran los identificables; una ausencia no confirma que el agente esté detenido.")
    counts = Counter(row["name"] for row in observed if row["name"])
    configured = {}
    for agent in cfg.agents.values():
        for pid in dict.fromkeys(agent.projects):
            project = cfg.projects.get(pid)
            if project is not None:
                configured[agent.herdr_name(pid)] = (agent, project)

    rows = []
    observed_names = {row["name"] for row in observed}
    for raw in observed + [{"name": name} for name in configured if name not in observed_names]:
        row = {k: raw.get(k, "") for k in ("name", "kind", "status", "pane", "terminal", "workspace", "cwd")}
        binding = configured.get(row["name"])
        agent, project = binding if binding else (None, None)
        row.update(
            observed=raw in observed, configured=binding is not None,
            agent_id=agent.id if agent else "", agent_label=agent.label if agent else "",
            project_id=project.id if project else "", project_label=project.label if project else "",
            configured_kind=agent.kind if agent else "", ambiguous=counts[row["name"]] > 1,
            dispatch_configured=bool(project and project.mode == "herdr"), reservations=[],
        )
        resources = [("Agente", "agent:" + agent.id), ("Proyecto", "project:" + project.id)] if binding else []
        # Same conversation resource used by DB.resources, not an inferred owner.
        resources.append(("Conversación", "conversation:" + row["name"]))
        for label, resource in resources:
            if reservations.get(resource):
                row["reservations"].append({"label": label, "job_id": reservations[resource]})
        if not query_ok or (not row["observed"] and partial):
            row["status_label"] = "Sin consulta fiable"
        elif not row["observed"]:
            row["status_label"] = "No observado en esta consulta"
        else:
            row["status_label"] = STATUS_LABELS.get(row["status"], row["status"] or "Desconocido")
        if not row["dispatch_configured"]:
            row["availability"] = "Sólo observación; no es un destino configurado."
        elif row["ambiguous"]:
            row["availability"] = "Identidad ambigua en Herdr; no se puede afirmar disponibilidad."
        elif not query_ok or partial and not row["observed"]:
            row["availability"] = "Disponibilidad desconocida."
        elif paused:
            row["availability"] = "Nuevos despachos pausados."
        elif row["reservations"]:
            row["availability"] = "Hay una reserva registrada."
        elif not row["observed"]:
            row["availability"] = "Configurado, sin sesión observada; un encargo puede requerir arranque."
        elif row["status"] in ("idle", "done"):
            row["availability"] = "Sin ocupación indicada por Herdr; el despacho debe volver a comprobar el destino."
        elif row["status"] == "working":
            row["availability"] = "Ocupado según Herdr."
        elif row["status"] == "blocked":
            row["availability"] = "Requiere atención en Herdr; aquí no se conceden permisos."
        else:
            row["availability"] = "Disponibilidad desconocida."
        if filters.get("project") and row["project_id"] != filters["project"]:
            continue
        if filters.get("agent") and row["agent_id"] != filters["agent"]:
            continue
        query = filters.get("q", "").strip().casefold()
        if query and query not in " ".join(str(row[k]) for k in (
                "name", "kind", "pane", "terminal", "workspace", "cwd", "agent_label", "project_label")).casefold():
            continue
        rows.append(row)
    rows.sort(key=lambda row: (not row["configured"], row["name"].casefold(), row["pane"], row["terminal"]))
    return {"rows": rows, "observed_at": clock(), "query_ok": query_ok, "partial": partial,
            "warnings": warnings, "observed_count": len(observed), "configured_count": len(configured),
            "filtered": any(filters.get(k) for k in ("project", "agent", "q"))}
