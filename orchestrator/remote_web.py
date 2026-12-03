"""Private remote-machine onboarding. Reads never connect or execute a plan.

The manager is the authority for scope, revisions, deduplication and remote I/O.
This module only translates explicit, CSRF-protected forms into that contract.
"""
from __future__ import annotations

import json
import re
import secrets
import time
import uuid
from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.responses import PlainTextResponse, RedirectResponse
from starlette.routing import Route

from .remote_machines import RemoteMachineError, RemoteMachineManager, require_remote_maintenance
from .remote_availability import presentation as observed_availability
from .timing import Spec, SpecError, describe, local_label, parse_hhmm, parse_local, preview
from .scheduling import MIN_GRACE_S, MIN_INTERVAL_S
from .schedule_form import local_input
from . import wait_explanation, history_resolution
from .work_view import remote_ticket as ticket_view
from .coordinator_view import backend_label, transport_label
from .acp_backends import valid_profile

STATUS = {
    "unpaired": ("Sin enlazar", "Registra el puente localmente y verifica sus capacidades."),
    "probed": ("Capacidades consultadas", "Revisa el alcance autorizado antes de activar."),
    "ready": ("Habilitada", "El alta está habilitada. Cada trabajo requiere su propia evidencia."),
    "paused": ("Pausada", "No se solicitan trabajos nuevos. Lo ya iniciado no se cancela."),
    "disabled": ("Deshabilitada", "El registro y sus evidencias se conservan. Revisa el alcance y vuelve a verificar antes de habilitar."),
    "error": ("Requiere atención", "Revisa el diagnóstico y vuelve a verificar; no se reintenta un efecto incierto."),
}
ACTIONS = {
    "activate": "Habilitar máquina", "pause": "Pausar nuevos trabajos", "resume": "Reanudar máquina",
    "disable": "Deshabilitar máquina", "prepare_update": "Preparar actualización",
    "prepare_rollback": "Preparar reversión", "prepare_uninstall": "Preparar desinstalación",
}
KEY = re.compile(r"[A-Za-z0-9_-]{16,64}\Z")
ID = re.compile(r"[a-z][a-z0-9_-]{0,47}\Z")


SCOPE_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}\Z")
TICKET_STATES = {
    "dispatching": "Intento de envío registrado", "sent": "Enviado · recepción por verificar",
    "unknown": "Envío incierto", "uncertain": "Envío incierto", "control_uncertain": "Publicación incierta",
    "queued": "En cola", "running": "En ejecución", "blocked": "Bloqueado", "error": "Error registrado",
    "succeeded": "Éxito técnico", "failed": "Fallo técnico", "cancelled": "Cancelado",
}
ACCEPTANCE_STATES = {"NOT_REVIEWED": "Pendiente de aceptación", "ACCEPTED": "Aceptación registrada",
                     "REJECTED": "Rechazada"}


def observed_capabilities(machine):
    """Small allowlisted presentation, tolerant of a malformed/partial remote report."""
    out = []
    capabilities = machine.get("capabilities", {})
    if not isinstance(capabilities, dict):
        return out
    for pid in machine["projects"]:
        result = capabilities.get(pid, {})
        if not isinstance(result, dict):
            continue
        protocol = result.get("protocol")
        row = {"project_id": pid, "protocol": protocol[:128] if isinstance(protocol, str) else "No declarado",
               "announced": False, "agents": []}
        projects = result.get("projects")
        for project in projects if isinstance(projects, list) else []:
            if not isinstance(project, dict) or project.get("project_id") != pid:
                continue
            row["announced"] = True
            agents = project.get("agents")
            for agent in agents if isinstance(agents, list) else []:
                if not isinstance(agent, dict) or not isinstance(agent.get("agent_id"), str) or not SCOPE_ID.fullmatch(agent["agent_id"]):
                    continue
                operations = agent.get("operations")
                backend, thread = agent.get("backend"), agent.get("thread_id")
                profile = agent.get('profile')
                if not valid_profile(backend, profile):
                    profile = ''
                row["agents"].append({"agent_id": agent["agent_id"],
                                      "thread_id": thread if isinstance(thread, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}", thread) else "",
                                      "profile": profile,
                                      "backend": backend[:128] if isinstance(backend, str) else "No declarado",
                                      "operations": [x[:64] for x in operations[:32] if isinstance(x, str)] if isinstance(operations, list) else [],
                                      "dispatch_enabled": agent.get("dispatch_enabled") is True})
        out.append(row)
    return out


def scope_options(cfg, machine=None):
    """Local suggestions plus this remote machine; never requires local directories."""
    projects = {pid: {"id": pid, "label": p.label, "agents": {}, "known": True}
                for pid, p in cfg.projects.items()}
    for aid, agent in cfg.agents.items():
        for pid in agent.projects:
            if pid in projects:
                projects[pid]["agents"][aid] = {"id": aid, "label": agent.label, "kind": agent.kind, "known": True}
    if machine:
        for pid in machine["projects"]:
            projects.setdefault(pid, {"id": pid, "label": pid, "agents": {}})
            projects[pid]["authorized"] = True
            for aid in machine["agents"].get(pid, []):
                entry = projects[pid]["agents"].setdefault(aid, {"id": aid, "label": aid, "kind": "Sin backend observado"})
                entry["authorized"] = True
        for project in observed_capabilities(machine):
            pid = project["project_id"]
            projects[pid]["observed"] = project["announced"]
            for agent in project["agents"]:
                aid = agent["agent_id"]
                entry = projects[pid]["agents"].setdefault(aid, {"id": aid, "label": aid, "kind": agent["backend"]})
                entry["observed"] = True
    return [{**value, "agents": list(value["agents"].values())} for value in projects.values()]


