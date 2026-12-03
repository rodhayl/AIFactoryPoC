"""Operator-managed access with an explicit, signed before/after confirmation."""
import secrets

from starlette.concurrency import run_in_threadpool
from starlette.responses import PlainTextResponse, RedirectResponse
from starlette.routing import Route

from .access import AccessError, MAX_FORM_BYTES


def routes(access, render, checked_form):
    async def page(request, *, draft=None, proposal=None, errors=None, status=200):
        current = await run_in_threadpool(access.snapshot)
        return render(request, "access.html", status_code=status, access=current,
                      access_required=access.required, access_history=await run_in_threadpool(access.history),
                      draft=draft or {"logins": "\n".join(current["logins"]), "revision": str(current["revision"]),
                                      "request_key": secrets.token_hex(16)},
                      proposal=proposal, errors=errors or [])

    async def read(request):
        return await page(request)

    async def form(request, confirmation=False):
        length = request.headers.get("content-length", "")
        if (not length.isascii() or not length.isdecimal() or not 0 < int(length) <= MAX_FORM_BYTES
                or request.headers.get("content-type") != "application/x-www-form-urlencoded"):
            raise AccessError("Formulario no válido o demasiado grande.")
        values = await checked_form(request)
        if values is None:
            raise AccessError("Token CSRF no válido; recarga la página.", 403)
        keys = {"csrf", "logins", "revision", "request_key"}
        if confirmation:
            keys |= {"confirmation", "confirm"}
        if (set(values) != keys or len(list(values.multi_items())) != len(keys)
                or not all(isinstance(value, str) for value in values.values())):
            raise AccessError("Formulario no válido. Vuelve a abrir el editor.")
        if confirmation and values["confirm"] != "1":
            raise AccessError("Confirma expresamente la lista mostrada.", 403)
        return dict(values)

    async def preview(request):
        draft = None
        try:
            values = await form(request)
            draft = {k: values[k] for k in ("logins", "revision", "request_key")}
            proposal = await run_in_threadpool(access.preview, request.state.login, **{
                "text": values["logins"], "revision": values["revision"], "key": values["request_key"]})
            if proposal["replay"]:
                return RedirectResponse("/settings/access?notice=saved", status_code=303)
            proposal["confirmation"] = access.confirmation(request.state.login, values["logins"],
                                                           values["revision"], values["request_key"])
            return await page(request, draft=draft, proposal=proposal)
        except AccessError as exc:
            if exc.status in (403, 503):
                return PlainTextResponse(str(exc), status_code=exc.status)
            return await page(request, draft=draft, errors=[str(exc)], status=exc.status)

    async def save(request):
        draft = None
        try:
            values = await form(request, confirmation=True)
            draft = {k: values[k] for k in ("logins", "revision", "request_key")}
            result = await run_in_threadpool(access.save, request.state.login, values["logins"],
                values["revision"], values["request_key"], values["confirmation"])
            return RedirectResponse("/settings/access?notice=" + ("saved" if result["changed"] else "unchanged"), status_code=303)
        except AccessError as exc:
            if exc.status in (403, 503):
                return PlainTextResponse(str(exc), status_code=exc.status)
            return await page(request, draft=draft, errors=[str(exc)], status=exc.status)

    return [Route("/settings/access", read), Route("/settings/access/preview", preview, methods=["POST"]),
            Route("/settings/access/save", save, methods=["POST"])]
