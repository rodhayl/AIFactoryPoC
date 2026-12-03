"""Allowlisted passive observations, never permission or a dispatch readiness gate.

The existing bridge checks native identity during discover_agents. Its observed=False
cannot distinguish an absent agent from a changed native identity. Preserve that
uncertainty rather than inventing a diagnosis or storing arbitrary remote output.
"""
from __future__ import annotations

from .acp_backends import valid_profile
from .execution_backends import ACP, BACKENDS

import math
import re
import time

ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}\Z")
THREAD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}\Z")
PHASES = {
    "idle": "Inactivo observado", "done": "Turno terminado observado",
    "working": "Ocupado observado", "blocked": "Bloqueado observado",
    "unknown": "Desconocido", "control_channel": "Canal CONTROL, no estado del agente",
}
IDENTITIES = {
    "matched": "Coincide con el vínculo y el hilo nativo",
    "unverified": "No verificada: agente ausente o identidad cambiada",
    "mismatch": "No coincide con el vínculo registrado",
    "unknown": "No comprobada", "channel_only": "Sólo canal; hilo nativo no comprobado",
}
ACP_DIAGNOSTICS = {
    'acp_connected_unbound': 'Conexión ACP verificada. Falta vincular una sesión exacta del proyecto.',
    'acp_auth_required': 'El proveedor requiere iniciar sesión; ningún encargo fue enviado.',
    'acp_launcher_unavailable': 'El lanzador ACP en esta máquina no está disponible o no es verificable.',
    'acp_session_unverified': 'El perfil no pudo verificar la conversación configurada.',
    'acp_unavailable': 'El puente no pudo verificar la disponibilidad ACP.',
}
DIAGNOSTICS = {
    **ACP_DIAGNOSTICS,
    "": "",
    "incomplete": "Consulta solicitada sin resultado confirmado. Puede seguir pendiente o haber sido interrumpida; recarga la ficha o solicita otra consulta explícita.",
    "not_checked": "Consulta el estado de los agentes después de verificar las capacidades.",
    "missing": "El agente registrado no figura en la respuesta. Revisa su vínculo sin crear otro hilo.",
    "unverified": "El puente no verificó la identidad nativa. Revisa el agente y el hilo existentes.",
    "mismatch": "El vínculo observado cambió. Revisa capacidades e identidad antes de enviar.",
    "ambiguous": "La respuesta contiene vínculos ambiguos. Revisa la configuración del puente.",
    "unknown_phase": "Identidad comprobada, pero el runtime no declaró un estado reconocido.",
    "native_session_unloaded": "El hilo registrado está descargado. Los encargos ordinarios buscan una única sesión cargada del mismo proyecto si el puente admite esa selección.",
    "control_channel": "La consulta sólo acredita el canal CONTROL; no que su agente esté libre.",
    "read_failed": "No se pudo consultar el puente. Comprueba la conexión y vuelve a consultar; no se envió trabajo.",
    "identity": "La respuesta no corresponde al destino firmado. Revisa la identidad del puente.",
    "protocol": "Respuesta de descubrimiento incompatible. Revisa la versión y el diagnóstico del puente.",
    "unpaired": "Falta la clave compartida del servicio central. Configúrala por la vía autorizada, nunca en este formulario.",
}


def expected_agents(machine, project):
    """Only identities already advertised in capabilities or explicitly authorized."""
    rows, seen = [], set()
    value = machine.get("capabilities", {}).get(project, {})
    projects = value.get("projects", []) if isinstance(value, dict) else []
    for entry in projects if isinstance(projects, list) else []:
        if not isinstance(entry, dict) or entry.get("project_id") != project:
            continue
        agents = entry.get("agents", [])
        for item in agents if isinstance(agents, list) else []:
            if not isinstance(item, dict):
                continue
            aid, thread, backend = item.get("agent_id"), item.get("thread_id"), item.get("backend")
            if not isinstance(aid, str) or not ID.fullmatch(aid) or not isinstance(thread, str) or not THREAD.fullmatch(thread):
                continue
            key = aid, thread
            if key in seen:
                continue
            seen.add(key)
            profile = item.get('profile')
            rows.append({"project_id": project, "agent_id": aid, "thread_id": thread,
                         "backend": _known(backend, BACKENDS, "unknown"),
                         "profile": profile if valid_profile(backend, profile) else ""})
    for aid in machine.get("agents", {}).get(project, []):
        if not any(row["agent_id"] == aid for row in rows):
            rows.append({"project_id": project, "agent_id": aid, "thread_id": "", "backend": "unknown", "profile": ""})
    return rows


