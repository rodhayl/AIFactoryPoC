"""Parse and validate the schedule form (create, edit, preview). No side effects."""
from __future__ import annotations

import re
from datetime import datetime, timezone

from .config import Config
from .herdr import Herdr, HerdrError
from .scheduling import MIN_GRACE_S, MIN_INTERVAL_S
from .timing import Spec, SpecError, parse_hhmm, parse_local

UNITS = {"min": 60, "h": 3600, "d": 86400}
TASK_ID_RE = re.compile(r"^t[0-9a-f]{10}$")


def capture_target(herdr: Herdr, cfg: Config, agent_id: str, project_id: str) -> dict:
    """Current identity of the agent's conversation, for pinning. Raises ValueError if unavailable."""
    name = cfg.agents[agent_id].herdr_name(project_id)
    try:
        info = herdr.agent_get(name)
        conv = herdr.conversation_of(info.get("pane_id"), info) if info else None
    except HerdrError as e:
        raise ValueError(f"Herdr no accesible ({e.code})")
    if info is None:
        raise ValueError(f"El agente {name} no está en marcha: no hay conversación que fijar")
    return {"mode": "pinned", "herdr_socket": herdr.socket, "herdr_name": name, "pane_id": info.get("pane_id"),
            "terminal_id": info.get("terminal_id"), "workspace_id": info.get("workspace_id"),
            "conversation_id": (conv or {}).get("id"), "conversation_source": (conv or {}).get("source"),
            "pinned_at": datetime.now(timezone.utc).timestamp()}


def local_input(utc: float | None, tz: str) -> str:
    if utc is None:
        return ""
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(utc, timezone.utc).astimezone(ZoneInfo(tz)).strftime("%Y-%m-%dT%H:%M")


