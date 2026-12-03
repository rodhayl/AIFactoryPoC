"""Starlette web UI. Identity comes only from Tailscale Serve headers on a loopback backend."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import secrets
import time
from pathlib import Path
from urllib.parse import quote, urlencode

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from . import execution_projection, workspace_scope, overview, ui_navigation, work_view
from . import control, presentation, schedule_form, scheduling, task_actions, review_web, wait_explanation, execution_view
from . import agent_catalog, agent_inbox, remote_web, local_acceptance, job_recovery, coordinator_view, delivery_cards
from .bridge_manager import BridgeManager, BridgeError
from .config import Config
from .db import DB, PRE_SEND, TERMINAL, cancellation_action, unsent_intent
from .dispatcher import Dispatcher
from .herdr import Herdr, HerdrError
from .reviews import Reviewer, ReviewStore
from . import schedule_projection
from .timing import Spec, SpecError, describe, local_label, preview
from . import diagnostics_web
from .access import AccessPolicy, AccessError
from . import access_web

HERE = Path(__file__).parent
KEY_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
CSRF_MAX_AGE = 12 * 3600

STATUS_ES = {
    "queued": "En cola", "reserved": "Reservado", "preparing": "Preparando agente",
    "waiting_agent": "Esperando agente", "blocked": "Bloqueado", "sending": "Enviando",
    "running": "En ejecución", "uncertain": "Envío incierto", "needs_decision": "Requiere decisión",
    "resuming": "Aplicando decisión", "error": "Error interno", "succeeded": "Éxito técnico",
    "failed": "Fallido", "cancelled": "Cancelado",
    "control_published": "Publicado en CONTROL (paso de publicación cerrado)",
    "control_uncertain": "Publicación CONTROL incierta", "control_blocked": "Publicación CONTROL bloqueada",
}
CHOICES_ES = {
    "recheck": "Volver a comprobar", "confirm_sent": "Confirmar que llegó (seguir)",
    "resend": "No llegó: autorizar reenvío", "cancel": "Cancelar encargo",
    "keep_waiting": "Seguir esperando", "mark_failed": "Marcar como fallido",
}

SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self'; "
                               "form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
    # same-origin (not no-referrer): with no-referrer Chrome sends "Origin: null" on form POSTs.
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}


def fmt_ts(ts) -> str:
    if ts is None or ts == 0:
        return "—"
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
    except (OverflowError, OSError, TypeError, ValueError):
        return "Fecha no interpretable"


class Guard(BaseHTTPMiddleware):
    def __init__(self, app, cfg: Config, access=None):
        super().__init__(app)
        self.cfg = cfg
        self.access = access

    async def dispatch(self, request: Request, call_next):
        if request.url.path == "/healthz" and request.method == "GET":
            resp = JSONResponse({"ok": True})
        else:
            resp = self._check(request)
            if resp is None:
                resp = await call_next(request)
        for k, v in SECURITY_HEADERS.items():
            resp.headers.setdefault(k, v)
        return resp

    def _check(self, request: Request) -> Response | None:
        client = request.client.host if request.client else ""
        if client not in ("127.0.0.1", "::1"):
            return PlainTextResponse("Acceso denegado", status_code=403)
        if request.headers.get("host", "") not in self.cfg.allowed_hosts:
            return PlainTextResponse("Host no permitido", status_code=403)
        login = request.headers.get("tailscale-user-login", "")
        try:
            allowed = self.access.snapshot()["logins"] if self.access else self.cfg.allowed_logins
        except AccessError:
            return PlainTextResponse("La política de acceso no está disponible para su verificación", status_code=503)
        if login not in allowed:
            return PlainTextResponse("Identidad no autorizada", status_code=403)
        request.state.login = login
        if request.method not in ("GET", "HEAD"):
            origin = request.headers.get("origin")
            if origin != self.cfg.public_origin:
                return PlainTextResponse("Origen no permitido", status_code=403)
            if request.headers.get("sec-fetch-site") not in (None, "same-origin"):
                return PlainTextResponse("Petición entre sitios rechazada", status_code=403)
        return None


SCHED_STATE_ES = {"active": "Activa", "paused": "Pausada / desactivada", "finished": "Sin próximos disparos"}
OCC_STATUS_ES = {"queued": "Generada", "skipped": "Omitida", "missed": "Vencida (fuera de tolerancia)",
                 "superseded": "Reemplazada por revisión"}


def create_app(cfg: Config, db: DB, dispatcher: Dispatcher, herdr: Herdr, secret: bytes,
               scheduler: "scheduling.Scheduler | None" = None, clock=time.time, reviewer=None, inbox=None, bridges=None, remotes=None) -> Starlette:
    reviewer = reviewer or Reviewer(db, ReviewStore(cfg.data_dir / "reviews.sqlite"),
                                    allow_calls=cfg.review_allow_calls)
    inbox = inbox or agent_inbox.Inbox(db, cfg, herdr)
    remotes = remotes if remotes is not None else remote_web.RemoteMachineManager(cfg)
    remotes.bind_queue(db, dispatcher.wake)
    db.review_remote_job = getattr(remotes, "queued_remote_job", None)
    bridges = bridges or BridgeManager(db, cfg, remotes=remotes)
    bridges.status_reviewer = reviewer
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.filters["ts"] = fmt_ts
    templates.env.filters["fromjson"] = lambda s: json.loads(s) if s else None
    templates.env.globals.update(STATUS_ES=STATUS_ES, CHOICES_ES=CHOICES_ES, SCHED_STATE_ES=SCHED_STATE_ES,
                                 OCC_STATUS_ES=OCC_STATUS_ES, local_label=local_label,
                                 task_step=work_view.task_step, delivery_href=work_view.delivery_href)
    access = AccessPolicy(cfg, db, secret, clock=clock)
    status_cache: dict = {"at": 0.0, "data": None}

    def csrf_token(login: str) -> str:
        ts = str(int(time.time()))
        mac = hmac.new(secret, f"{login}|{ts}".encode(), hashlib.sha256).hexdigest()
        return f"{ts}.{mac}"

    def csrf_ok(login: str, token: str) -> bool:
        try:
            ts, mac = token.split(".", 1)
            age = time.time() - int(ts)
        except (ValueError, AttributeError):
            return False
        good = hmac.new(secret, f"{login}|{ts}".encode(), hashlib.sha256).hexdigest()
        return 0 <= age <= CSRF_MAX_AGE and hmac.compare_digest(good, mac)

    async def checked_form(request: Request):
        form = await request.form()
        if not csrf_ok(request.state.login, str(form.get("csrf", ""))):
            return None
        return form

    def render(request: Request, name: str, status_code: int = 200, **ctx):
        ctx.update(login=request.state.login, csrf=csrf_token(request.state.login), cfg=cfg,
                   nav_path=request.url.path)
        ctx.update(ui_navigation.navigation(request.url.path, cfg, request.state.login))
        response = templates.TemplateResponse(request, name, ctx, status_code=status_code)
        if (name == "goals.html" and ctx.get("goal_watching") and request.method == "GET"
                and status_code == 200 and re.fullmatch(r"/goals/g[0-9a-f]{14}", request.url.path)
                and re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?", cfg.public_origin)
                and cfg.public_origin == "https://" + request.headers.get("host", "")):
            page = cfg.public_origin + request.url.path
            response.headers["Content-Security-Policy"] = (
                SECURITY_HEADERS["Content-Security-Policy"] + f"; connect-src {page} {page}/revision")
        return response

    def agent_statuses() -> dict:
        if status_cache["data"] is not None and time.time() - status_cache["at"] < 3:
            return status_cache["data"]
        out: dict = {}
        for a in cfg.agents.values():
            for pid in a.projects:
                name = a.herdr_name(pid)
                try:
                    info = herdr.agent_get(name)
                    out[name] = {"status": info["agent_status"] if info else "no iniciado",
                                 "pane": info.get("pane_id") if info else None}
                except HerdrError as e:
                    out[name] = {"status": f"Herdr no accesible ({e.code})", "pane": None}
        status_cache.update(at=time.time(), data=out)
        return out

    async def workspace_data(request: Request):
        machines = await run_in_threadpool(remotes.list_machines)
        data = await run_in_threadpool(presentation.snapshot, db, cfg, dict(request.query_params), clock(), machines, remotes)
        data["workspace_machines"] = machines
        data["coordinator"] = await coordinator_data(machines, data['filters'])
        return data

    async def coordinator_data(machines=None, filters=None):
        if machines is None:
            machines = await run_in_threadpool(remotes.list_machines)
        return await run_in_threadpool(lambda: coordinator_view.snapshot(cfg, machines,
            getattr(bridges, 'remote_channels', {}), db.rows('SELECT project_id,enabled,status FROM managed_bridges'), filters, db=db))

    async def calendar_data(request: Request, data):
        return await run_in_threadpool(presentation.agenda, db, data["cards"], data["schedules"],
                                      dict(request.query_params), clock(), cfg.default_tz)

    async def attention_data(data):
        remote_groups, overview_warnings = [], []
        for machine in data["workspace_machines"]:
            jobs = await run_in_threadpool(remotes.list_jobs, machine["id"], warnings=overview_warnings)
            remote_groups.append((machine, jobs))
        data['delivery_cards'] = await run_in_threadpool(delivery_cards.cards, cfg, db, data['filters'])
        cards = {r["job"]: dict(r) for r in await run_in_threadpool(db.rows,
            "SELECT i.goal,i.name,i.job,i.state,i.note,g.paused,g.supervisor FROM goal_items i "
            "JOIN goals g ON g.id=i.goal WHERE i.job IS NOT NULL")}
        for job in data["jobs"]:
            job["supervision"] = cards.get(job["id"])
        for card in data["cards"]:
            job = card.get("job") or card.get("last_job")
            card["supervision"] = cards.get(job["id"]) if job else None
        data.update(overview.attention(data, remote_groups))
        data["overview_warnings"] = overview_warnings
        data["attention_labels"] = work_view.ATTENTION
        delivery_links = {(c["project_id"], "control:" + c["event"]): work_view.delivery_href(c)
                          for c in data["delivery_cards"]}
        for item in data["overview_attention"]:
            item["href"] = delivery_links.get((item["project_id"], item["id"]), item["href"])
            item.setdefault("action_label", work_view.ATTENTION[item["kind"]][1])
        by_job = {row["job_id"]: row for row in data["overview_attention"] if row["job_id"]}
        for job in data["jobs"]:
            job["attention"] = by_job.get(job["id"])
        data["recent_deliveries"] = work_view.recent_deliveries(data["delivery_cards"])
        return data

    async def attention_page(request: Request):
        data = await attention_data(await workspace_data(request))
        kind = request.query_params.get("kind", "")
        if kind and kind not in work_view.ATTENTION:
            return PlainTextResponse("Tipo de atención no válido", status_code=400)
        rows = [row for row in data["overview_attention"] if not kind or row["kind"] == kind]
        page_rows, pager = work_view.page_of(rows, request.query_params.get("page"),
            lambda n: data["view_link"]("/attention", kind=kind, page=n))
        return render(request, "attention.html", **data, kind=kind, attention_rows=page_rows, pager=pager)

    async def index(request: Request):
        data = await attention_data(await workspace_data(request))
        try:
            calendar = await calendar_data(request, data)
        except (ValueError, OverflowError):
            return render(request, "error.html", status_code=400, errors=["Fecha o zona horaria no válida"])
        return render(request, "index.html", **data, calendar=calendar,
                      clock_running=scheduler.running if scheduler else False, refresh=15)

    async def tasks_page(request: Request):
        data = await attention_data(await workspace_data(request))
        view = "agenda" if request.url.path == "/agenda" else request.query_params.get("view", "list")
        if view not in ("list", "board", "agenda"):
            return render(request, "error.html", status_code=400, errors=["Vista no válida"])
        try:
            calendar = await calendar_data(request, data) if view == "agenda" else None
        except (ValueError, OverflowError):
            # Recover to the same filtered agenda, without replaying invalid calendar parameters.
            recovery = {key: request.query_params[key] for key in ("project", "agent", "priority", "q", "state", "execution")
                        if key in request.query_params}
            recovery["view"] = "agenda"
            return render(request, "error.html", status_code=400, errors=["Fecha o zona horaria no válida"],
                          return_url="/tasks?" + urlencode(recovery), return_label="Volver a Agenda")
        goal_id=request.query_params.get('goal','')
        if goal_id:
            if not db.one('SELECT 1 FROM goals WHERE id=?',(goal_id,)):
                return PlainTextResponse('Objetivo no encontrado',404)
            tids={r[0] for r in db.rows('SELECT task FROM goal_items WHERE goal=?',(goal_id,))}
            data['cards']=[t for t in data['cards'] if t['id'] in tids]
            data['execution_rows']=[j for j in data['execution_rows'] if j.get('task_id') in tids]
            data['counts']={k:sum(t['column']==k for t in data['cards']) for k,_ in data['columns']}
            data['total_tasks']=len(tids)
            old_link=data['view_link']
            data['view_link']=lambda *args,**kw:old_link(*args,**{'goal':goal_id,**kw})
        rows = data["execution_rows"] if data["filters"]["execution"] else data["cards"]
        work_rows, pager = work_view.page_of(rows, request.query_params.get("page"),
            lambda n: data["view_link"](view=view, page=n))
        return render(request, "tasks.html", **data, work_rows=work_rows, pager=pager,
                      view=view, calendar=calendar, refresh=15)

    def remote_destination(revision, *, task_id=None, job_id=None, schedule_id=None):
        """Remote-only projects need no local checkout; send their detail to the machine."""
        if revision is None:
            return None
        try:
            target = json.loads(revision["target_json"] or "{}")
        except (TypeError, ValueError, RecursionError):
            return None
        if isinstance(target, dict) and target.get("mode") == "remote_machine" and isinstance(target.get("machine_id"), str):
            destination = "/machines/" + quote(target["machine_id"], safe="") + "/jobs"
            if job_id:
                return destination + "/" + quote(job_id, safe="")
            if schedule_id:
                return destination + "#schedule-" + quote(schedule_id, safe="")
            if task_id:
                return destination + "#task-" + quote(task_id, safe="")
            return destination
        return None

    async def task_page(request: Request):
        tid = request.path_params["tid"]
        stored_task = await run_in_threadpool(db.task, tid)
        if stored_task is None:
            return PlainTextResponse("No existe", status_code=404)
        data = await run_in_threadpool(presentation.snapshot, db, cfg, {}, clock(), resolution_manager=remotes)
        task = next((t for t in data["cards"] if t["id"] == request.path_params["tid"]), None)
        if task is None:
            return PlainTextResponse("No existe", status_code=404)
        goal_cards = await run_in_threadpool(
            db.rows,
            "SELECT i.goal, i.name FROM goal_items i JOIN goals g ON g.id=i.goal "
            "WHERE i.task=? AND g.project=? ORDER BY i.goal,i.name",
            (tid, task["project_id"]),
        )
        return render(request, "task.html", task=task,
                      goal_cards=goal_cards,
                      workflow=await run_in_threadpool(execution_view.task_view, db, reviewer.store, task, cfg=cfg, resolution_manager=remotes),
                      rev=db.task_revision(task["id"]),
                      refresh=15 if task["open_jobs"] else None,
                      jobs=[j for j in data["jobs"] if j["task_id"] == task["id"]])

    async def task_priority(request: Request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        try:
            priority = int(str(form.get("priority", "")))
        except ValueError:
            priority = None
        tid = request.path_params["tid"]
        def authorized(task, revision):
            scope = workspace_scope.catalog(cfg, remotes.list_machines())
            return workspace_scope.priority_allowed(cfg, task["project_id"], revision["agent_id"],
                                                    revision["target"], scope["remote_agents"])
        result = await run_in_threadpool(lambda: task_actions.reprioritize(
            db, tid, expected_revision=str(form.get("base_revision", "")), priority=priority,
            by=request.state.login, authorized=authorized))
        error = result.get("error")
        if error:
            messages = {
                "not_found": "No existe esta tarea.",
                "unauthorized": "El destino de esta tarea no está autorizado y verificado para cambiar su prioridad.",
                "invalid_priority": "Elige una prioridad entre -5 y 5.",
                "stale": "La tarea cambió desde que abriste esta vista. No se ha guardado nada. Recarga y revisa su prioridad.",
                "not_queued": "La tarea ya no está sólo en cola sin enviar. No se ha cambiado su prioridad ni su ejecución.",
            }
            status = 403 if error == "unauthorized" else (404 if error == "not_found" else (400 if error == "invalid_priority" else 409))
            return render(request, "error.html", status_code=status, errors=[messages[error]])
        # Restrict the return destination to our views; never trust an arbitrary posted redirect.
        view = str(form.get("return_view", ""))
        if view in ("board", "list"):
            params = {k: str(form.get("return_" + k, "")) for k in ("project", "agent", "priority", "q", "state", "execution")}
            params.update(view=view, notice="priority_saved")
            destination = "/tasks?" + urlencode({k: v for k, v in params.items() if v})
        else:
            destination = f"/tasks/{tid}?notice=priority_saved"
        return RedirectResponse(destination, status_code=303)

    async def catalog_page(request: Request):
        data = await workspace_data(request)
        page = request.url.path.strip("/")
        if page == "projects":
            query = data["filters"]["q"].casefold().strip()
            data["project_cards"] = [p for p in data["scope_projects"] if
                (not data["filters"]["project"] or p["id"] == data["filters"]["project"]) and
                (not query or query in (p["label"] + " " + p["id"]).casefold())]
        if page == "agents":
            catalog = await run_in_threadpool(agent_catalog.discover, herdr, cfg,
                                             data["reservations"], data["paused"], data["filters"])
            return render(request, "agents.html", **data, catalog=catalog)
        return render(request, "catalog.html", **data, page=page,
                      statuses={},
                      clock_running=scheduler.running if scheduler else False,
                      last_tick=scheduler.last_tick if scheduler else None,
                      clock_error=scheduler.last_error if scheduler else None)

    async def project_page(request: Request):
        pid = request.path_params["pid"]
        machines = await run_in_threadpool(remotes.list_machines)
        data = await run_in_threadpool(presentation.snapshot, db, cfg, {"project": pid}, clock(), machines, remotes)
        project = next((p for p in data["scope_projects"] if p["id"] == pid), None)
        if project is None:
            return PlainTextResponse("Proyecto no encontrado", status_code=404)
        data["workspace_machines"] = [m for m in machines if pid in m["projects"]]
        await attention_data(data)
        upcoming = min((s for s in data["schedules"] if s["state"] == "active" and s["spec"] and
                        s["next_fire_utc"] is not None), key=lambda s: s["next_fire_utc"], default=None)
        last = max((j for j in data["jobs"] if j.get("finished_at") and j["status"] in ("succeeded", "failed")
                    and j["result"] and not j["receipt_unknown"]), key=lambda j: j["finished_at"], default=None)
        active = [t for t in data["cards"] if t["open_jobs"] or t["column"] in ("pending", "blocked", "review")]
        from .task_supervision import project_progress
        supervised = await run_in_threadpool(project_progress, db, pid, goal_runtime.new_acp.permissions)
        return render(request, "project.html", supervised=supervised, **data, project=project, upcoming=upcoming, last_delivery=last,
                      open_tasks=active)

    async def probe_acp_profile(request: Request):
        if await checked_form(request) is None:
            return PlainTextResponse('Token CSRF no válido; recarga la página', status_code=403)
        profile = next((item for item in cfg.local_project_bridges
                        if item.machine_id == request.path_params['mid'] and item.acp and not item.thread_id), None)
        if profile is None:
            return PlainTextResponse('Perfil ACP sin vínculo no encontrado', status_code=404)
        from .acp_executor import probe_unbound, managed_connection
        from .acp_observations import remember
        from .agy_policy import enabled as agy_enabled
        options={'connect':managed_connection(db)} if agy_enabled(db) else {}
        result = await run_in_threadpool(probe_unbound, profile.acp, profile.project_path, **options)
        await run_in_threadpool(remember, db, profile, result, clock())
        return RedirectResponse('/agents#acp-profiles', status_code=303)

    def inbox_filters(request: Request, *, api=False):
        params = request.query_params
        # One value per dimension: never silently bind a cursor to a different scope.
        if any(len(params.getlist(k)) > 1 for k in ("project", "agent", "assignment", "cursor", "limit")):
            raise agent_inbox.InboundError("Filtros duplicados")
        pid = params.get("project", "")
        if not pid and not api:
            pid = next(iter(cfg.projects), "")
        if pid not in cfg.projects:
            raise agent_inbox.InboundError("Selecciona un proyecto configurado")
        limit = params.get("limit", "50")
        if len(limit) > 3 or not limit.isascii() or not limit.isdigit() or not 1 <= int(limit) <= 100:
            raise agent_inbox.InboundError("El límite debe estar entre 1 y 100")
        values = {"project_id": pid, "agent_id": params.get("agent", ""),
                  "assignment_id": params.get("assignment", ""), "cursor": params.get("cursor", ""),
                  "limit": int(limit)}
        if any(len(values[k]) > 4096 for k in ("agent_id", "assignment_id", "cursor")):
            raise agent_inbox.InboundError("Filtro demasiado largo")
        return values

    async def inbox_page(request: Request):
        if not cfg.projects:
            return render(request, "inbox.html", inbox={"sources": [], "events": [], "has_more": False},
                          filters={}, next_url=None, inbox_clock_running=bool(scheduler and scheduler.running))
        try:
            filters = inbox_filters(request)
            data = await run_in_threadpool(inbox.page, **filters, latest=not bool(filters["cursor"]) and request.query_params.get("history") != "1")
        except agent_inbox.InboundError:
            return render(request, "error.html", status_code=400,
                          errors=["Filtros o cursor de bandeja no válidos. Vuelve a seleccionar el proyecto."])
        next_url = None
        if data.get("has_more") and data.get("cursor"):
            next_url = "/inbox?" + urlencode({"project": filters["project_id"],
                "agent": filters["agent_id"], "assignment": filters["assignment_id"],
                "cursor": data["cursor"], "limit": filters["limit"], "history": "1"})
        unbound_assignment = bool(filters["assignment_id"] and not data.get("sources"))
        context_url = "/inbox?" + urlencode({"project":filters["project_id"],"agent":filters["agent_id"]})
        selected_source = request.query_params.get("source", "")
        if selected_source and any(s["id"] == selected_source for s in data["sources"]):
            data["sources"] = sorted(data["sources"], key=lambda s: s["id"] != selected_source)
        else:
            selected_source = ""
        return render(request, "inbox.html", inbox=data, filters=filters, next_url=next_url,
                      unbound_assignment=unbound_assignment, inbox_context_url=context_url,
                      selected_source=selected_source,
                      inbox_clock_running=bool(scheduler and scheduler.running))

    async def inbox_api(request: Request):
        try:
            filters = inbox_filters(request, api=True)
            data = await run_in_threadpool(inbox.page, **filters)
        except agent_inbox.InboundError:
            return JSONResponse({"error": "invalid_inbox_scope_or_cursor"}, status_code=400)
        return JSONResponse(data)

    async def inbox_refresh(request: Request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        sid = request.path_params["sid"]
        source = cfg.inbound_sources.get(sid)
        if source is None:
            return PlainTextResponse("Fuente no configurada", status_code=404)
        revision = str(form.get('refresh_revision', ''))
        if set(form) - {'csrf', 'refresh_revision'} or any(len(form.getlist(k)) != 1 for k in form) or not re.fullmatch(r'[0-9a-f]{64}', revision):
            return PlainTextResponse("Ficha de fuente no válida; recarga antes de consultar", status_code=400)
        try:
            await run_in_threadpool(inbox.refresh, sid, expected_revision=revision)
        except agent_inbox.InboundRefreshConflict:
            return render(request, "error.html", status_code=409,
                          errors=["La identidad o el estado de la fuente cambió. Recarga y contrasta el vínculo antes de consultar. No se ha leído otra fuente."])
        except agent_inbox.InboundError:
            return render(request, "error.html", status_code=409,
                          errors=["No se pudo consultar la fuente configurada. No se ha enviado ningún encargo."])
        return RedirectResponse("/inbox?" + urlencode({"project": source.project_id,
            "agent": source.agent_id, "assignment": source.assignment_id}), status_code=303)

    async def inbox_interval(request: Request):
        api = request.url.path.startswith('/api/')
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        sid = request.path_params['sid']
        source = cfg.inbound_sources.get(sid)
        if source is None:
            return PlainTextResponse("Fuente no configurada", status_code=404)
        destination = "/inbox?" + urlencode({'project': source.project_id,
            'agent': source.agent_id, 'assignment': source.assignment_id})
        def failure(status, code, message):
            if api:
                return JSONResponse({'error': code}, status_code=status)
            return render(request, 'error.html', status_code=status, errors=[message],
                          return_url=destination, return_label="Volver a Mensajes y retornos")
        allowed = {'csrf', 'action', 'refresh_interval_s', 'interval_revision'}
        if set(form) - allowed or any(len(form.getlist(k)) != 1 for k in form):
            return failure(400, 'invalid_interval', "Configuración de frecuencia no válida")
        action = str(form.get('action', ''))
        raw = str(form.get('refresh_interval_s', ''))
        revision = str(form.get('interval_revision', ''))
        if action not in ('save', 'reset') or not re.fullmatch(r'[0-9a-f]{64}', revision):
            return failure(400, 'invalid_interval', "Configuración de frecuencia no válida")
        interval = None
        if action == 'save':
            if not re.fullmatch(r'[0-9]{2,4}', raw) or not 30 <= int(raw) <= 3600:
                return failure(400, 'invalid_interval', "El intervalo debe ser un entero entre 30 y 3600 segundos")
            interval = int(raw)
        try:
            settings = await run_in_threadpool(inbox.configure_interval, sid, interval, expected_revision=revision)
        except agent_inbox.InboundSettingsConflict:
            return failure(409, 'stale_interval', "La frecuencia o el vínculo ha cambiado. Recarga y vuelve a revisar el valor.")
        except agent_inbox.InboundError:
            return failure(400, 'invalid_interval', "No se pudo guardar la frecuencia. No se ha cambiado ninguna tarea ni puente Git.")
        if api:
            return JSONResponse({'status': 'SAVED', **settings})
        if request.query_params.get('from') == 'settings':
            destination += '&' + urlencode({'source': sid})
            return RedirectResponse(destination + '&notice=interval_saved#inbox-sources', status_code=303)
        return RedirectResponse(destination + '&notice=interval_saved', status_code=303)

    async def bridges_page(request: Request):
        rows = await run_in_threadpool(bridges.view)
        pid = request.query_params.get("project", "")
        if pid:
            rows = [row for row in rows if row["project_id"] == pid]
            if not rows:
                return render(request, "error.html", errors=["Proyecto sin puente registrado."], status_code=404,
                              return_url="/settings/projects", return_label="Volver a Proyectos y agentes")
        coordinator = await coordinator_data()
        mailboxes = {row['project_id']: row for row in coordinator['mailboxes']}
        for row in rows:
            row['mailbox'] = mailboxes.get(row['project_id'])
        return render(request, "bridges.html", bridges=rows, coordinator=coordinator, bridge_project=pid,
                      bridge_clock_running=bool(scheduler and scheduler.running),git_request_key=secrets.token_urlsafe)

    async def git_channel_form(request: Request, *, draft=None, errors=None, status=200):
        from dataclasses import asdict
        pid=request.path_params.get('pid')
        channel=getattr(bridges,'remote_channels',{}).get(pid) if pid else None
        if pid and channel is None:return PlainTextResponse('Canal Git remoto no encontrado',status_code=404)
        row=db.one('SELECT revision FROM managed_bridges WHERE project_id=?',(pid,)) if pid else None
        values=draft or {**(asdict(channel) if channel else {}),'revision':str(row['revision']) if row else '0',
                         'request_key':secrets.token_urlsafe(24)}
        values=dict(values)
        project = request.query_params.get("project", "")
        if not draft and not pid and project in cfg.projects:
            values["project_id"] = project
        if not isinstance(values.get('allowed_work_scopes',''),str):
            values['allowed_work_scopes']=', '.join(values['allowed_work_scopes'])
        return render(request,'remote_git_form.html',draft=values,errors=errors or [],status_code=status,
                      edit=channel is not None,machines=await run_in_threadpool(remotes.list_machines))

    async def git_channel_save(request: Request):
        from .remote_git import RemoteGit
        form=await checked_form(request)
        if form is None:return PlainTextResponse('Token CSRF no válido; recarga la página',status_code=403)
        draft={k:str(form.get(k,'')) for k in RemoteGit.__dataclass_fields__ if k!='enabled'}
        draft.update(revision=str(form.get('revision','')),request_key=str(form.get('request_key','')))
        try:
            if form.get('confirm_scope')!='yes':raise BridgeError('ERROR','Confirma el canal privado y los alcances ya autorizados')
            raw={k:v for k,v in draft.items() if k not in ('revision','request_key')}
            raw['poll_seconds']=float(raw['poll_seconds']);raw['enabled']=False
            raw['allowed_work_scopes']=[v.strip() for v in raw['allowed_work_scopes'].split(',') if v.strip()]
            raw['authorization_revision']=int(raw['authorization_revision'] or '0')
            if request.path_params.get('pid') and raw['project_id']!=request.path_params['pid']:
                raise BridgeError('ERROR','La identidad del proyecto no cambia en una edición')
            await run_in_threadpool(bridges.configure_remote_git,raw,draft['revision'],draft['request_key'],request.state.login)
        except (BridgeError,ValueError) as exc:
            return await git_channel_form(request,draft=draft,errors=[str(exc)],status=409 if isinstance(exc,BridgeError) and exc.status=='STALE' else 400)
        if request.query_params.get("from") == "settings":
            return RedirectResponse("/bridges?" + urlencode({"project": raw["project_id"], "notice": "saved"}),
                                    status_code=303)
        return RedirectResponse('/bridges',status_code=303)

    async def git_channel_probe(request: Request):
        form=await checked_form(request)
        if form is None:return PlainTextResponse('Token CSRF no válido; recarga la página',status_code=403)
        try:
            await run_in_threadpool(bridges.probe_remote_git,request.path_params['pid'],str(form.get('revision','')),
                                   str(form.get('request_key','')),form.get('confirm_write')=='yes')
        except BridgeError as exc:
            return render(request,'error.html',status_code=409 if exc.status=='STALE' else 400,errors=[str(exc)])
        return RedirectResponse('/bridges',status_code=303)

    async def bridge_action(request: Request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        pid = request.path_params['pid']
        if pid not in getattr(bridges,'channels',cfg.bridges):
            return PlainTextResponse("Proyecto sin puente configurado", status_code=404)
        action = str(form.get('action',''))
        interval = None
        if action == 'interval':
            raw = str(form.get('poll_seconds',''))
            try:
                if len(raw)>64 or not raw.isascii():raise ValueError()
                interval=float(raw)
                if not math.isfinite(interval) or interval<=0:raise ValueError()
            except ValueError:
                return render(request,"error.html",status_code=400,errors=["Intervalo no válido"])
        try:
            await run_in_threadpool(bridges.action, pid, action,
                expected_revision=str(form.get('revision','')),
                expected_fingerprint=str(form.get('fingerprint','')), interval=interval)
        except BridgeError as error:
            return render(request,"error.html",status_code=409 if error.status=='STALE' else 400,
                          errors=[str(error)])
        if request.query_params.get("from") == "settings":
            return RedirectResponse("/bridges?" + urlencode({"project": pid, "notice": "saved"}) +
                                    "#git-interval-" + quote(pid, safe=""), status_code=303)
        return RedirectResponse('/bridges',status_code=303)

    async def job_new(request: Request):
        return await job_form_page(request, request_key=secrets.token_urlsafe(18), f={}, errors=[])

    async def job_form_page(request: Request, **values):
        return render(request, "job_form.html", coordinator=await coordinator_data(), **values)

    async def job_form_back(request: Request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        key = str(form.get("request_key", ""))
        values = {name: str(form.get(name, "")) for name in
                  ("project", "agent", "title", "instructions", "criteria", "acceptance_required")}
        return await job_form_page(request, request_key=key if KEY_RE.match(key) else secrets.token_urlsafe(18),
                      f=values, errors=[])

    async def submit(request: Request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        key = str(form.get("request_key", ""))
        pid, aid = str(form.get("project", "")), str(form.get("agent", ""))
        title = str(form.get("title", "")).strip()
        instructions = str(form.get("instructions", "")).strip()
        criteria = [c.strip() for c in str(form.get("criteria", "")).splitlines() if c.strip()]
        errors = []
        acceptance = str(form.get("acceptance_required", ""))
        if acceptance not in ("", "0", "1"):
            errors.append("Elección de aceptación no válida")
        if not KEY_RE.match(key):
            errors.append("Clave de solicitud no válida")
        project = cfg.projects.get(pid)
        agent = cfg.agents.get(aid)
        if project is None:
            errors.append("Proyecto no configurado")
        elif project.mode != "herdr":
            errors.append("Este proyecto se gobierna por CONTROL: no admite encargos desde aquí")
        if agent is None or (project is not None and pid not in agent.projects):
            errors.append("Agente no autorizado para ese proyecto")
        if not 1 <= len(title) <= 120:
            errors.append("El título debe tener entre 1 y 120 caracteres")
        if not 1 <= len(instructions) <= 8000:
            errors.append("Las instrucciones deben tener entre 1 y 8000 caracteres")
        if not 1 <= len(criteria) <= 10 or any(len(c) > 300 for c in criteria):
            errors.append("Indica entre 1 y 10 criterios de aceptación (máx. 300 caracteres cada uno)")
        if errors:
            # Keep the submitted fields and valid idempotency key on the same form.
            # An invalid key has not reached create_job, so replace only that key.
            values = {name: str(form.get(name, "")) for name in
                      ("project", "agent", "title", "instructions", "criteria", "acceptance_required")}
            return await job_form_page(request, status_code=400, errors=errors, f=values,
                          request_key=key if KEY_RE.match(key) else secrets.token_urlsafe(18))
        if request.url.path == "/jobs/preview":
            values = {name: str(form.get(name, "")) for name in
                      ("project", "agent", "title", "instructions", "criteria", "acceptance_required")}
            return render(request, "job_preview.html", request_key=key, f=values,
                          preview=dict(title=title, instructions=instructions, criteria=criteria,
                                       acceptance_required=acceptance == "1"), project=project, agent=agent)
        job_id, created = await run_in_threadpool(
            lambda: db.create_job(dedup_key=key, project_id=pid, agent_id=aid, title=title,
                                  instructions=instructions, criteria=criteria, created_by=request.state.login,
                                  acceptance_required=acceptance == "1"))
        if created:
            dispatcher.wake()
        return RedirectResponse(f"/jobs/{job_id}{'' if created else '?dup=1'}", status_code=303)

    async def job_page(request: Request):
        job = await run_in_threadpool(db.job, request.path_params["job_id"])
        if job is None:
            return PlainTextResponse("No existe", status_code=404)
        destination = remote_destination(job, job_id=job["id"])
        if destination:
            return RedirectResponse(destination, status_code=303)
        decision, decision_unknown = execution_projection.read_object(job["decision_json"])
        result, result_unknown = execution_projection.read_object(job["result_json"])
        target, target_unknown = await run_in_threadpool(execution_projection.read_job_target, db, job)
        intents = execution_projection.read_intents(await run_in_threadpool(db.intents, job['id']))
        metadata_unknown = target_unknown or any(i['detail_unknown'] for i in intents)
        goal_acp = target.get("mode") == "goal_acp"
        if job["status"] != "needs_decision" or decision_unknown or metadata_unknown or goal_acp:
            decision = None
        rejected_attempts = await run_in_threadpool(db.rejected_attempts, job["id"])
        if decision and "cancel" in decision.get("choices", []):
            send_state = next((i["state"] for i in intents if i["kind"] == "send_prompt"), None)
            if decision.get("kind") != "target_changed" or not unsent_intent(send_state, job["sent_at"], job["attempts"], rejected_attempts):
                decision = {**decision, "choices": [x for x in decision["choices"] if x != "cancel"],
                            "question": "Conserva el intento y concilia sus efectos; no se acredita una cancelación antes del envío."}
        # The immutable follow-up pin contains private source fingerprints and
        # local paths. Its validated public projection is shown in the follow-up
        # panel; do not re-export the raw pin through the legacy intent dump.
        for intent in intents:
            if isinstance(intent["detail"], dict):
                intent["detail"] = {key: value for key, value in intent["detail"].items()
                                    if key not in ("followup_binding", "job_result_binding")}
        wait_info = await run_in_threadpool(wait_explanation.explain, db, job["id"])
        workflow = await run_in_threadpool(lambda: execution_view.job_view(db, reviewer.store, job, wait=wait_info, intents=intents, cfg=cfg, resolution_manager=remotes))
        configured_returns = [source for source in cfg.inbound_sources.values()
                              if source.project_id == job["project_id"] and source.assignment_id == job["id"]]
        context_agent = job["agent_id"] if any(source.project_id == job["project_id"] and source.agent_id == job["agent_id"]
                                              for source in cfg.inbound_sources.values()) else ""
        return_context_url = "/inbox?" + urlencode({"project":job["project_id"],"agent":context_agent})
        matched_cards = []
        if target.get('mode') == 'control':
            project_cards = await run_in_threadpool(delivery_cards.cards, cfg, db, {'project':job['project_id']})
            matched_cards = [card for card in project_cards if any(j['id']==job['id'] for j in card['jobs'])]
        from .ticket_preparation import visible_note, unavailable_reason
        ticket_note = await run_in_threadpool(visible_note, db, job) if cfg.prepare_tickets else None
        return render(request, "job.html", job=job, ticket_note=ticket_note,
                      preparation_reason=await run_in_threadpool(unavailable_reason, db, job) if cfg.prepare_tickets and not ticket_note else "",
                      has_configured_returns=bool(configured_returns), delivery_cards=matched_cards,
                      return_context_url=return_context_url, wait_info=wait_info, workflow=workflow,
                      control_followup=workflow["control_followup"],
                      control_job_result=workflow["control_job_result"],
                      control_global_guidance=execution_view.control_guidance(workflow["control_followup"] or {}),
                      control_result_guidance=execution_view.control_job_guidance(workflow["control_job_result"] or {}),
                      acceptance=await run_in_threadpool(local_acceptance.view, db, job["id"]),
                      acceptance_key=secrets.token_urlsafe(18), events=await run_in_threadpool(db.events, job["id"]),
                      can_cancel=not metadata_unknown and not goal_acp and cancellation_action(job["status"], next((i["state"] for i in intents if i["kind"] == "send_prompt"), None), job["sent_at"], job["attempts"], rejected_attempts) is not None,
                      intents=intents, criteria=json.loads(job["criteria_json"]),
                      result=result, result_unknown=result_unknown,
                      decision=decision, decision_key=secrets.token_urlsafe(18),
                      recovery=(None if metadata_unknown or goal_acp else await run_in_threadpool(job_recovery.view, db, cfg, job['id'])),
                      recovery_key=secrets.token_urlsafe(18),
                      occurrence=await run_in_threadpool(
                          db.one, "SELECT * FROM occurrences WHERE id=?", (job["occurrence_id"] or "",)),
                      target=target, metadata_unknown=metadata_unknown, target_unknown=target_unknown,
                      project=cfg.projects.get(job["project_id"]), agent=cfg.agents.get(job["agent_id"]),
                      dup=request.query_params.get("dup") == "1", live=job["status"] not in TERMINAL)

    async def accept_local(request: Request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        jid = request.path_params["job_id"]
        try:
            raw_checked = form.getlist("checked_criteria")
            if any(not re.fullmatch(r"[1-9][0-9]?", str(x)) for x in raw_checked):
                raise local_acceptance.AcceptanceError("Criterios comprobados no válidos")
            checked = [int(x) for x in raw_checked]
            await run_in_threadpool(lambda: local_acceptance.decide(db, jid,
                decision_id=str(form.get("decision_id", "")), fingerprint=str(form.get("fingerprint", "")),
                expected_sequence=str(form.get("expected_sequence", "")), choice=str(form.get("choice", "")),
                checked_criteria=checked, note=str(form.get("note", "")), by=request.state.login))
        except (local_acceptance.AcceptanceError, ValueError) as error:
            return render(request, "error.html", status_code=409, errors=[str(error)],
                          return_url=f"/jobs/{quote(jid, safe='')}#local-acceptance", return_label="Volver a comprobar la entrega")
        dispatcher.wake()
        return RedirectResponse(f"/jobs/{quote(jid, safe='')}#local-acceptance", status_code=303)

    async def reconcile_control(request: Request):
        if await checked_form(request) is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        jid = request.path_params['job_id']
        job = db.job(jid)
        if not job or job['status'] != 'control_uncertain' or dispatcher.busy(jid):
            return PlainTextResponse("No hay una publicación incierta disponible para conciliar", status_code=409)
        from .control_delivery import deliver
        await run_in_threadpool(lambda: deliver(db, cfg.projects[job['project_id']], jid, reconcile=True))
        return RedirectResponse(f'/jobs/{jid}', status_code=303)

    async def recover_job(request: Request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse('Token CSRF no válido; recarga la página', status_code=403)
        jid = request.path_params['job_id']
        try:
            await run_in_threadpool(dispatcher.request_recovery, jid, str(form.get('request_key', '')),
                                   str(form.get('fingerprint', '')), request.state.login)
        except job_recovery.RecoveryConflict as exc:
            return render(request, 'error.html', status_code=409, errors=[str(exc)],
                          return_url=f'/jobs/{quote(jid, safe="")}#graph-recovery', return_label='Volver al encargo')
        return RedirectResponse(f'/jobs/{quote(jid, safe="")}#graph-recovery', status_code=303)

    async def decide(request: Request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        jid = request.path_params["job_id"]
        key = str(form.get("decision_key", ""))
        choice = str(form.get("choice", ""))
        if not KEY_RE.match(key):
            return PlainTextResponse("Clave no válida", status_code=400)
        res = await run_in_threadpool(lambda: db.record_decision(
            decision_id=key, job_id=jid, interrupt_id=str(form.get("interrupt_id", "")), choice=choice,
            by=request.state.login))
        if res == "ok":
            dispatcher.launch(jid, "answer", {"choice": choice, "by": request.state.login, "decision_id": key})
        elif res not in ("duplicate",):
            return render(request, "error.html", status_code=409,
                          errors=[f"La decisión no se aplicó ({res}): el encargo ya no espera esa respuesta"])
        return RedirectResponse(f"/jobs/{jid}", status_code=303)

    async def cancel(request: Request):
        if await checked_form(request) is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        jid = request.path_params["job_id"]
        res = await run_in_threadpool(db.cancel, jid, request.state.login)
        if res == "not_cancellable":
            return render(request, "error.html", status_code=409, errors=[
                "No se acredita que siga sin enviar o publicar. Conserva el intento y concilia sus efectos antes de retirar o sustituir el encargo."])
        dispatcher.wake()
        return RedirectResponse(f"/jobs/{jid}", status_code=303)

    async def queue(request: Request):
        if request.path_params["action"] not in ("pause", "resume"):
            return PlainTextResponse("No existe", status_code=404)
        if await checked_form(request) is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        if request.path_params["action"] == "resume":
            try:
                await run_in_threadpool(central_maintenance.resume_queue, remotes, db, request.state.login)
            except remote_web.RemoteMachineError as exc:
                return render(request, "error.html", status_code=409, errors=[str(exc)])
        else:
            await run_in_threadpool(db.set_paused, True, request.state.login)
        dispatcher.wake()
        return RedirectResponse("/", status_code=303)

    async def control_page(request: Request):
        project = cfg.projects.get(request.path_params["pid"])
        if project is None or project.mode != "control":
            return PlainTextResponse("No existe", status_code=404)
        state = await run_in_threadpool(control.read_state, project.control_state)
        try:
            live = [a for a in await run_in_threadpool(herdr.agent_list)
                    if str(a.get("cwd", "")).startswith(str(project.path))]
        except HerdrError as e:
            live = [{"agent": "?", "agent_status": f"Herdr no accesible ({e.code})"}]
        def retained_jobs():
            from .control_followup import read_followup
            from .control_job_result import read_job_result
            rows = db.rows("SELECT * FROM jobs WHERE project_id=? ORDER BY created_at DESC,rowid DESC", (project.id,))
            entries = []
            for row in rows:
                target, invalid = execution_projection.read_object(row['target_json'])
                if invalid or target.get('mode') != 'control':
                    continue
                followup = read_followup(db, cfg, row['id'])
                result = read_job_result(db, cfg, row['id'])
                entries.append(dict(job=dict(row), followup=followup, job_result=result,
                                    result_guidance=execution_view.control_job_guidance(result),
                                    guidance=execution_view.control_guidance(followup)))
            return entries
        cards = await run_in_threadpool(delivery_cards.cards, cfg, db, {"project":project.id})
        path = "/projects/" + quote(project.id, safe="") + "/control"
        selected_id = request.query_params.get("delivery", "")
        selected = next((card for card in cards if card["event"] == selected_id), None)
        mode = request.query_params.get("deliveries") == "history"
        if selected_id and selected is None:
            return render(request, "error.html", status_code=404, errors=["Entrega CONTROL no localizada."],
                          return_url=path, return_label="Volver al proyecto CONTROL")
        history_link = work_view.url(path, deliveries="history") + "#control-deliveries"
        displayed, pager = (work_view.page_of(cards, request.query_params.get("page"),
                              lambda n: work_view.url(path, deliveries="history", page=n) + "#control-deliveries")
                            if mode else ([selected] if selected else work_view.recent_deliveries(cards), None))
        return render(request, "control.html", project=project, state=state, live=live,
                      delivery_cards=displayed, selected_delivery=selected, delivery_history=history_link,
                      delivery_pager=pager, delivery_total=len(cards),
                      followed_jobs=await run_in_threadpool(retained_jobs),
                      control_cycle=await run_in_threadpool(bridges.control_cycles.view,project.id)
                          if hasattr(bridges,'control_cycles') else {'configured':False})

    async def control_cycle_action(request: Request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse('Token CSRF no válido; recarga la página',status_code=403)
        pid=request.path_params['pid']
        if pid not in cfg.projects or not getattr(cfg.projects[pid],'control_reader',None):
            return PlainTextResponse('No existe adaptador CONTROL',status_code=404)
        kind=str(form.get('action',''))
        common={'csrf','action','revision','fingerprint'}
        fields={'check':set(),'accept':{'control_sha256','control_commit'},
                'reconcile_initial_pin':{'previous_reader_sha256','confirm_initial_pin'},
                'finish':{'control_sha256','acceptance_id','receipt_sha256','receipt_file',
                          'receipt_commit','receipt_path','whole_assignment_completed'}}
        if kind not in fields or set(form)-common-fields[kind] or any(len(form.getlist(k))!=1 for k in form):
            return PlainTextResponse('Operación CONTROL no válida',status_code=400)
        payload={k:str(form[k]) for k in fields[kind] if k in form and str(form[k])}
        if kind=='finish':
            payload['whole_assignment_completed']=form.get('whole_assignment_completed')=='yes'
        if kind=='reconcile_initial_pin':
            payload['confirm_initial_pin']=form.get('confirm_initial_pin')=='yes'
        try:
            await run_in_threadpool(bridges.control_action,pid,kind,payload,
                    revision=str(form.get('revision','')),fingerprint=str(form.get('fingerprint','')),by=request.state.login)
        except (BridgeError,ValueError) as exc:
            draft={k:str(form.get(k,'')) for k in (common | fields[kind]) if k!='csrf'}
            return render(request,'control_cycle_error.html',status_code=409,errors=[str(exc)],
                          project=cfg.projects[pid],draft=draft)
        return RedirectResponse('/projects/'+pid+'/control',status_code=303)

    # ------------------------------------------------------------ schedules
    def deps_cycle(task_id: str | None, deps: list[str]) -> bool:
        seen, stack = set(), list(deps)
        while stack:
            t = stack.pop()
            if t == task_id:
                return True
            if t in seen:
                continue
            seen.add(t)
            r = db.task_revision(t) if db.task(t) else None
            stack.extend(json.loads(r["depends_on_json"]) if r else [])
        return False

    # Form and preview pages may be kept by the browser for Back/Forward (and its back/forward cache);
    # everything else stays no-store. Re-submitting a kept page is safe: create is deduplicated by
    # request_key and edit is rejected unless its base revision is still current.
    FORM_CACHE = {"Cache-Control": "private, no-cache"}

    def form_ctx(f: dict, sid: str | None = None, sched=None, base_revision: str | None = None,
                 request_key: str | None = None, clone_sid: str | None = None):
        current = sched if sched is not None else (db.one("SELECT task_id FROM schedules WHERE id=?", (sid,)) if sid else None)
        own_task = current["task_id"] if current else None
        choices = [dict(task) for task in db.task_choices() if task["id"] != own_task]
        available = {task['id'] for task in choices}
        # Preserve unavailable/invalid selections visibly. A failed lookup must not
        # silently turn the next submission into an intentional dependency removal.
        unavailable = list(dict.fromkeys(d for d in f.get('depends_on', []) if d not in available))
        return dict(f=f, sid=sid, clone_sid=clone_sid, sched=sched, tasks=choices, default_tz=cfg.default_tz,
                    unavailable_dependencies=unavailable,
                    base_revision=base_revision,
                    request_key=request_key if request_key and KEY_RE.match(request_key) else secrets.token_urlsafe(18))

    def current_revision(sid: str) -> str | None:
        s = db.one("SELECT s.revision, t.revision AS task_revision FROM schedules s JOIN tasks t ON t.id=s.task_id"
                   " WHERE s.id=?", (sid,))
        return f"{s['task_revision']}.{s['revision']}" if s else None

    def form_page(request: Request, f: dict, sid: str | None, form=None, status_code: int = 200,
                  clone_sid: str | None = None, **extra):
        """(Re)render the schedule form keeping the identity it was opened with: request key and base revision."""
        base = request_key = None
        if form is not None:
            base = str(form.get("base_revision", "") or form.get("expected_revision", "")) or None
            request_key = str(form.get("request_key", ""))
        resp = render(request, "schedule_form.html", status_code=status_code, server_values=form is not None, **extra,
                      **form_ctx(f, sid, base_revision=base, request_key=request_key, clone_sid=clone_sid))
        resp.headers.update(FORM_CACHE)
        return resp

    def conflict_page(request: Request, f: dict, sid: str, form, current: str | None):
        return form_page(request, f, sid, form, status_code=409, conflict=current, errors=[
            "Esta edición partía de una revisión anterior: otra pestaña o persona guardó cambios después de abrirla. "
            "No se ha guardado nada. Abre la versión actual y vuelve a aplicar tus cambios."])

    async def schedules_page(request: Request):
        rows = await run_in_threadpool(db.rows, (
            "SELECT s.*, r.title, r.agent_id, r.target_json, t.project_id FROM schedules s"
            " JOIN tasks t ON t.id=s.task_id JOIN task_revisions r ON r.task_id=t.id AND r.revision=t.revision"
            " ORDER BY s.state='active' DESC, s.next_fire_utc IS NULL, s.next_fire_utc, s.created_at DESC"))
        project = request.query_params.get("project", "")
        items = [{"s": s, "spec": schedule_projection.read_spec(s["spec_json"]), "target": json.loads(s["target_json"])}
                 for s in rows if not project or s["project_id"] == project]
        return render(request, "schedules.html", items=items, clock_running=scheduler.running if scheduler else False,
                      selected_project=project,
                      last_tick=scheduler.last_tick if scheduler else None,
                      clock_error=scheduler.last_error if scheduler else None, observed_at=clock(), refresh=10)

    async def schedule_new(request: Request):
        f = {"kind": "once", "tz": cfg.default_tz, "grace_min": "15", "priority": "0", "target_mode": "managed",
             "interval_unit": "h", "weekdays": [], "depends_on": []}
        return form_page(request, f, None)

    def clone_guard(request: Request, form, clone_sid: str):
        """Cloning is a separate local create, never an edit or remote fallback."""
        if form.get("sid") or not KEY_RE.fullmatch(str(form.get("request_key", ""))):
            return render(request, "error.html", status_code=400, errors=["Identidad de la copia no válida; vuelve a abrir Clonar."])
        source = db.one("SELECT task_id FROM schedules WHERE id=?", (clone_sid,))
        if source is None:
            return PlainTextResponse("No existe", status_code=404)
        destination = remote_destination(db.task_revision(source["task_id"]))
        if destination:
            return render(request, "error.html", status_code=409, errors=[
                "Esta programación es remota. No se ha creado una copia local; abre su editor específico."],
                return_url=destination.removesuffix("/jobs") + "/schedules/" + quote(clone_sid, safe="") + "/clone",
                return_label="Abrir clonación remota")
        base = str(form.get("base_revision", "") or form.get("expected_revision", ""))
        if base != current_revision(clone_sid):
            return form_page(request, schedule_form.raw_fields(form), None, form, status_code=409,
                             clone_sid=clone_sid, conflict=current_revision(clone_sid), errors=[
                                 "La programación original cambió desde que abriste la copia. No se ha guardado nada. "
                                 "Vuelve a abrir Clonar para revisar la versión actual."])
        return None

    async def _validated(request: Request, form, sid: str | None, clone_sid: str | None = None):
        f = schedule_form.raw_fields(form)
        known = db.known_task_ids()
        task_id = None
        reference_sid = sid or clone_sid
        if reference_sid:
            s = db.one("SELECT * FROM schedules WHERE id=?", (reference_sid,))
            if s is None:
                return None, None, None, None, ["No existe la programación"]
            task_id = s["task_id"]
            if sid:
                f["project"] = db.task(task_id)["project_id"]  # an existing task keeps its project; a clone is new
        rev, spec, errors = schedule_form.validate(f, cfg, known, clock(), editing=bool(reference_sid))
        if rev and deps_cycle(task_id if sid else None, rev["depends_on"]):
            errors = ["Las dependencias forman un ciclo"]
        target = None
        if not errors:
            if f["target_mode"] == "control":
                target = cfg.projects[f['project']].control_delivery.target()
                prior = f.get('control_channel_sha256')
                if prior and prior != target['channel_sha256']:
                    errors = ['Cambió el canal CONTROL desde la vista previa; revisa de nuevo el destino']
                elif not prior and request.url.path not in ('/schedules/preview', '/schedules/form'):
                    errors = ['Revisa la vista previa del canal CONTROL antes de guardar']
                else:
                    f['control_channel_sha256'] = target['channel_sha256']
            elif f["target_mode"] == "pin_current":
                try:
                    target = await run_in_threadpool(schedule_form.capture_target, herdr, cfg, rev["agent_id"],
                                                     f["project"])
                except ValueError as e:
                    errors = [str(e)]
            elif f["target_mode"] == "keep":
                cur = db.task_revision(task_id)
                target = json.loads(cur["target_json"])
                if (target.get("mode") != "pinned" or cur["agent_id"] != rev["agent_id"]
                        or db.task(task_id)["project_id"] != f["project"]):
                    errors = ["El destino fijado actual no corresponde a ese proyecto y agente: elige destino de nuevo"]
            else:
                target = {"mode": "managed"}
        return f, rev, spec, target, errors

    async def schedule_preview(request: Request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        sid = str(form.get("sid", "")) or None
        clone_sid = str(form.get("clone_sid", "")) or None
        if clone_sid and (blocked := clone_guard(request, form, clone_sid)) is not None:
            return blocked
        base = str(form.get("base_revision", "")) if clone_sid else None
        if sid:
            # The base revision comes from when the form was opened, never from the current state.
            base = str(form.get("base_revision", ""))
            current = current_revision(sid)
            if current is None:
                return PlainTextResponse("No existe", status_code=404)
            if base != current:
                return conflict_page(request, schedule_form.raw_fields(form), sid, form, current)
        f, rev, spec, target, errors = await _validated(request, form, sid, clone_sid)
        if errors:
            return form_page(request, f or schedule_form.raw_fields(form), sid, form, status_code=400,
                             clone_sid=clone_sid, errors=errors)
        if target.get("mode") == "pinned":
            f["pin_terminal"], f["pin_conversation"] = target.get("terminal_id") or "", target.get("conversation_id") or ""
        upcoming = preview(spec, clock(), 7)  # One look-ahead detects truncation without enumerating a recurrence.
        resp = render(request, "schedule_preview.html", f=f, sid=sid, clone_sid=clone_sid, rev=rev, spec=spec, target=target,
                      describe=describe(spec), upcoming=upcoming[:6], upcoming_truncated=len(upcoming) > 6,
                      next_on_activation=scheduling._next_on_activation(spec, clock()),
                      expected_revision=base, request_key=str(form.get("request_key", "")),
                      project=cfg.projects[f["project"]], agent=cfg.agents.get(rev["agent_id"]))
        resp.headers.update(FORM_CACHE)
        return resp

    async def schedule_form_back(request: Request):
        """'Volver a editar' from the preview: the form again with the same values and identity."""
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        sid = str(form.get("sid", "")) or None
        clone_sid = str(form.get("clone_sid", "")) or None
        if clone_sid and (blocked := clone_guard(request, form, clone_sid)) is not None:
            return blocked
        if sid and current_revision(sid) is None:
            return PlainTextResponse("No existe", status_code=404)
        return form_page(request, schedule_form.raw_fields(form), sid, form, clone_sid=clone_sid)

    async def _confirmed(request: Request, form, sid, clone_sid=None):
        f, rev, spec, target, errors = await _validated(request, form, sid, clone_sid)
        if not errors and target.get("mode") == "pinned" and f["target_mode"] == "pin_current":
            if (target.get("terminal_id") or "") != f["pin_terminal"] or \
                    (target.get("conversation_id") or "") != f["pin_conversation"]:
                errors = ["El destino cambió desde la vista previa: vuelve a revisarlo"]
        return f, rev, spec, target, errors

    async def schedule_create(request: Request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        if form.get("clone_sid"):
            return await save_clone(request, form, str(form["clone_sid"]))
        key = str(form.get("request_key", ""))
        if not KEY_RE.match(key):
            return render(request, "error.html", status_code=400, errors=["Clave de solicitud no válida"])
        f, rev, spec, target, errors = await _confirmed(request, form, None)
        if errors:
            return form_page(request, f, None, form, status_code=400, errors=errors)
        rev["target"] = target
        try:
            sid, created = await run_in_threadpool(lambda: scheduling.create(
                db, create_key=key, project_id=f["project"], rev=rev, spec=spec,
                activate=form.get("activate") == "1", by=request.state.login, at=clock()))
        except SpecError as e:
            return form_page(request, f, None, form, status_code=400, errors=[str(e)])
        return RedirectResponse(f"/schedules/{sid}{'' if created else '?dup=1'}", status_code=303)

    async def schedule_clone_form(request: Request):
        sid = request.path_params["sid"]
        source = db.one("SELECT * FROM schedules WHERE id=?", (sid,))
        if source is None:
            return PlainTextResponse("No existe", status_code=404)
        task = db.task(source["task_id"])
        rev = db.task_revision(task["id"], task["revision"])
        destination = remote_destination(rev)
        if destination:
            return RedirectResponse(destination.removesuffix("/jobs") + "/schedules/" + quote(sid, safe="") + "/clone", status_code=303)
        key = request.query_params.get("request_key", "")
        if not key:
            # The stable request identity is not a credential. Reload/history cannot create another copy.
            return RedirectResponse(request.url.path + "?request_key=" + secrets.token_urlsafe(18), status_code=303)
        if not KEY_RE.fullmatch(key):
            return render(request, "error.html", status_code=400, errors=["Identidad de la copia no válida; vuelve a abrir Clonar."])
        existing = db.one("SELECT id FROM schedules WHERE create_key=?", (f"clone:{sid}:{key}",))
        if existing:
            return RedirectResponse(f"/schedules/{existing['id']}?dup=1", status_code=303)
        spec = schedule_projection.read_spec(source["spec_json"])
        if spec is None:
            return render(request, "error.html", status_code=409, errors=[schedule_projection.UNREADABLE,
                          "No se clona un horario con valores sustituidos; el original se conserva."],
                          return_url=f"/schedules/{sid}", return_label="Ver el registro conservado")
        f = schedule_form.form_from_existing(rev, spec, task["project_id"])
        resp = render(request, "schedule_form.html", **form_ctx(f, clone_sid=sid,
                      base_revision=f"{task['revision']}.{source['revision']}", request_key=key))
        resp.headers.update(FORM_CACHE)
        return resp

    async def save_clone(request: Request, form, sid: str):
        if str(form.get("clone_sid", "")) != sid or form.get("sid"):
            return render(request, "error.html", status_code=400, errors=["Identidad de la copia no válida; vuelve a abrir Clonar."])
        key = str(form.get("request_key", ""))
        if not KEY_RE.fullmatch(key):
            return render(request, "error.html", status_code=400, errors=["Clave de solicitud no válida"])
        create_key = f"clone:{sid}:{key}"
        # A repeated completed submission is still the same copy, even if the source changed meanwhile.
        existing = db.one("SELECT id FROM schedules WHERE create_key=?", (create_key,))
        if existing:
            return RedirectResponse(f"/schedules/{existing['id']}?dup=1", status_code=303)
        if (blocked := clone_guard(request, form, sid)) is not None:
            return blocked
        f, rev, spec, target, errors = await _confirmed(request, form, None, sid)
        if errors:
            return form_page(request, f or schedule_form.raw_fields(form), None, form, status_code=400, clone_sid=sid, errors=errors)
        rev["target"] = target
        try:
            clone, created = await run_in_threadpool(lambda: scheduling.create(
                db, create_key=create_key, project_id=f["project"], rev=rev, spec=spec,
                activate=False, by=request.state.login, at=clock(),
                clone_from=(sid, str(form.get("expected_revision", "")))))
        except scheduling.CloneConflict as exc:
            return form_page(request, f, None, form, status_code=409, clone_sid=sid,
                             conflict=current_revision(sid), errors=[str(exc)])
        except SpecError as exc:
            return form_page(request, f, None, form, status_code=400, clone_sid=sid, errors=[str(exc)])
        return RedirectResponse(f"/schedules/{clone}{'' if created else '?dup=1'}", status_code=303)

    async def schedule_clone(request: Request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        return await save_clone(request, form, request.path_params["sid"])

    async def schedule_page(request: Request):
        sid = request.path_params["sid"]
        s = await run_in_threadpool(db.one, "SELECT * FROM schedules WHERE id=?", (sid,))
        if s is None:
            return PlainTextResponse("No existe", status_code=404)
        task = db.task(s["task_id"])
        rev = db.task_revision(s["task_id"])
        destination = remote_destination(rev, schedule_id=sid)
        if destination:
            return RedirectResponse(destination, status_code=303)
        spec = schedule_projection.read_spec(s["spec_json"])
        observed_at = clock()
        upcoming, projection_failed = [], False
        if spec is not None and s["next_fire_utc"] is not None:
            # The cursor remains intact: only future, representable predictions.
            upcoming, _, projection_failed = schedule_projection.project(
                spec, max(observed_at, s["next_fire_utc"] - 1e-6), limit=5)
        if spec is None or projection_failed:
            # Read-only fallback: no raw specification, preview, workflow or
            # edit defaults are inferred from an unreadable retained record.
            return render(request, "schedule_unreadable.html", s=s, task=task, rev=rev,
                          occurrences=db.rows("SELECT * FROM occurrences WHERE schedule_id=? "
                                              "ORDER BY scheduled_for DESC LIMIT 200", (sid,)),
                          notices=db.rows("SELECT id,at,kind FROM events WHERE schedule_id=? "
                                          "ORDER BY id DESC LIMIT 200", (sid,)))
        occ = await run_in_threadpool(db.rows, (
            "SELECT o.*, j.status AS job_status, j.status_detail AS job_detail, j.attempts, j.result_json,"
            " j.blocked_reason, j.sent_at AS job_sent_at, i.state AS send_state,"
            " (SELECT COUNT(*) FROM events e WHERE e.job_id=j.id AND e.kind='send_rejected') AS rejected_attempts FROM occurrences o LEFT JOIN jobs j ON j.id=o.job_id"
            " LEFT JOIN intents i ON i.job_id=j.id AND i.kind='send_prompt'"
            " WHERE o.schedule_id=? ORDER BY o.scheduled_for DESC LIMIT 200"), (sid,))
        occ = [dict(o) for o in occ]
        for occurrence in occ:
            occurrence["can_cancel"] = cancellation_action(occurrence["job_status"], occurrence["send_state"], occurrence["job_sent_at"], occurrence["attempts"], occurrence["rejected_attempts"]) is not None
            occurrence["result"], occurrence["receipt_unknown"] = execution_projection.read_object(occurrence["result_json"])
        selected = await run_in_threadpool(db.one,
            "SELECT j.* FROM jobs j JOIN occurrences o ON o.id=j.occurrence_id WHERE o.schedule_id=? "
            "ORDER BY CASE WHEN j.status IN ('succeeded','failed','cancelled','control_published') THEN 1 ELSE 0 END, "
            "j.created_at DESC,j.rowid DESC LIMIT 1", (sid,))
        workflow = await run_in_threadpool(execution_view.job_view, db, reviewer.store, selected, cfg=cfg, resolution_manager=remotes) if selected else None
        return render(request, "schedule.html", workflow=workflow, s=s, task=task, rev=rev, spec=spec, describe=describe(spec),
                      target=json.loads(rev["target_json"]), occurrences=occ, upcoming=upcoming, observed_at=observed_at,
                      revisions=db.rows("SELECT * FROM task_revisions WHERE task_id=? ORDER BY revision DESC",
                                        (s["task_id"],)),
                      srevisions=db.rows("SELECT * FROM schedule_revisions WHERE schedule_id=? ORDER BY revision DESC",
                                         (sid,)),
                      events=db.rows("SELECT * FROM events WHERE schedule_id=? ORDER BY id DESC LIMIT 200", (sid,)),
                      project=cfg.projects[task["project_id"]], agent=cfg.agents.get(rev["agent_id"]),
                      PRE_SEND=PRE_SEND, dup=request.query_params.get("dup") == "1", refresh=10)

    async def schedule_edit_form(request: Request):
        sid = request.path_params["sid"]
        s = db.one("SELECT * FROM schedules WHERE id=?", (sid,))
        if s is None:
            return PlainTextResponse("No existe", status_code=404)
        task = db.task(s["task_id"])
        destination = remote_destination(db.task_revision(s["task_id"], task["revision"]))
        if destination:
            return RedirectResponse(destination.removesuffix("/jobs") + "/schedules/" + quote(sid, safe="") + "/edit", status_code=303)
        spec = schedule_projection.read_spec(s["spec_json"])
        if spec is None:
            return render(request, "error.html", status_code=409,
                          errors=[schedule_projection.UNREADABLE,
                                  "No se abre un editor con valores sustituidos; no se ha modificado nada."],
                          return_url=f"/schedules/{sid}", return_label="Ver el registro conservado")
        f = schedule_form.form_from_existing(db.task_revision(s["task_id"], task["revision"]),
                                             spec, task["project_id"])
        resp = render(request, "schedule_form.html",
                      **form_ctx(f, sid, s, base_revision=f"{task['revision']}.{s['revision']}"))
        resp.headers.update(FORM_CACHE)
        return resp

    async def schedule_edit(request: Request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        if form.get("clone_sid"):
            return render(request, "error.html", status_code=400, errors=["Una copia no puede guardarse como edición del original."])
        sid = request.path_params["sid"]
        expected = str(form.get("expected_revision", ""))
        if current_revision(sid) is None:
            return PlainTextResponse("No existe", status_code=404)
        row = db.one("SELECT task_id FROM schedules WHERE id=?", (sid,))
        destination = remote_destination(db.task_revision(row["task_id"]))
        if destination:
            return render(request, "error.html", status_code=409, errors=[
                "Esta programación es remota. No se aplicaron cambios desde el formulario local; abre su editor específico."],
                return_url=destination.removesuffix("/jobs") + "/schedules/" + quote(sid,safe="") + "/edit",
                return_label="Abrir editor de programación remota")
        f, rev, spec, target, errors = await _confirmed(request, form, sid)
        if errors:
            return form_page(request, f or schedule_form.raw_fields(form), sid, form, status_code=400, errors=errors)
        rev["target"] = target
        # The base revision is re-checked inside the same write transaction (scheduling.edit).
        res = await run_in_threadpool(lambda: scheduling.edit(
            db, sid, expected_revision=expected, rev=rev, spec=spec, by=request.state.login, at=clock()))
        if res.get("error") == "stale":
            return conflict_page(request, schedule_form.raw_fields(form), sid, form, current_revision(sid))
        if res.get("error"):
            return PlainTextResponse("No existe", status_code=404)
        dispatcher.wake()
        return RedirectResponse(f"/schedules/{sid}", status_code=303)

    async def schedule_action(request: Request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        sid, action = request.path_params["sid"], request.path_params["action"]
        who = request.state.login
        row = db.one("SELECT task_id FROM schedules WHERE id=?", (sid,))
        revision_row = db.task_revision(row["task_id"]) if row else None
        destination = remote_destination(revision_row)
        if destination:
            target = json.loads(revision_row["target_json"])
            try:
                revision, _ = remote_web.revision_and_key(form)
                await run_in_threadpool(remotes.schedule_action, target["machine_id"], sid, action, revision, who)
            except (remote_web.RemoteMachineError, ValueError) as exc:
                return render(request, "error.html", status_code=409, errors=[str(exc),
                    "No se aplicó una acción desde el formulario local sin revisión válida. Abre la ficha remota actual."],
                    return_url=destination+"#remote-schedules", return_label="Ver programación remota")
            return RedirectResponse(destination+"#remote-schedules", status_code=303)
        if action == "pause":
            res = await run_in_threadpool(scheduling.pause, db, sid, who)
        elif action == "resume":
            res = await run_in_threadpool(scheduling.resume, db, sid, who, clock())
        elif action == "skip":
            res = await run_in_threadpool(scheduling.skip_next, db, sid, who)
        else:
            return PlainTextResponse("No existe", status_code=404)
        if res == "expired":
            return render(request, "error.html", status_code=409, errors=[
                "No queda ninguna ejecución dentro de la tolerancia: edita la fecha para reactivarla."])
        return RedirectResponse(f"/schedules/{sid}", status_code=303)

    async def occurrence_cancel(request: Request):
        if await checked_form(request) is None:
            return PlainTextResponse("Token CSRF no válido; recarga la página", status_code=403)
        oid = request.path_params["oid"]
        o = db.one("SELECT schedule_id FROM occurrences WHERE id=?", (oid,))
        if o is None:
            return PlainTextResponse("No existe", status_code=404)
        res = await run_in_threadpool(scheduling.cancel_occurrence, db, oid, request.state.login)
        if res == "not_cancellable":
            return render(request, "error.html", status_code=409, errors=[
                "No se acredita que siga sin enviar o publicar. Conserva el intento y concilia sus efectos antes de retirar o sustituir el encargo."])
        dispatcher.wake()
        return RedirectResponse(f"/schedules/{o['schedule_id']}", status_code=303)

    from . import agy_policy, central_maintenance, settings_web
    from . import goal_web
    goal_runtime=goal_web.Runtime(cfg,db,reviewer,remotes)
    db.wake_goals=goal_runtime.wake
    routes = [
        *goal_web.routes(goal_runtime,render,checked_form,dispatcher,secret),
        *access_web.routes(access, render, checked_form),
        *central_maintenance.routes(cfg, db, render, checked_form, remotes),
        *settings_web.routes(cfg, db, render, remotes, bridges, inbox, clock),
        *agy_policy.routes(cfg, db, checked_form),
        *review_web.routes(cfg, db, render, checked_form, reviewer),
        *remote_web.routes(cfg, render, checked_form, remotes, clock=clock, bridges=bridges),
        Route("/", index),
        Route("/attention", attention_page),
        *diagnostics_web.routes(db, cfg, render, clock, scheduler, remotes=remotes),
        Route("/bridges", bridges_page),
        Route("/bridges/git/new", git_channel_form),
        Route("/bridges/git/new", git_channel_save, methods=["POST"]),
        Route("/bridges/git/{pid:str}/probe", git_channel_probe, methods=["POST"]),
        Route("/bridges/git/{pid:str}/edit", git_channel_form),
        Route("/bridges/git/{pid:str}/edit", git_channel_save, methods=["POST"]),
        Route("/bridges/{pid:str}/action", bridge_action, methods=["POST"]),
        Route("/tasks", tasks_page),
        Route("/agenda", tasks_page),
        Route("/tasks/{tid:str}", task_page),
        Route("/tasks/{tid:str}/priority", task_priority, methods=["POST"]),
        *[Route(path, catalog_page) for path in ("/projects", "/agents", "/evidence", "/evolution")],
        Route("/agents/acp/{mid:str}", probe_acp_profile, methods=["POST"]),
        Route("/inbox", inbox_page),
        Route("/api/inbox", inbox_api),
        Route("/inbox/{sid:str}/refresh", inbox_refresh, methods=["POST"]),
        Route("/inbox/{sid:str}/interval", inbox_interval, methods=["POST"]),
        Route("/api/inbox/{sid:str}/interval", inbox_interval, methods=["POST"]),
        Route("/jobs/new", job_new),
        Route("/jobs/preview", submit, methods=["POST"]),
        Route("/jobs/form", job_form_back, methods=["POST"]),
        Route("/schedules", schedules_page),
        Route("/schedules", schedule_create, methods=["POST"]),
        Route("/schedules/new", schedule_new),
        Route("/schedules/preview", schedule_preview, methods=["POST"]),
        Route("/schedules/form", schedule_form_back, methods=["POST"]),
        Route("/schedules/{sid:str}", schedule_page),
        Route("/schedules/{sid:str}/clone", schedule_clone_form),
        Route("/schedules/{sid:str}/clone", schedule_clone, methods=["POST"]),
        Route("/schedules/{sid:str}/edit", schedule_edit_form),
        Route("/schedules/{sid:str}/edit", schedule_edit, methods=["POST"]),
        Route("/schedules/{sid:str}/action/{action:str}", schedule_action, methods=["POST"]),
        Route("/occurrences/{oid:str}/cancel", occurrence_cancel, methods=["POST"]),
        Route("/jobs", submit, methods=["POST"]),
        Route("/jobs/{job_id:str}", job_page),
        Route("/jobs/{job_id:str}/acceptance", accept_local, methods=["POST"]),
        Route("/jobs/{job_id:str}/decide", decide, methods=["POST"]),
        Route("/jobs/{job_id:str}/recover", recover_job, methods=["POST"]),
        Route("/jobs/{job_id:str}/cancel", cancel, methods=["POST"]),
        Route("/queue/{action:str}", queue, methods=["POST"]),
        Route("/projects/{pid:str}/control", control_page),
        Route("/projects/{pid:str}", project_page),
        Route("/projects/{pid:str}/control/action", control_cycle_action, methods=["POST"]),
        Route("/jobs/{job_id:str}/control-reconcile", reconcile_control, methods=["POST"]),
        Mount("/static", StaticFiles(directory=str(HERE / "static")), name="static"),
    ]
    return Starlette(routes=routes, middleware=[Middleware(Guard, cfg=cfg, access=access)])