def scope_fields(form, cfg, machine=None):
    """Permission is the explicit POST, not the inventory or a guessed local path."""
    options = {p["id"]: p for p in scope_options(cfg, machine)}
    selected = list(dict.fromkeys(str(p) for p in form.getlist("projects")))
    if any(p not in options for p in selected):
        raise ValueError("Hay un proyecto no ofrecido por el formulario. Introduce su ID en proyectos remotos para autorizarlo explícitamente.")
    remote = [p.strip() for p in re.split(r"[,\n]", str(form.get("remote_project_ids", ""))) if p.strip()]
    if any(not SCOPE_ID.fullmatch(p) for p in remote) or len(remote) > 100:
        raise ValueError("Los IDs de proyectos remotos deben ser nombres simples, separados por coma o línea (máximo 100).")
    projects = list(dict.fromkeys(selected + remote))
    if not projects:
        raise ValueError("Selecciona o introduce al menos un proyecto para verificar su puente.")
    agents = {}
    for name in form:
        if name.startswith("agents__"):
            pid = name.removeprefix("agents__")
            offered = {a["id"] for a in options.get(pid, {}).get("agents", [])}
            values = list(dict.fromkeys(str(a) for a in form.getlist(name)))
            if values and pid not in projects:
                raise ValueError("Selecciona el proyecto antes de autorizar sus agentes.")
            if pid not in options or any(a not in offered for a in values):
                raise ValueError("La combinación de proyecto y agente no figura entre las opciones configuradas u observadas.")
            if pid in projects:
                agents[pid] = values
    return {"projects": projects, "agents": {p: agents.get(p, []) for p in projects}}


def draft_fields(form, cfg, machine=None):
    # Deliberately no passwords, tokens, shell snippets or private keys in forms/drafts.
    out = {key: str(form.get(key, ""))[:200] for key in ("id", "label", "address", "port", "request_key")}
    out["remote_project_ids"] = str(form.get("remote_project_ids", ""))[:6600]
    options = {p["id"]: {a["id"] for a in p["agents"]} for p in scope_options(cfg, machine)}
    out["projects"] = [p for p in form.getlist("projects") if p in options]
    out["agents"] = {p: [a for a in form.getlist("agents__" + p) if a in offered] for p, offered in options.items()}
    return out


def revision_and_key(form):
    raw = str(form.get("revision", ""))
    if not raw.isdigit() or len(raw) > 12:
        raise ValueError("La revisión del formulario no es válida. Abre de nuevo la ficha.")
    key = str(form.get("request_key", ""))
    if not KEY.fullmatch(key):
        raise ValueError("La identidad de la solicitud no es válida. Recarga la página.")
    return int(raw), key


def capability_targets(machine, cfg):
    """Only exact, observed project/agent/thread triples are selectable."""
    targets, ambiguous = {}, set()
    for project in observed_capabilities(machine):
        pid = project["project_id"]
        for agent in project["agents"]:
            aid, thread = agent["agent_id"], agent["thread_id"]
            if (aid not in machine["agents"].get(pid, []) or not thread or "|" in thread
                    or not agent["dispatch_enabled"] or "dispatch" not in agent["operations"]):
                continue
            value = "|".join((pid, aid, thread))
            if value in targets:
                ambiguous.add(value)
            targets[value] = {"value": value, "project_id": pid, "agent_id": aid, "thread_id": thread,
                              "backend": agent["backend"], "backend_label": backend_label(agent["backend"]),
                              "profile": agent["profile"],
                              "transport": machine.get("transport", "https"),
                              "transport_label": transport_label(machine.get("transport", "https")),
                              "label": f"{cfg.projects[pid].label if pid in cfg.projects else pid} / {cfg.agents[aid].label if aid in cfg.agents else aid} / {thread}"}
    return [target for key, target in targets.items() if key not in ambiguous]


SCHEDULE_FIELDS = ("delivery", "kind", "tz", "run_at", "start", "end", "interval_n", "interval_unit", "times", "grace_min")


def schedule_spec(form, now):
    """Use the same timing model, limits and wall-clock rules as local schedules."""
    kind, tz = str(form.get("kind", "")), str(form.get("tz", ""))
    try:
        grace = int(str(form.get("grace_min", "15"))) * 60
    except ValueError:
        raise SpecError("La tolerancia debe ser un número entero de minutos.") from None
    if not MIN_GRACE_S <= grace <= 1440 * 60:
        raise SpecError("La tolerancia al retraso debe estar entre 1 y 1440 minutos.")
    end = parse_local(str(form["end"]), tz) if form.get("end") and kind != "once" else None
    if kind == "once":
        return Spec(kind, tz, parse_local(str(form.get("run_at", "")), tz), grace_s=grace).validate()
    start = parse_local(str(form["start"]), tz) if form.get("start") else now
    if kind == "interval":
        units = {"min": 60, "h": 3600, "d": 86400}
        try:
            interval = int(str(form.get("interval_n", ""))) * units[str(form.get("interval_unit", "h"))]
        except (ValueError, KeyError):
            raise SpecError("Indica un intervalo entero y una unidad válida.") from None
        if interval < MIN_INTERVAL_S:
            raise SpecError(f"El intervalo mínimo es {MIN_INTERVAL_S // 60} minutos.")
        return Spec(kind, tz, start, end, interval_s=interval, grace_s=grace).validate()
    if kind == "daily":
        times = tuple(sorted({parse_hhmm(t).strftime("%H:%M") for t in re.split(r"[,\s]+", str(form.get("times", ""))) if t}))
        if not 1 <= len(times) <= 24:
            raise SpecError("Indica entre 1 y 24 horas locales (HH:MM).")
        try:
            weekdays = tuple(sorted({int(str(w)) for w in form.getlist("weekdays")}))
        except ValueError:
            raise SpecError("Día de la semana no válido.") from None
        return Spec(kind, tz, start, end, times=times, weekdays=weekdays, grace_s=grace).validate()
    raise SpecError("Elige una programación: una vez, intervalo u horas locales.")


def job_draft(form):
    draft = {key: str(form.get(key, "")) for key in ("request_key", "target", "title", "instructions", "criteria", "preview_revision")}
    draft["supervision"] = str(form.get("supervision", "project"))
    draft["dependencies"] = [str(x) for x in form.getlist("dependencies")]
    draft.update({key: str(form.get(key, "")) for key in SCHEDULE_FIELDS})
    draft["weekdays"] = [str(x) for x in form.getlist("weekdays")]
    draft["activate"] = form.get("activate") == "yes"
    return draft