def form_from_existing(task_rev, spec: Spec, project_id: str) -> dict:
    import json
    target = json.loads(task_rev["target_json"])
    f = {"title": task_rev["title"], "objective": task_rev["objective"], "project": project_id,
         "agent": task_rev["agent_id"], "target_mode": "control" if target.get("mode") == "control" else ("keep" if target.get("mode") == "pinned" else "managed"),
         "priority": str(task_rev["priority"]), "acceptance_required": "1" if task_rev["acceptance_required"] else "", "depends_on": json.loads(task_rev["depends_on_json"]),
         "instructions": task_rev["instructions"], "criteria": "\n".join(json.loads(task_rev["criteria_json"])),
         "kind": spec.kind, "tz": spec.tz, "grace_min": str(spec.grace_s // 60),
         "end": local_input(spec.end_utc, spec.tz), "times": ", ".join(spec.times),
         "weekdays": [str(w) for w in spec.weekdays], "run_at": "", "start": "", "interval_n": "", "interval_unit": "h"}
    if spec.kind == "once":
        f["run_at"] = local_input(spec.start_utc, spec.tz)
    else:
        f["start"] = local_input(spec.start_utc, spec.tz)
    if spec.kind == "interval":
        s = spec.interval_s
        unit = "d" if s % 86400 == 0 else "h" if s % 3600 == 0 else "min"
        f["interval_n"], f["interval_unit"] = str(s // UNITS[unit]), unit
    return f


def raw_fields(form) -> dict:
    g = lambda k: str(form.get(k, "")).strip()  # noqa: E731
    return {"title": g("title"), "objective": g("objective"), "project": g("project"), "agent": g("agent"),
            "acceptance_required": g("acceptance_required"), "target_mode": g("target_mode") or "managed", "priority": g("priority") or "0",
            "depends_on": [str(x) for x in form.getlist("depends_on") if str(x).strip()],
            "instructions": g("instructions"), "criteria": str(form.get("criteria", "")),
            "kind": g("kind"), "tz": g("tz"), "run_at": g("run_at"), "start": g("start"), "end": g("end"),
            "interval_n": g("interval_n"), "interval_unit": g("interval_unit") or "h", "times": g("times"),
            "weekdays": [str(x) for x in form.getlist("weekdays")], "grace_min": g("grace_min") or "15",
            "pin_terminal": g("pin_terminal"), "pin_conversation": g("pin_conversation"),
            "control_channel_sha256": g("control_channel_sha256")}


def validate(f: dict, cfg: Config, known_tasks: set[str], now: float, editing: bool = False) -> tuple[dict | None, Spec | None, list[str]]:
    """Returns (rev without target, spec, errors)."""
    errors: list[str] = []
    project = cfg.projects.get(f["project"])
    agent = cfg.agents.get(f["agent"])
    if project is None:
        errors.append("Proyecto no configurado")
    is_control = bool(project and project.mode == "control")
    if is_control:
        if not project.control_delivery or not project.control_delivery.enabled:
            errors.append("Canal de publicación CONTROL no configurado o desactivado; no se entrega ningún encargo")
        if f['agent'] != 'control' or f['target_mode'] != 'control':
            errors.append("Elige Propietario CONTROL existente y Publicar en CONTROL; no se crea otro ejecutor")
    else:
        if agent is None or (project is not None and f["project"] not in agent.projects):
            errors.append("Agente no autorizado para ese proyecto")
        if f["target_mode"] not in ("managed", "pin_current") + (("keep",) if editing else ()):
            errors.append("Destino no válido")
    if not 1 <= len(f["title"]) <= 120:
        errors.append("El título debe tener entre 1 y 120 caracteres")
    if len(f["objective"]) > 500:
        errors.append("El objetivo admite como máximo 500 caracteres")
    if not 1 <= len(f["instructions"]) <= 8000:
        errors.append("Las instrucciones deben tener entre 1 y 8000 caracteres")
    if f.get("acceptance_required", "") not in ("", "0", "1"):
        errors.append("Elección de aceptación no válida")
    if is_control and f.get("acceptance_required") == "1":
        errors.append("CONTROL conserva su propio cierre; no admite aceptación local")
    criteria = [c.strip() for c in f["criteria"].splitlines() if c.strip()]
    if not 1 <= len(criteria) <= 10 or any(len(c) > 300 for c in criteria):
        errors.append("Indica entre 1 y 10 criterios de aceptación (máx. 300 caracteres cada uno)")
    try:
        priority = int(f["priority"])
        if not -5 <= priority <= 5:
            raise ValueError
    except ValueError:
        errors.append("Prioridad entre -5 y 5")
        priority = 0
    deps = list(dict.fromkeys(f["depends_on"]))
    if any(not TASK_ID_RE.match(d) or d not in known_tasks for d in deps) or len(deps) > 10:
        errors.append("Dependencia desconocida")
    spec = None
    try:
        grace_min = int(f["grace_min"])
        if not MIN_GRACE_S // 60 <= grace_min <= 1440:
            raise SpecError("La tolerancia al retraso debe estar entre 1 y 1440 minutos")
        tz = f["tz"]
        end = parse_local(f["end"], tz) if f["end"] and f["kind"] != "once" else None
        if f["kind"] == "once":
            if not f["run_at"]:
                raise SpecError("Indica la fecha y hora")
            spec = Spec("once", tz, parse_local(f["run_at"], tz), None, grace_s=grace_min * 60)
        elif f["kind"] == "interval":
            try:
                n = int(f["interval_n"])
            except ValueError:
                raise SpecError("Indica cada cuánto tiempo")
            if f["interval_unit"] not in UNITS or n <= 0:
                raise SpecError("Intervalo no válido")
            iv = n * UNITS[f["interval_unit"]]
            if iv < MIN_INTERVAL_S:
                raise SpecError(f"El intervalo mínimo es {MIN_INTERVAL_S // 60} minutos")
            start = parse_local(f["start"], tz) if f["start"] else now
            spec = Spec("interval", tz, start, end, interval_s=iv, grace_s=grace_min * 60)
        elif f["kind"] == "daily":
            times = tuple(sorted({parse_hhmm(t).strftime("%H:%M") for t in re.split(r"[,\s]+", f["times"]) if t}))
            if not 1 <= len(times) <= 24:
                raise SpecError("Indica entre 1 y 24 horas (HH:MM)")
            try:
                weekdays = tuple(sorted({int(w) for w in f["weekdays"]}))
            except ValueError:
                raise SpecError("Día de la semana no válido")
            start = parse_local(f["start"], tz) if f["start"] else now
            spec = Spec("daily", tz, start, end, times=times, weekdays=weekdays, grace_s=grace_min * 60)
        else:
            raise SpecError("Elige el tipo de programación")
        spec.validate()
    except (SpecError, ValueError) as e:
        errors.append(str(e))
        spec = None
    if errors:
        return None, None, errors
    rev = {"title": f["title"], "objective": f["objective"] or f["title"], "agent_id": f["agent"],
           "acceptance_required": f.get("acceptance_required") == "1", "priority": priority, "depends_on": deps, "instructions": f["instructions"], "criteria": criteria}
    return rev, spec, []
