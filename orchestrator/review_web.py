"""Review UI, isolated from execution actions. All mutations use the existing CSRF guard."""
import json
from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.responses import PlainTextResponse, RedirectResponse
from starlette.routing import Route

from .model_routes import GENERIC_ROUTES
from .execution_view import job_view
from .review_diagnostics import profile_diagnostics
from .review_inbox import inbox, review_summary
from .review_limits import FIELDS, LimitError
from .reviews import (PROVIDERS, ReviewError, Reviewer, ReviewStore, compact, digest,
                      profile_from_fields, snapshot, source_identity, contains_secret, ENV_RE)

GENERIC_LABELS = {"anthropic": "Anthropic", "mistral": "Mistral", "groq": "Groq"}


def routes(cfg, db, render, checked_form, reviewer=None):
    reviewer = reviewer or Reviewer(db, ReviewStore(cfg.data_dir / "reviews.sqlite"),
                                    allow_calls=cfg.review_allow_calls)
    store = reviewer.store

    def error(request, exc, status=400):
        # Server-owned destinations only: never reflect a return URL or Referer.
        jid = request.path_params.get("jid")
        if jid and db.job(jid) is not None:
            return_url, return_label = f"/jobs/{quote(jid, safe='')}/reviews", "Volver a preparar revisión"
        elif request.url.path == "/review-profiles":
            return_url, return_label = "/review-profiles", "Volver a modelos de revisión"
        else:
            return_url, return_label = "/reviews", "Volver a revisiones"
        return render(request, "error.html", status_code=status, errors=[str(exc)],
                      return_url=return_url, return_label=return_label)

    async def review_inbox(request):
        try:
            filters = dict(request.query_params)
            page_number = int(filters.pop("page", "1"))
            view = await run_in_threadpool(lambda: inbox(db, store, filters, page=page_number))
        except (ReviewError, ValueError):
            return error(request, ReviewError("Filtros o página no válidos."))
        return render(request, "review_inbox.html", **view, projects=cfg.projects, providers=PROVIDERS)

    def settings_page(request, profile=None, errors=None, status=200, editing=False):
        profiles = store.profiles()
        selected = next((p for p in profiles if profile and p["id"] == profile.get("id")), None)
        active = [p for p in profiles if not p.get("archived")]
        archived = [p for p in profiles if p.get("archived")]
        simulation = profile.get("provider") == "simulated" if profile else request.query_params.get("tool") == "simulation"
        provider_options = {key: spec for key, spec in PROVIDERS.items() if key != "simulated"}
        choices = dict(provider_options)
        for key, label in GENERIC_LABELS.items():
            route = GENERIC_ROUTES[key]
            choices[key] = {"label": label, "model": key + "/", **route}

        def catalog_entry(key):
            spec = choices[key]
            matching = [p for p in active if p["provider"] == key or
                        (p["provider"] == "litellm" and p["model"].partition("/")[0] == key)]
            return {"id": key, "label": spec["label"], "profiles": matching}

        catalog = []
        catalog_keys = ("jev", "gemini", *(key for key in choices if key not in ("jev", "gemini")))
        for key in catalog_keys:
            if key == "google_decisions":
                continue
            if key == "gemini":
                catalog.append({"label": "Google", "entries": [catalog_entry("gemini"), catalog_entry("google_decisions")]})
            else:
                catalog.append({"label": choices[key]["label"], "entries": [catalog_entry(key)]})
        return render(request, "review_profiles.html", status_code=status,
                      active_models=[p for p in active if p["provider"] != "simulated"],
                      simulations=[p for p in active if p["provider"] == "simulated"],
                      archived=archived, used_profiles=store.used_profiles(),
                      providers=PROVIDERS, provider_options=provider_options, generic_routes=GENERIC_ROUTES,
                      catalog=catalog,
                      profile=profile, editing=editing, simulation=simulation,
                      errors=errors or [], allow_calls=reviewer.allow_calls,
                      managed_key=bool(selected and selected.get("credential_ref")),
                      settings_url="/review-profiles" if request.url.path == "/review-profiles" else "/settings/models",
                      diagnostics={p["id"]: profile_diagnostics(p, reviewer.allow_calls,
                                   credential_source=store.credential_source(p))
                                   for p in active if p["provider"] != "simulated"},
                      last_reviews={p["id"]: store.latest_provider_review(p, include_previous=True)
                                    for p in profiles if p["provider"] != "simulated"})

    async def profiles(request):
        edit = request.query_params.get("edit", "")
        p = store.profile(edit) if edit else None
        if p and p.get("archived"):
            return settings_page(request, errors=["Restaura el perfil archivado antes de editarlo."], status=409)
        choice = request.query_params.get("provider", "")
        if not edit and choice != "simulated":
            if choice in GENERIC_LABELS:
                spec = GENERIC_ROUTES[choice]
                p = {"provider": "litellm", "model": choice + "/", "mode": spec["modes"][0],
                     "api_base": spec["base"], "revision": 0}
            elif choice in PROVIDERS:
                spec = PROVIDERS[choice]
                p = {"provider": choice, "model": spec["model"], "mode": spec["modes"][0],
                     "api_base": spec["base"], "revision": 0}
            if p:
                p.update(timeout_s=30, max_tokens=None if p["mode"]=="completion" and not choice.startswith("local_") and choice!="ollama" else 2000)
                if p["provider"] == "openrouter":
                    p.update(timeout_s=60)
                    if not store.profile("openrouter-plan"):
                        p.update(id="openrouter-plan", label="Planificador OpenRouter")
        return settings_page(request, p, editing=bool(p and edit))

    async def change_profile_state(request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido", status_code=403)
        action = str(form.get("action", ""))
        try:
            if action == "delete" and form.get("confirmed") != "yes":
                raise ReviewError("Confirma la eliminación del perfil.")
            await run_in_threadpool(store.change_profile_state, str(form.get("id", "")),
                                    str(form.get("revision", "")), action)
        except ReviewError as exc:
            return settings_page(request, errors=[str(exc)], status=409)
        return RedirectResponse("/settings/models?notice=" + action, status_code=303)

    async def limits_page(request):
        project = request.query_params.get("project", next(iter(cfg.projects), ""))
        if project not in cfg.projects:
            return error(request, ReviewError("Elige un proyecto configurado."), 404)
        try:
            view = await run_in_threadpool(reviewer.limits.status, project)
        except LimitError as exc:
            return error(request, ReviewError(str(exc)), 409)
        return render(request, "review_limits.html", project=project, projects=cfg.projects,
                      limits=view, fields=FIELDS, saved=request.query_params.get("saved") == "1")

    async def save_limits(request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido", status_code=403)
        project = str(form.get("project", ""))
        if project not in cfg.projects:
            return error(request, ReviewError("Elige un proyecto configurado."), 404)
        try:
            fields = {k: str(v) for k, v in form.items() if k not in ("csrf", "revision", "project")}
            await run_in_threadpool(reviewer.limits.save, project, fields, str(form.get("revision", "")))
        except LimitError as exc:
            try:
                view = await run_in_threadpool(reviewer.limits.status, project)
            except LimitError:
                return error(request, ReviewError(str(exc)), 409)
            draft = {key: str(form.get(key, ""))[:40] if not contains_secret(str(form.get(key, ""))) else "" for key in FIELDS}
            revision = str(form.get("revision", ""))
            draft["revision"] = revision if revision.isdigit() and len(revision) <= 20 else "0"
            return render(request, "review_limits.html", status_code=409, project=project, projects=cfg.projects,
                          limits=view, fields=FIELDS, saved=False, draft=draft, errors=[str(exc)])
        return RedirectResponse("/settings/review-limits?project=" + quote(project, safe="") + "&saved=1", status_code=303)

    async def save_profile(request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido", status_code=403)
        fields = {k: str(v) for k, v in form.items() if k not in ("csrf", "revision", "api_key", "remove_key")}
        api_key = str(form.get("api_key", "")).strip()

        def includes_key(value):
            return bool(api_key and (value.strip() == api_key or len(api_key) >= 8 and api_key in value))

        try:
            if len(form.getlist("api_key")) > 1 or len(form.getlist("remove_key")) > 1:
                raise ReviewError("Usa un solo campo de clave y una sola acción.")
            if any(includes_key(value) for value in fields.values()):
                raise ReviewError("Introduce la clave únicamente en su campo dedicado.")
            p = profile_from_fields(fields)
            await run_in_threadpool(store.save_profile, p, str(form.get("revision", "0")),
                                    api_key=api_key, remove_key=form.get("remove_key") == "yes")
        except ReviewError as exc:
            # Preserve the user's draft, not arbitrary fields or accidentally pasted keys.
            permitted = {"id", "label", "provider", "mode", "model", "api_base", "key_env", "timeout_s", "max_tokens"}
            safe = {k: v[:200] if not contains_secret(v) and not includes_key(v) else "" for k, v in fields.items() if k in permitted}
            if not ENV_RE.fullmatch(safe.get("key_env", "")):
                safe["key_env"] = ""
            revision = str(form.get("revision", "0"))
            safe["revision"] = revision if revision.isdigit() and len(revision) <= 20 else "0"
            return settings_page(request, safe, [str(exc), "Se conservan los campos no sensibles; revisa la referencia de credencial. No se ha guardado ni llamado al proveedor."],
                                 status=400, editing=store.profile(safe.get("id", "")) is not None)
        destination = "/review-profiles" if request.url.path == "/review-profiles" else "/settings/models"
        return RedirectResponse(destination + "?notice=saved", status_code=303)

    async def page(request):
        jid = request.path_params["jid"]
        try:
            s = await run_in_threadpool(lambda: snapshot(db, jid, validate=False))
        except ReviewError as exc:
            return error(request, exc, 404 if db.job(jid) is None else 400)
        identity = await run_in_threadpool(source_identity, db, jid)
        profiles = store.profiles()
        history = store.history(jid)
        for record in history:
            record["current_view"] = review_summary(record, identity, {p["id"]: p for p in profiles})
        return render(request, "reviews.html", snapshot=s, profiles=[p for p in profiles if not p.get("archived")],
                      workflow=await run_in_threadpool(job_view, db, store, db.job(jid)),
                      providers=PROVIDERS, history=history, allow_calls=reviewer.allow_calls)

    async def preview(request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido", status_code=403)
        jid = request.path_params["jid"]
        p = store.profile(str(form.get("profile_id", "")))
        if p is None or p.get("archived"):
            return error(request, ReviewError("Elige un perfil activo."))
        try:
            base = await run_in_threadpool(lambda: snapshot(db, jid, validate=False))
            observations = {str(c["id"]): {"finding": str(form.get(f"finding_{c['id']}", "unknown")),
                                          "note": str(form.get(f"note_{c['id']}", ""))}
                            for c in base["criteria"]}
            scope = {"text": str(form.get("scope_text", "")), "complete": form.get("scope_complete") == "yes"}
            selection = {"summary": str(form.get("source_summary", "")),
                         "evidence": {str(c["id"]): str(form.get(f"source_{c['id']}", "")) for c in base["criteria"]}}
            s = await run_in_threadpool(snapshot, db, jid, observations, scope, selection, profile=p)
        except ReviewError as exc:
            return error(request, exc)
        try:
            limits = ({"policy": {"revision": 0}} if p["provider"] == "simulated" else
                      await run_in_threadpool(reviewer.limits.status, db.job(jid)["project_id"]))
        except LimitError as exc:
            return error(request, ReviewError(str(exc)), 409)
        from .model_questions import STAGES
        from .reviews import opinion_profile
        return render(request, "review_preview.html", review_question=s.get("review_question",STAGES["opinion"][1]) if opinion_profile(p) else None, snapshot=s, profile=p, providers=PROVIDERS,
                      observations=compact(observations), scope=compact(scope), selection=compact(selection), fingerprint=digest(s),
                      allow_calls=reviewer.allow_calls, limits=limits)

    async def evaluate(request):
        form = await checked_form(request)
        if form is None:
            return PlainTextResponse("Token CSRF no válido", status_code=403)
        jid = request.path_params["jid"]
        try:
            encoded = str(form.get("observations", "{}"))
            if len(encoded) > 48_000:
                raise ReviewError("Observaciones demasiado grandes.")
            observations = json.loads(encoded)
            if not isinstance(observations, dict):
                raise ReviewError("Observaciones no válidas.")
            rid = await run_in_threadpool(lambda: reviewer.evaluate(
                jid, str(form.get("profile_id", "")), observations,
                fingerprint=str(form.get("fingerprint", "")), profile_revision=str(form.get("profile_revision", "")),
                by=request.state.login, confirmed=form.get("confirmed") == "yes",
                policy_revision=str(form.get("policy_revision", "")),
                scope=json.loads(str(form.get("scope", "{}"))),
                selection=json.loads(str(form.get("selection", "null")))))
        except ReviewError as exc:
            return error(request, exc, 409)  # local preconditions only; provider errors are sanitized in Reviewer
        except (ValueError, TypeError):
            return error(request, ReviewError("No se ha iniciado una evaluación nueva: revisa el perfil, el permiso de envío y una vista previa vigente."), 409)
        return RedirectResponse(f"/jobs/{jid}/reviews#review-{rid}", status_code=303)

    return [Route("/settings/models", profiles),
            Route("/settings/models/state", change_profile_state, methods=["POST"]),
            Route("/settings/review-limits", limits_page), Route("/settings/review-limits", save_limits, methods=["POST"]),
            Route("/settings/models", save_profile, methods=["POST"]), Route("/reviews", review_inbox), Route("/review-profiles", profiles), Route("/review-profiles", save_profile, methods=["POST"]),
            Route("/jobs/{jid:str}/reviews", page),
            Route("/jobs/{jid:str}/reviews/preview", preview, methods=["POST"]),
            Route("/jobs/{jid:str}/reviews/evaluate", evaluate, methods=["POST"])]