def unknown_agents(machine, project, diagnostic):
    return [{**row, "identity": "unknown", "phase": "unknown", "diagnostic": diagnostic}
            for row in expected_agents(machine, project)]


def normalize_agents(machine, project, values):
    """Return no raw remote strings; unfamiliar or ambiguous data stays unknown."""
    if not isinstance(values, list) or any(not isinstance(row, dict) for row in values):
        raise ValueError("invalid discovery list")
    if any(row.get("project_id") != project for row in values):
        raise ValueError("invalid discovery scope")
    rows = []
    for expected in expected_agents(machine, project):
        row = {**expected, "identity": "unknown", "phase": "unknown", "diagnostic": "missing"}
        same_agent = [x for x in values if x.get("agent_id") == expected["agent_id"]]
        matches = [x for x in same_agent if x.get("thread_id") == expected["thread_id"]]
        if len(matches) > 1:
            row["diagnostic"] = "ambiguous"
        elif not matches:
            if same_agent:
                row.update(identity="mismatch", diagnostic="mismatch")
        else:
            item = matches[0]
            if item.get("backend") != expected["backend"] or expected["backend"] == "unknown":
                row.update(identity="mismatch", diagnostic="mismatch")
            elif expected['profile'] and item.get('profile') != expected['profile']:
                row.update(identity="mismatch", diagnostic="mismatch")
            elif item.get("observed") is not True:
                diagnostic = (_known(item.get('diagnostic'), ACP_DIAGNOSTICS, 'unverified')
                              if expected['backend'] in ACP else 'unverified')
                row.update(identity="unverified", diagnostic=diagnostic)
            elif expected["backend"] == "control":
                row.update(identity="channel_only", phase="control_channel", diagnostic="control_channel")
            else:
                phase = item.get("phase")
                row.update(identity="matched", phase=phase if isinstance(phase, str) and phase in PHASES and phase != "control_channel" else "unknown")
                row["diagnostic"] = "unknown_phase" if row["phase"] == "unknown" else ""
                if expected["backend"] == "codex" and item.get("diagnostic") == "native_session_unloaded":
                    row["diagnostic"] = "native_session_unloaded"
        rows.append(row)
    return rows


def age_label(checked_at, now):
    age = max(0, int(now - checked_at))
    if age < 60:
        return f"hace {age} s"
    if age < 3600:
        return f"hace {age // 60} min"
    if age < 86400:
        return f"hace {age // 3600} h"
    return f"hace {age // 86400} días"


def _known(value, choices, default):
    return value if isinstance(value, str) and value in choices else default


def presentation(machine, *, now=None):
    """Pure retained read. Invalid persisted fields fail closed without breaking GET."""
    now = time.time() if now is None else now
    retained = machine.get("availability", {})
    retained = retained if isinstance(retained, dict) else {}
    result = []
    for project in machine["projects"]:
        observation = retained.get(project, {})
        observation = observation if isinstance(observation, dict) else {}
        rows = observation.get("agents", [])
        rows = rows if isinstance(rows, list) else []
        checked_at = observation.get("checked_at")
        if type(checked_at) not in (int, float) or not math.isfinite(checked_at):
            checked_at = None
        diagnostic = _known(observation.get("diagnostic", "not_checked"), DIAGNOSTICS, "protocol")
        out = {"project_id": project, "checked_at": checked_at,
               "age_label": age_label(checked_at, now) if checked_at is not None else "",
               "diagnostic": DIAGNOSTICS[diagnostic], "agents": []}
        for expected in expected_agents(machine, project):
            matches = [row for row in rows if isinstance(row, dict) and all(row.get(k) == expected[k]
                       for k in ("project_id", "agent_id", "thread_id", "backend"))]
            row = matches[0] if len(matches) == 1 else {}
            identity = _known(row.get("identity"), IDENTITIES, "unknown")
            phase = _known(row.get("phase"), PHASES, "unknown")
            row_diagnostic = _known(row.get("diagnostic", "not_checked"), DIAGNOSTICS, "protocol")
            if identity not in ("matched", "channel_only") or row_diagnostic == "protocol":
                phase = "unknown"
            out["agents"].append({**expected, "authorized": expected["agent_id"] in machine["agents"].get(project, []),
                                  "phase_label": PHASES[phase], "identity_label": IDENTITIES[identity],
                                  "diagnostic_label": DIAGNOSTICS[row_diagnostic]})
        result.append(out)
    return result