def schedule_draft(schedule, *, clone=False, request_key=None):
    payload = schedule["payload"]
    spec = Spec.from_json(schedule["spec_json"])
    draft = {"request_key": request_key or uuid.uuid4().hex, "base_revision": schedule["base_revision"],
             "target": "|".join(payload[k] for k in ("project_id", "agent_id", "thread_id")),
             "title": payload["title"], "instructions": payload["instructions"], "criteria": "\n".join(payload["criteria"]),
             "dependencies": list(payload["dependencies"]), "delivery": "schedule", "kind": spec.kind,
             "tz": spec.tz, "run_at": "", "start": "", "end": local_input(spec.end_utc, spec.tz),
             "interval_n": "", "interval_unit": "h", "times": ", ".join(spec.times),
             "weekdays": [str(x) for x in spec.weekdays], "grace_min": str(spec.grace_s // 60),
             "activate": not clone and schedule["state"] == "active"}
    draft["run_at" if spec.kind == "once" else "start"] = local_input(spec.start_utc, spec.tz)
    if spec.kind == "interval":
        unit = "d" if spec.interval_s % 86400 == 0 else "h" if spec.interval_s % 3600 == 0 else "min"
        draft.update(interval_unit=unit, interval_n=str(spec.interval_s // {"min":60,"h":3600,"d":86400}[unit]))
    return draft


def request_payload(draft, machine, dependencies, cfg, *, project_id=None):
    target = next((t for t in capability_targets(machine, cfg) if t["value"] == draft["target"]), None)
    if not target or (project_id is not None and target["project_id"] != project_id):
        raise ValueError("El proyecto, agente e hilo no están autorizados y verificados para este encargo o programación. Vuelve a verificar la máquina.")
    predecessors = {j["id"]: j for j in dependencies}
    if any(d not in predecessors or predecessors[d]["identity"]["project_id"] != target["project_id"] for d in draft["dependencies"]):
        raise ValueError("Las dependencias deben tener aceptación válida y pertenecer al mismo proyecto.")
    payload = {key: target[key] for key in ("project_id", "agent_id", "thread_id")}
    payload.update(title=draft["title"], instructions=draft["instructions"],
                   criteria=[s.strip() for s in draft["criteria"].splitlines() if s.strip()], dependencies=draft["dependencies"])
    return payload


def routes(cfg, render, checked_form, manager=None, *, clock=time.time, bridges=None):
    manager = manager if manager is not None else RemoteMachineManager(cfg)

    def context(machine=None):
        return {"remote_status": STATUS, "remote_actions": ACTIONS,
                "scope_options": scope_options(cfg, machine),
                "remote_request_key": lambda: secrets.token_hex(16)}

    def list_page(request, machines, *, draft=None, errors=None, status=200):
        from .coordinator_view import acp_profiles, control_destinations, retained_control_activity
        machines = [{**machine, 'observed_agents': observed_availability(machine, now=clock()),
                     'session_ui': getattr(manager, 'session_recovery_view', lambda mid: None)(machine['id'])}
                    for machine in machines]
        controls = control_destinations(cfg, machines, bridges.view() if bridges else [],
                                        retained_control_activity(cfg, getattr(manager, 'db', None)))
        return render(request, "remote_machines.html", status_code=status, machines=machines,
                      control_destinations=controls, acp_profiles=[row for row in acp_profiles(cfg, machines, getattr(manager, 'db', None))
                                                                  if not row['href']], draft=draft or {"port": 9444, "projects": [], "agents": {},
                                      "request_key": secrets.token_urlsafe(24)}, errors=errors or [], **context())

    def detail_page(request, machine, *, errors=None, status=200, scope_draft=None, preparation_draft=None, binding_draft=None):
        from .remote_admin_ssh import LABELS
        admin = None if machine.get('transport') == 'local' else getattr(manager, 'admin', None)
        records = admin.records(machine['id']) if admin else []
        inventory = next((r for r in records if r.get('action') == 'bindings_inventory'), None)
        offered = ((inventory or {}).get('plan') or {}).get('binding_inventory', {}) if (inventory or {}).get('phase') in ('prepared', 'observed') else {}
        project = request.query_params.get("project", "")
        return render(request, "remote_machine.html", status_code=status, machine=machine,
                      settings_project=project if project in machine["projects"] else "",
                      admin_profile=admin.configured(machine['id']) if admin else None,
                      admin_records=records, admin_labels=LABELS,
                      binding_inventory=offered, binding_inventory_id=(inventory or {}).get('id', ''),
                      binding_draft=binding_draft or {"revision": machine["revision"], "candidates": []},
                      scope_draft=scope_draft if scope_draft is not None else machine,
                      preparation_draft=preparation_draft or {"release_sha": "", "revision": machine["revision"]},
                      observed_targets=capability_targets(machine, cfg),
                      observed_capabilities=observed_capabilities(machine),
                      observed_availability=observed_availability(machine),
                      session_recovery=getattr(manager, 'session_recovery_view', lambda mid: None)(machine['id']),
                      errors=errors or [], **context(machine))

    def failure(request, exc):
        code = getattr(exc, "code", "invalid")
        status = 409 if code in {"stale", "revision_conflict", "conflict", "request_conflict"} else 400
        if code in {"not_found", "unknown_machine"}:
            status = 404
        if code in {"offline", "transport", "unavailable", "timeout", "projection_pending"}:
            status = 503
        return status

    async def machines(request):
        rows = await run_in_threadpool(manager.list_machines)
        return list_page(request, rows)

    async def register(request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        draft = draft_fields(form, cfg)
        try:
            if not ID.fullmatch(draft["id"]):
                raise ValueError("Usa un identificador de máquina en minúsculas, sin espacios (hasta 48 caracteres).")
            if not KEY.fullmatch(draft["request_key"]):
                raise ValueError("La identidad de la solicitud no es válida. Recarga la página.")
            port = int(draft["port"])
            if not 1 <= port <= 65535:
                raise ValueError("El puerto debe estar entre 1 y 65535.")
            payload = {key: draft[key] for key in ("id", "label", "address")}
            payload.update(port=port, **scope_fields(form, cfg))
            saved = await run_in_threadpool(manager.register, payload, draft["request_key"], request.state.login)
        except (RemoteMachineError, ValueError) as exc:
            return list_page(request, await run_in_threadpool(manager.list_machines),
                             draft=draft, errors=[str(exc)], status=failure(request, exc))
        return RedirectResponse("/machines/" + quote(saved["id"], safe=""), status_code=303)

    async def machine(request):
        try:
            item = await run_in_threadpool(manager.get_machine, request.path_params["mid"])
        except RemoteMachineError as exc:
            return render(request, "error.html", status_code=failure(request, exc), errors=[str(exc)],
                          return_url="/machines", return_label="Volver a máquinas")
        return detail_page(request, item)

    async def recover_session(request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse('Token CSRF no válido; recarga la página', status_code=403)
        mid = request.path_params['mid']
        try:
            revision, key = revision_and_key(form)
            await run_in_threadpool(manager.recover_session, mid, revision, key, request.state.login,
                                    auto_open=form.get('auto_open') == 'yes')
        except (RemoteMachineError, ValueError) as exc:
            try:
                item = await run_in_threadpool(manager.get_machine, mid)
            except RemoteMachineError:
                return PlainTextResponse('No existe este destino', status_code=404)
            return detail_page(request, item, errors=[str(exc)], status=failure(request, exc))
        return RedirectResponse('/machines/' + quote(mid, safe='') + '#session-recovery', status_code=303)

    async def close_session(request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse('Token CSRF no válido; recarga la página', status_code=403)
        mid = request.path_params['mid']
        try:
            revision, key = revision_and_key(form)
            await run_in_threadpool(manager.close_session, mid, revision, key, request.state.login)
        except (RemoteMachineError, ValueError) as exc:
            try:
                item = await run_in_threadpool(manager.get_machine, mid)
            except RemoteMachineError:
                return PlainTextResponse('No existe este destino', status_code=404)
            return detail_page(request, item, errors=[str(exc)], status=failure(request, exc))
        return RedirectResponse('/machines/' + quote(mid, safe='') + '#session-recovery', status_code=303)

    async def maintenance(request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        mid = request.path_params['mid']
        try:
            current = await run_in_threadpool(manager.get_machine, mid)
            require_remote_maintenance(current)
            if form.get('confirm_ssh') != 'yes':
                raise ValueError('Confirma el destino y la operación SSH existente.')
            if request.url.path.endswith('/prepare'):
                revision, key = revision_and_key(form)
                action = str(form.get('action', ''))
                selected_sha = str(form.get('release_sha', ''))
                extra = {}
                if action == 'prepare_release':
                    if not re.fullmatch(r'[0-9a-f]{40}', selected_sha):
                        raise ValueError('Selecciona el SHA Git completo de 40 caracteres; no se acepta una rama móvil.')
                    extra['release_sha'] = selected_sha
                elif selected_sha:
                    raise ValueError('El SHA de preparación sólo corresponde a preparar una release.')
                backup_id = str(form.get('backup_id', ''))
                if action in ('offline_verify', 'offline_restore_test'):
                    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{15,99}', backup_id):
                        raise ValueError('Selecciona el ID de una copia previa válida.')
                    extra['backup_id'] = backup_id
                elif backup_id:
                    raise ValueError('El ID de copia sólo corresponde a verificar o ensayar una copia previa.')
                record = await run_in_threadpool(manager.admin.prepare, mid, action,
                                                revision, key, request.state.login, **extra)
            else:
                if form.get('confirm_effect') != 'yes':
                    raise ValueError('Confirma la aplicación del plan y sus efectos sobre el servicio propio.')
                record = await run_in_threadpool(manager.admin.apply, mid, request.path_params['rid'],
                                                str(form.get('expected_sha', '')), str(form.get('expected_plan', '')),
                                                request.state.login)
            status = 409 if record['phase'] in ('uncertain', 'failed') else 200
            return detail_page(request, await run_in_threadpool(manager.get_machine, mid), status=status)
        except (RemoteMachineError, ValueError) as exc:
            return detail_page(request, await run_in_threadpool(manager.get_machine, mid),
                               errors=[str(exc)], status=failure(request, exc),
                               preparation_draft={"release_sha": str(form.get("release_sha", ""))[:40],
                                                  "revision": str(form.get("revision", ""))[:12],
                                                  "request_key": str(form.get("request_key", ""))[:64]})

    async def prepare_bindings(request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        mid = request.path_params["mid"]
        draft = {"revision": str(form.get("revision", ""))[:12], "request_key": str(form.get("request_key", ""))[:64],
                 "candidates": [str(x) for x in form.getlist("candidate_id") if re.fullmatch(r'[0-9a-f]{64}', str(x))],
                 "allow_dispatch": form.get("allow_dispatch") == "yes"}
        scope_saved = False
        try:
            revision, key = revision_and_key(form)
            machine = await run_in_threadpool(manager.get_machine, mid)
            require_remote_maintenance(machine)
            if machine["revision"] != revision:
                raise RemoteMachineError("revision_conflict", "La máquina cambió; recarga la ficha antes de autorizar destinos")
            if machine["status"] == "ready":
                raise ValueError("Pausa los nuevos trabajos antes de ampliar vínculos: aplicar recarga el puente compartido.")
            if form.get("confirm_scope") != "yes":
                raise ValueError("Confirma el alcance central exacto de los destinos elegidos.")
            records = await run_in_threadpool(manager.admin.records, mid)
            inventory = next((r for r in records if r.get("action") == "bindings_inventory"), None)
            if not inventory or inventory["id"] != form.get("inventory_id") or inventory.get("phase") not in ("prepared", "observed"):
                raise ValueError("Consulta de nuevo el inventario antes de seleccionar destinos.")
            candidates = {x["candidate_id"]: x for x in inventory["plan"]["binding_inventory"]["candidates"]}
            selected = list(form.getlist("candidate_id"))
            if not selected or len(set(selected)) != len(selected) or any(x not in candidates or candidates[x].get("existing") for x in selected):
                raise ValueError("Selecciona destinos nuevos del inventario retenido, sin repetir vínculos.")
            dispatch = draft["allow_dispatch"]
            handoff = form.get("confirm_handoff") == "yes"
            if dispatch and not handoff:
                raise ValueError("Para habilitar despacho confirma el relevo y la conciliación del hilo existente.")
            projects = list(machine["projects"])
            agents = {p: list(machine["agents"].get(p, [])) for p in projects}
            for candidate_id in selected:
                candidate = candidates[candidate_id]
                pid, aid = candidate["project_id"], candidate["agent_id"]
                if pid not in projects: projects.append(pid); agents[pid] = []
                if dispatch and aid not in agents[pid]: agents[pid].append(aid)
            if projects != machine["projects"] or agents != machine["agents"]:
                machine = await run_in_threadpool(manager.configure, mid, {"projects": projects, "agents": agents}, revision,
                                                 request.state.login, "bindings-" + key)
                scope_saved = True
            selection = [{"candidate_id": x, "dispatch_enabled": dispatch, "handoff_confirmed": handoff if dispatch else False} for x in selected]
            record = await run_in_threadpool(manager.admin.prepare, mid, "add_bindings", machine["revision"], key,
                                            request.state.login, binding_selection=selection)
            errors = ["El alcance central se guardó; el plan remoto no pudo verificarse. Los vínculos del puente no se han aplicado."] if scope_saved and record["phase"] == "failed" else []
            return detail_page(request, await run_in_threadpool(manager.get_machine, mid), errors=errors,
                               status=409 if record["phase"] in ("failed", "uncertain") else 200,
                               binding_draft={**draft, "revision": machine["revision"], "request_key": secrets.token_urlsafe(24)})
        except (RemoteMachineError, ValueError) as exc:
            message = str(exc)
            if scope_saved: message = "El alcance central se guardó. " + message
            return detail_page(request, await run_in_threadpool(manager.get_machine, mid), errors=[message],
                               status=failure(request, exc), binding_draft=draft)

    async def change(request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        mid = request.path_params["mid"]
        settings_project = ""
        try:
            revision, key = revision_and_key(form)
            if request.url.path.endswith("/verify"):
                await run_in_threadpool(manager.verify, mid, revision, request.state.login, key)
            elif request.url.path.endswith("/availability"):
                await run_in_threadpool(manager.discover_agents, mid, revision, request.state.login, key)
            elif request.url.path.endswith("/scope"):
                current = await run_in_threadpool(manager.get_machine, mid)
                scope = scope_fields(form, cfg, current)
                await run_in_threadpool(manager.configure, mid, scope, revision, request.state.login, key)
                pid = request.query_params.get("project", "")
                if pid in scope["projects"]:
                    settings_project = pid
            else:
                action = str(form.get("action", ""))
                if action not in ACTIONS:
                    raise ValueError("Operación no permitida.")
                if action.startswith("prepare_") and form.get("confirm_plan") != "yes":
                    raise ValueError("Confirma que deseas preparar el plan. No se ejecutará remotamente.")
                await run_in_threadpool(manager.action, mid, action, revision, key, request.state.login)
        except (RemoteMachineError, ValueError) as exc:
            try:
                item = await run_in_threadpool(manager.get_machine, mid)
            except RemoteMachineError:
                return render(request, "error.html", status_code=404, errors=["No existe esta máquina."],
                              return_url="/machines", return_label="Volver a máquinas")
            # Retain scope choices for correction, but never silently adopt a new base revision.
            scope_draft = draft_fields(form, cfg, item) if request.url.path.endswith("/scope") else None
            if scope_draft is not None:
                scope_draft["revision"] = str(form.get("revision", ""))
                scope_draft["request_key"] = str(form.get("request_key", ""))
            return detail_page(request, item, errors=[str(exc)], status=failure(request, exc),
                               scope_draft=scope_draft)
        destination = "/machines/" + quote(mid, safe="")
        if settings_project:
            destination += "?project=" + quote(settings_project, safe="") + "#machine-scope"
        return RedirectResponse(destination, status_code=303)

    def jobs_context(mid, selected=None):
        item = manager.get_machine(mid)
        warnings = []
        jobs = manager.list_jobs(mid, warnings=warnings)
        if selected is not None:
            jobs = [job for job in jobs if selected in (job["id"], job.get("primary_job_id"))]
        # Read the same retained main-queue diagnosis used by the local detail.
        # This is a SELECT-only projection, never a bridge or provider refresh.
        db = getattr(manager, "db", None)
        for job in jobs:
            job["wait_info"] = None
            job["history_resolution"] = history_resolution.project(db, job["primary_job_id"], manager=manager) if db is not None and job.get("primary_job_id") else None
            job['execution_backend_label'] = backend_label(job.get('backend'))
            job['source_channel'] = None
            job['ticket_note'] = None
            if db is not None and job.get("primary_job_id") and selected is not None:
                job["supervision"] = db.one("SELECT goal,name FROM goal_attempts WHERE job=?", (job["primary_job_id"],))
            if db is not None and job.get("primary_job_id"):
                try:
                    primary = db.job(job["primary_job_id"])
                    if primary is not None and not isinstance(json.loads(primary["target_json"] or "{}"), dict):
                        raise ValueError("Invalid retained target shape")
                    target = json.loads(primary['target_json'] or '{}') if primary is not None else {}
                    job["may_supervise"] = (selected is not None and not job.get("supervision")
                        and primary is not None and primary["status"] in ("queued","running","uncertain","blocked","starting")
                        and target.get("mode") == "remote_machine" and not primary["occurrence_id"]
                        and not target.get("local_deployment") and not job.get("session_policy"))
                    source = target.get('source_channel')
                    if isinstance(source, dict):
                        job['source_channel'] = {key: source[key] for key in ('channel', 'request_id')
                                                 if isinstance(source.get(key), str)}
                    if job['id'].startswith('queued-'):
                        configured = next((t for t in capability_targets(item, cfg)
                            if (t['project_id'], t['agent_id'], t['thread_id']) ==
                            tuple(job['identity'].get(k) for k in ('project_id', 'agent_id', 'thread_id'))), None)
                        job['configured_backend_label'] = configured['backend_label'] if configured else 'Backend no acreditado'
                    job["wait_info"] = wait_explanation.explain(db, job["primary_job_id"], at=clock())
                    if cfg.prepare_tickets and selected is not None and primary is not None:
                        from .ticket_preparation import visible_note, unavailable_reason
                        job['ticket_note'] = visible_note(db, primary)
                        if not job['ticket_note']:
                            job['preparation_reason'] = unavailable_reason(db, primary)
                except (ValueError, TypeError, KeyError, AttributeError):
                    job["wait_error"] = "No se puede interpretar el diagnóstico conservado de esta ejecución."
        # Accepted predecessors can belong to another remote machine, but must share the project.
        dependencies = []
        if selected is None:
            for host in manager.list_machines():
                candidates = jobs if host["id"] == mid else manager.list_jobs(host["id"], warnings=warnings)
                dependencies.extend(j for j in candidates if (j.get("closure") or {}).get("dependency_satisfied"))
        # A malformed queue target may have been seen from several machines.
        warnings = list({(w["source"], w["record_id"], w["message"]): w for w in warnings}.values())
        return item, jobs, dependencies, warnings

    async def job_page(request, *, draft=None, errors=None, status=200, accept_draft=None, accept_job_id=None,
                       reject_draft=None, reject_job_id=None, clarification_draft=None, clarification_job_id=None):
        selected = request.path_params.get("jid")
        standalone = bool(selected and (request.method == "GET" or request.query_params.get("detail") == "1"))
        try:
            item, jobs, dependencies, warnings = await run_in_threadpool(jobs_context, request.path_params["mid"],
                                                                       selected if standalone else None)
        except RemoteMachineError as exc:
            return render(request, "error.html", status_code=failure(request, exc), errors=[str(exc)],
                          return_url="/machines", return_label="Volver a máquinas")
        if standalone:
            if len(jobs) != 1:
                return render(request, "error.html", status_code=409 if jobs else 404,
                              errors=["La ejecución seleccionada es ambigua." if jobs else
                                      "La ejecución no está disponible en los registros legibles de esta máquina."],
                              return_url="/machines/" + quote(item["id"], safe="") + "/jobs",
                              return_label="Volver a trabajos de esta máquina")
            job = jobs[0]
            pid, aid = job["identity"]["project_id"], job["identity"]["agent_id"]
            from . import status_diagnosis
            diagnosis=await run_in_threadpool(status_diagnosis.view,bridges,item["id"],job.get("primary_job_id"))
            return render(request, "remote_ticket.html", status_code=status, machine=item, job=job,
                          standalone=True, diagnosis=diagnosis, diagnosis_token="ui-"+secrets.token_hex(16), ticket=ticket_view(job, TICKET_STATES, ACCEPTANCE_STATES),
                          technical_labels=TICKET_STATES, acceptance_labels=ACCEPTANCE_STATES,
                          project_label=cfg.projects[pid].label if pid in cfg.projects else pid,
                          agent_label=cfg.agents[aid].label if aid in cfg.agents else aid,
                          errors=errors or [], accept_draft=accept_draft or {}, accept_job_id=accept_job_id,
                          reject_draft=reject_draft or {}, reject_job_id=reject_job_id,
                          clarification_draft=clarification_draft or {}, clarification_job_id=clarification_job_id,
                          **context())
        targets = capability_targets(item, cfg)
        if draft is None:
            selected = request.query_params.get('target', '')
            draft = {"request_key": secrets.token_urlsafe(24), "dependencies": [], "delivery": "now",
                     "kind": "once", "tz": cfg.default_tz, "grace_min": "15", "weekdays": [], "activate": False,
                     "target": selected if any(t['value'] == selected for t in targets) else ''}
            if selected and not draft['target']:
                errors = [*(errors or []), 'El destino del enlace ya no está autorizado y verificado; no se ha elegido otro.']
        return render(request, "remote_jobs.html", status_code=status, machine=item, jobs=jobs,
                      targets=targets, dependencies=dependencies, job_warnings=warnings,
                      schedules=await run_in_threadpool(manager.list_schedules, item["id"]),
                      schedule_description=lambda raw: describe(Spec.from_json(raw)),
                      schedule_next=lambda row: local_label(row["next_fire_utc"], Spec.from_json(row["spec_json"]).tz) if row["next_fire_utc"] is not None else "—",
                      draft=draft,
                      errors=errors or [], accept_draft=accept_draft or {}, accept_job_id=accept_job_id,
                      reject_draft=reject_draft or {}, reject_job_id=reject_job_id,
                      clarification_draft=clarification_draft or {}, clarification_job_id=clarification_job_id, **context())

    async def send_job(request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        draft = job_draft(form)
        if request.url.path.endswith('/form'):
            return await job_page(request, draft=draft)
        try:
            if not KEY.fullmatch(draft["request_key"]):
                raise ValueError("La identidad de la solicitud no es válida. Recarga la página.")
            is_preview = request.url.path.endswith('/preview')
            if not is_preview and form.get("confirm_send") != "yes":
                raise ValueError("Confirma el envío al agente e hilo seleccionados.")
            mid = request.path_params["mid"]
            machine, jobs, dependencies, _ = await run_in_threadpool(jobs_context, mid)
            if not is_preview and draft['preview_revision'] and draft['preview_revision'] != str(machine['revision']):
                raise RemoteMachineError('conflict', 'La configuración del destino cambió desde la vista previa. Revisa de nuevo antes de guardar; no se ha creado trabajo.')
            payload = request_payload(draft, machine, dependencies, cfg)
            delivery = draft["delivery"] or "now"
            if delivery not in ('now', 'schedule'):
                raise ValueError("Elige si quieres encolar ahora o crear una programación.")
            if draft["supervision"] not in ("project","direct","gemma") or (delivery == "schedule" and draft["supervision"] == "gemma"):
                raise ValueError("Selecciona un envío inmediato para supervisarlo con Gemma.")
            spec = schedule_spec(form, clock()) if delivery == 'schedule' else None
            if is_preview:
                # Same retained authority and input validation as the final manager
                # call. No queue/job/schedule, journal, wake or transport mutation.
                await run_in_threadpool(manager._submission, mid, payload,
                                       active=delivery == 'now' or draft['activate'])
                if spec is not None:
                    spec.validate()
                target = next(t for t in capability_targets(machine, cfg) if t['value'] == draft['target'])
                draft['preview_revision'] = str(machine['revision'])
                return render(request, 'remote_job_preview.html', machine=machine, draft=draft,
                              payload=payload, target=target, delivery=delivery, spec=spec,
                              schedule_summary=describe(spec) if spec is not None else '',
                              upcoming=[candidate['local'] + ' · ' + candidate['utc_label'] +
                                        (' · hora local inexistente (no se ejecuta)' if not candidate['exists'] else '') +
                                        (' · instante pasado' if candidate['late'] else '')
                                        for candidate in preview(spec, clock(), 6)] if spec is not None else [],
                              **context())
            if delivery == "now":
                options = {} if draft["supervision"] == "project" else {"supervision":draft["supervision"]}
                await run_in_threadpool(manager.enqueue, mid, payload, draft["request_key"], request.state.login, **options)
            else:
                await run_in_threadpool(manager.schedule, mid, payload, spec, draft["activate"], draft["request_key"], request.state.login)
        except (RemoteMachineError, ValueError) as exc:
            return await job_page(request, draft=draft, errors=[str(exc)], status=failure(request, exc))
        return RedirectResponse("/machines/" + quote(mid, safe="") + "/jobs", status_code=303)

    async def job_change(request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        mid, jid = request.path_params["mid"], request.path_params["jid"]
        try:
            if request.url.path.endswith("/refresh"):
                await run_in_threadpool(manager.refresh_job, mid, jid, request.state.login)
            elif request.url.path.endswith("/answer-clarification"):
                revision, key = revision_and_key(form)
                if form.get("confirm_factual") != "yes":
                    raise ValueError("Confirma que respondes sólo una aclaración factual, sin conceder permisos, aprobar seguridad o cambiar el encargo.")
                await run_in_threadpool(manager.answer_clarification, mid, jid, revision,
                                       str(form.get("question_id", "")), str(form.get("expected_question_sha256", "")),
                                       key, str(form.get("answer_text", "")), request.state.login)
            elif request.url.path.endswith("/correct-result"):
                revision, key = revision_and_key(form)
                if form.get("confirm_correction") != "yes":
                    raise ValueError("Confirma la petición de corrección del recibo al mismo agente, sin repetir el trabajo.")
                await run_in_threadpool(manager.request_result_correction, mid, jid, revision,
                                       str(form.get("expected_result_sha256", "")), key, request.state.login)
            else:
                revision, _ = revision_and_key(form)
                evidence = str(form.get("evidence", "")).strip()
                rejecting = request.url.path.endswith("/reject")
                confirmation = "confirm_reject" if rejecting else "confirm_accept"
                if form.get(confirmation) != "yes" or not evidence or len(evidence) > 4000:
                    raise ValueError("Describe la evidencia que comprobaste y confirma el rechazo (hasta 4000 caracteres)." if rejecting else
                                     "Describe la evidencia que comprobaste y confirma la aceptación (hasta 4000 caracteres).")
                operation = manager.reject_job if rejecting else manager.accept_job
                await run_in_threadpool(operation, mid, jid, revision, request.state.login, evidence)
        except (RemoteMachineError, ValueError) as exc:
            from .reviews import contains_secret
            raw_answer = str(form.get("answer_text", ""))
            safe_answer = "" if contains_secret(raw_answer) else raw_answer[:8000]
            return await job_page(request, errors=[str(exc)], status=failure(request, exc),
                                  clarification_draft={**{k:str(form.get(k,""))[:200] for k in
                                      ("revision","request_key","question_id","expected_question_sha256")},
                                      "answer_text":safe_answer,"partial":len(raw_answer)>8000,"redacted":bool(raw_answer and not safe_answer)},
                                  clarification_job_id=jid if request.url.path.endswith("/answer-clarification") else None,
                                  accept_draft={"revision": str(form.get("revision", "")),
                                                "evidence": str(form.get("evidence", ""))[:4000]},
                                  accept_job_id=jid if request.url.path.endswith("/accept") and getattr(exc, "code", None) != "projection_pending" else None,
                                  reject_draft={"revision": str(form.get("revision", "")),
                                                "evidence": str(form.get("evidence", ""))[:4000]},
                                  reject_job_id=jid if request.url.path.endswith("/reject") and getattr(exc, "code", None) != "projection_pending" else None)
        destination = "/machines/" + quote(mid, safe="") + "/jobs"
        if request.query_params.get("detail") == "1":
            return RedirectResponse(destination + "/" + quote(jid.removeprefix("queued-"), safe=""),
                                    status_code=303)
        return RedirectResponse(destination + "#job-" + quote(jid, safe=""), status_code=303)

    async def schedule_change(request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        mid, sid = request.path_params["mid"], request.path_params["sid"]
        try:
            revision, _ = revision_and_key(form)
            action = str(form.get("action", ""))
            if action not in {"pause", "resume", "skip"}:
                raise ValueError("Operación de programación no permitida.")
            await run_in_threadpool(manager.schedule_action, mid, sid, action, revision, request.state.login)
        except (RemoteMachineError, ValueError) as exc:
            return await job_page(request, errors=[str(exc)], status=failure(request, exc))
        return RedirectResponse("/machines/" + quote(mid, safe="") + "/jobs#remote-schedules", status_code=303)

    async def schedule_editor(request, *, draft=None, errors=None, status=200):
        mid, sid = request.path_params["mid"], request.path_params["sid"]
        clone = request.url.path.endswith("/clone")
        try:
            machine, _, dependencies, _ = await run_in_threadpool(jobs_context, mid)
            source = await run_in_threadpool(manager.get_schedule, mid, sid)
        except RemoteMachineError as exc:
            return render(request, "error.html", status_code=failure(request, exc), errors=[str(exc)],
                          return_url="/machines/"+quote(mid,safe="")+"/jobs", return_label="Volver a la máquina")
        if draft is None:
            key = request.query_params.get("request_key", "") if clone else uuid.uuid4().hex
            if clone and not key:
                # A UUID is only a dedup identity, not a credential/authorization.
                return RedirectResponse(request.url.path + "?request_key=" + uuid.uuid4().hex, status_code=303)
            if not KEY.fullmatch(key):
                return render(request, "error.html", status_code=400, errors=["La identidad de la copia no es válida. Vuelve a abrir Clonar."],
                              return_url="/machines/"+quote(mid,safe="")+"/jobs", return_label="Volver a la máquina")
            draft = schedule_draft(source, clone=clone, request_key=key)
        targets = [t for t in capability_targets(machine,cfg) if clone or t["project_id"] == source["project_id"]]
        available_dependencies = {d["id"] for d in dependencies}
        return render(request, "remote_schedule_form.html", status_code=status, machine=machine, source=source,
                      clone=clone, schedule_editor=True, draft=draft, targets=targets, dependencies=dependencies,
                      unavailable_dependencies=[x for x in draft["dependencies"] if x not in available_dependencies],
                      target_missing=draft["target"] not in {t["value"] for t in targets},
                      errors=errors or [], **context())

    async def schedule_save(request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        mid, sid = request.path_params["mid"], request.path_params["sid"]
        clone = request.url.path.endswith("/clone")
        draft = job_draft(form)
        draft["base_revision"] = str(form.get("base_revision", ""))
        try:
            if not KEY.fullmatch(draft["request_key"]):
                raise ValueError("La identidad de la solicitud no es válida. Recarga el editor.")
            if form.get("confirm_send") != "yes":
                raise ValueError("Confirma el destino y el horario antes de guardar.")
            if draft["delivery"] != "schedule":
                raise ValueError("Este formulario sólo guarda programaciones; no puede despachar un encargo inmediato.")
            source = await run_in_threadpool(manager.get_schedule, mid, sid)
            machine, _, dependencies, _ = await run_in_threadpool(jobs_context, mid)
            payload = request_payload(draft, machine, dependencies, cfg,
                                      project_id=None if clone else source["project_id"])
            spec = schedule_spec(form, clock())
            if clone:
                saved = await run_in_threadpool(manager.schedule, mid, payload, spec, draft["activate"], draft["request_key"], request.state.login)
            else:
                if not re.fullmatch(r"[0-9]{1,12}\.[0-9]{1,12}", draft["base_revision"]):
                    raise ValueError("La revisión base de tarea y horario no es válida. Abre de nuevo el editor.")
                saved = await run_in_threadpool(manager.edit_schedule, mid, sid, payload, spec, draft["activate"],
                                               draft["base_revision"], draft["request_key"], request.state.login)
        except (RemoteMachineError, ValueError) as exc:
            # Keep the opened base revision and request identity, not a newer GET revision.
            return await schedule_editor(request, draft=draft, errors=[str(exc)], status=failure(request, exc))
        return RedirectResponse("/machines/"+quote(mid,safe="")+"/jobs#schedule-"+quote(saved["id"],safe=""), status_code=303)

    async def observe(request):
        from .bridge_manager import BridgeError
        from .status_diagnosis import operate
        form=await checked_form(request)
        if form is None:return PlainTextResponse("Token CSRF no válido; recarga la página",status_code=403)
        mid,jid=request.path_params['mid'],request.path_params['jid']
        try:
            await run_in_threadpool(operate,bridges,mid,jid,form)
        except (BridgeError,RemoteMachineError,TypeError,ValueError,KeyError):
            return PlainTextResponse("Consulta no disponible, no autorizada o de otro intento. El encargo original no cambia.",status_code=409)
        return RedirectResponse('/machines/'+quote(mid,safe='')+'/jobs/'+quote(jid,safe='')+'#status-diagnosis',status_code=303)

    return [Route("/machines", machines), Route("/machines", register, methods=["POST"]),
            Route("/machines/{mid:str}/maintenance/prepare", maintenance, methods=["POST"]),
            Route("/machines/{mid:str}/bindings/prepare", prepare_bindings, methods=["POST"]),
            Route("/machines/{mid:str}/maintenance/{rid:str}/apply", maintenance, methods=["POST"]),
            Route("/machines/{mid:str}", machine),
            Route("/machines/{mid:str}/session/recover", recover_session, methods=["POST"]),
            Route("/machines/{mid:str}/session/close", close_session, methods=["POST"]),
            Route("/machines/{mid:str}/jobs", job_page),
            Route("/machines/{mid:str}/jobs/{jid:str}", job_page),
            Route("/machines/{mid:str}/jobs/{jid:str}/diagnosis", observe, methods=["POST"]),
            *[Route("/machines/{mid:str}/schedules/{sid:str}/"+action, schedule_editor) for action in ("edit","clone")],
            *[Route("/machines/{mid:str}/schedules/{sid:str}/"+action, schedule_save, methods=["POST"]) for action in ("edit","clone")],
            Route("/machines/{mid:str}/schedules/{sid:str}/action", schedule_change, methods=["POST"]),
            Route("/machines/{mid:str}/jobs", send_job, methods=["POST"]),
            Route("/machines/{mid:str}/jobs/preview", send_job, methods=["POST"]),
            Route("/machines/{mid:str}/jobs/form", send_job, methods=["POST"]),
            *[Route("/machines/{mid:str}/jobs/{jid:str}/" + op, job_change, methods=["POST"])
              for op in ("refresh", "accept", "reject", "correct-result", "answer-clarification")],
            *[Route("/machines/{mid:str}/" + op, change, methods=["POST"])
              for op in ("verify", "availability", "scope", "action")]]
