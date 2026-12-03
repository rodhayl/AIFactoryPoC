"""Settings entry points over retained configuration and existing editors."""

from urllib.parse import quote, urlencode

from starlette.concurrency import run_in_threadpool
from starlette.responses import RedirectResponse
from starlette.routing import Route

from . import coordinator_view
from .remote_web import STATUS, observed_availability, scope_options

SECTIONS = (
    ("Modelos de revisión", "/settings/models", "Proveedores, modelos, claves API y límites de revisión."),
    ("Supervisión y preguntas", "/settings/supervision", "Elige quién planifica, qué pregunta cada modelo y cómo se comprueban las entregas."),
    ("Proyectos y agentes", "/settings/projects", "Ejecutores, vínculos, frecuencias y políticas por proyecto."),
    ("Máquinas y conexiones", "/settings/machines", "Máquinas registradas, alcance autorizado y buzones Git."),
    ("Acceso y sistema", "/settings/system", "Identidades autorizadas, valores del servidor y mantenimiento."),
)


def project_settings(cfg, db, machines, bridges, inbox, pid, now):
    projects = {key: p.label for key, p in cfg.projects.items()}
    for machine in machines:
        for key in machine["projects"]:
            projects.setdefault(key, key)
    rows = bridges.view()
    for row in rows:
        projects.setdefault(row["project_id"], row["project_label"] or row["project_id"])
    if not pid and projects:
        pid = next(iter(projects))
    if pid and pid not in projects:
        return None
    configured = cfg.projects.get(pid)
    agents = []
    bindings = coordinator_view.snapshot(cfg, machines, getattr(bridges, "remote_channels", None),
                                        rows, {"project": pid}, db=db)
    for machine in machines:
        option = next((p for p in scope_options(cfg, machine) if p["id"] == pid), None)
        if option is None or not (option.get("observed") or option.get("authorized")):
            continue
        observed = observed_availability(machine, now=now)
        activity = {(p["project_id"], a["agent_id"], a["thread_id"]): {**a, "checked_at": p["checked_at"]}
                    for p in observed for a in p["agents"]}
        for agent in option["agents"]:
            if not (agent.get("authorized") or agent.get("observed")):
                continue
            matches = [t for t in bindings["destinations"] if t["machine_id"] == machine["id"]
                       and t["agent_id"] == agent["id"]]
            target = matches[0] if len(matches) == 1 else None
            agents.append({**agent, "machine": machine["label"], "machine_id": machine["id"],
                           "machine_status": STATUS.get(machine["status"], ("Estado desconocido",))[0],
                           "checked_at": machine.get("observed_at"),
                           "activity": activity.get((pid, agent["id"], target["thread_id"])) if target else None,
                           "thread_id": target["thread_id"] if target else agent.get("thread_id"),
                           "backend": coordinator_view.backend_label(target["backend"]) if target else agent["kind"],
                           "model_location": "Perfil o sesión de la CLI del agente",
                           "href": "/machines/" + quote(machine["id"], safe="") +
                                   "?" + urlencode({"project": pid}) + "#machine-scope"})
    for agent in cfg.agents.values():
        if not configured or configured.mode != "herdr" or pid not in agent.projects:
            continue
        if any(row["id"] == agent.id for row in agents):
            continue
        agents.append({"id": agent.id, "label": agent.label, "machine": "Coordinador",
                       "backend": "Herdr · " + agent.kind, "model_location": "CLI o configuración del servidor",
                       "known": True, "href": "/agents?" + urlencode({"project": pid, "agent": agent.id})})
    for profile in bindings["acp_profiles"]:
        if profile["project_id"] == pid and profile["unbound"]:
            agents.append({"id": profile["agent_id"], "label": profile["profile"],
                           "machine": "Coordinador", "backend": profile["provider"], "unbound": True,
                           "known": True, "model_location": "Perfil de la CLI del agente",
                           "check": profile["check"], "href": "/agents?" + urlencode({"project": pid}) + "#acp-profiles"})
    bridge = next((row for row in rows if row["project_id"] == pid), None)
    mailbox = next((row for row in bindings["mailboxes"] if row["project_id"] == pid), None)
    control = bool(configured and configured.mode == "control")
    control_url = "/projects/" + quote(pid, safe="") + "/control" if control else ""
    if control and pid in cfg.bridges:
        binding = cfg.bridges[pid]
        owner = coordinator_view.control_owner_agent(cfg, pid, binding)
        agents.append({"id": owner, "label": owner or "Propietario CONTROL",
                       "machine": "Canal CONTROL del proyecto", "backend": "CONTROL",
                       "known": True, "thread_id": binding.thread_id,
                       "activity": coordinator_view.retained_control_activity(cfg, db).get(pid),
                       "model_location": "Entorno del propietario", "href": control_url})
    return {"projects": projects, "project_id": pid, "project_label": projects.get(pid),
            "agents": agents, "bridge": bridge, "mailbox": mailbox,
            "sources": inbox.source_views(pid) if configured else [],
            "control_url": control_url, "local_project": configured is not None}


def routes(cfg, db, render, remotes, bridges, inbox, clock):
    async def home(request):
        # Preserve old bookmarked links to the profile editor.
        params = {key: request.query_params[key] for key in ("edit", "tool", "notice", "provider")
                  if key in request.query_params}
        if params:
            return RedirectResponse("/settings/models?" + urlencode(params), status_code=303)
        return render(request, "settings_hub.html", section="home", sections=SECTIONS)

    async def projects(request):
        machines = await run_in_threadpool(remotes.list_machines)
        data = await run_in_threadpool(project_settings, cfg, db, machines, bridges, inbox,
                                       request.query_params.get("project", ""), clock())
        if data is None:
            return render(request, "error.html", status_code=404, errors=["Elige un proyecto registrado."],
                          return_url="/settings/projects", return_label="Volver a Proyectos y agentes")
        return render(request, "settings_projects.html", **data)

    async def machines(request):
        rows = await run_in_threadpool(remotes.list_machines)
        return render(request, "settings_hub.html", section="machines", machines=rows, machine_status=STATUS)

    async def system(request):
        from .agy_policy import read
        try:policy=read(db)
        except ValueError:policy=None
        return render(request, "settings_hub.html", section="system", queue_paused=db.paused(),agy_policy=policy)

    return [Route("/settings", home), Route("/settings/projects", projects),
            Route("/settings/machines", machines), Route("/settings/system", system)]
