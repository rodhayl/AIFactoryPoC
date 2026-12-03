"""Read-only routes mounted inside the existing identity/CSRF guard."""
from urllib.parse import urlencode

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

from . import operational_diagnostics as diagnostics
from . import workspace_scope


def routes(db, cfg, render, clock, scheduler=None, *, remotes=None):
    def selection(request, keys):
        if any(len(request.query_params.getlist(k)) > 1 for k in keys):
            raise ValueError('duplicate filter')
        return request.query_params

    def integer(value):
        if not value or len(value) > 19 or not value.isascii() or not value.isdigit():
            raise ValueError('invalid number')
        return int(value)

    async def index(request):
        try:
            q = selection(request, ('project', 'page'))
            project = q.get('project', '')
            machines = await run_in_threadpool(remotes.list_machines) if remotes is not None else []
            scope = workspace_scope.catalog(cfg, machines)
            if project and project not in {p['id'] for p in scope['scope_projects']}:
                raise ValueError('unknown project')
            data = await run_in_threadpool(diagnostics.overview, db, project=project,
                                          page=integer(q.get('page', '1')), at=clock())
        except ValueError:
            return PlainTextResponse('Filtros de diagnóstico no válidos', status_code=400)
        def page_url(page):
            return '/operation?' + urlencode({'project': project, 'page': page})
        # This is process-local scheduler evidence, not a remote service probe.
        service = {'scheduler_running': bool(scheduler and scheduler.running),
                   'last_tick': diagnostics.timestamp(scheduler.last_tick) if scheduler else None,
                   'scheduler_error': bool(scheduler and scheduler.last_error)}
        return render(request, 'diagnostics.html', diagnostics=data, trace=None, service=service, **scope,
                      previous_url=page_url(data['page'] - 1) if data['page'] > 1 else None,
                      next_url=page_url(data['page'] + 1) if data['has_more'] else None,
                      duration=diagnostics.duration)

    async def detail(request):
        try:
            q = selection(request, ('before',))
            data = await run_in_threadpool(diagnostics.trace, db, request.path_params['job_id'],
                                          before=integer(q['before']) if 'before' in q else None, at=clock())
        except ValueError:
            return PlainTextResponse('Cursor de diagnóstico no válido', status_code=400)
        if data is None:
            return PlainTextResponse('No existe', status_code=404)
        if request.url.path.startswith('/api/'):
            return JSONResponse(data)
        return render(request, 'diagnostics.html', diagnostics=None, trace=data, duration=diagnostics.duration)

    return [Route('/operation', index), Route('/diagnostics', index), Route('/diagnostics/jobs/{job_id:str}', detail),
            Route('/api/diagnostics/jobs/{job_id:str}', detail)]
