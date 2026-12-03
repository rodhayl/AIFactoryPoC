"""Per-instance preference for AIO-owned Antigravity child processes; no provider configuration is edited."""
import json
from starlette.concurrency import run_in_threadpool
from starlette.responses import PlainTextResponse,RedirectResponse
from starlette.routing import Route

KEY='managed_antigravity_tool_permissions_v1'

def _parse(row):
    if row is not None:
        try:
            v=json.loads(row['value'])
            if type(v['enabled']) is bool and type(v['revision']) is int and v['revision']>0:return v
        except (TypeError,ValueError,KeyError):pass
        raise ValueError('No se pudo verificar la política de herramientas AGY; no se aplicará un permiso más amplio.')
    return {'enabled':False,'revision':0}

def read(db):
    return _parse(db.one('SELECT value FROM settings WHERE key=?',(KEY,)) if db is not None else None)

def enabled(db):
    try:return read(db)['enabled']
    except ValueError:return False

def write(db, actor, value, revision):
    with db.tx() as tx:
        current=_parse(tx.execute('SELECT value FROM settings WHERE key=?',(KEY,)).fetchone())
        if current['revision']!=revision:raise ValueError('Otro operador cambió el ajuste. Recarga antes de decidir.')
        if current['enabled']==value:return
        entry={'enabled':value,'revision':revision+1}
        tx.execute('INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                   (KEY,json.dumps(entry)))
        db.event(None,'managed_agy_policy',actor+' · próximos procesos AGY: '+('sin preguntas' if value else 'con revisión'),tx)

def routes(cfg,db,checked_form):
    async def save(req):
        if req.state.login not in cfg.allowed_logins:
            return PlainTextResponse('Este ajuste requiere un operador configurado en la instancia.',status_code=403)
        form=await checked_form(req)
        if form is None:return PlainTextResponse('Recarga para obtener un formulario válido.',status_code=403)
        if (set(form)!={'enabled','revision','csrf'} or len(form.multi_items())!=3 or
                form.get('enabled') not in ('0','1') or not str(form.get('revision')).isascii() or
                not str(form.get('revision')).isdigit() or len(form.get('revision'))>15):
            return PlainTextResponse('Decisión no válida.',status_code=400)
        try:await run_in_threadpool(write,db,req.state.login,form['enabled']=='1',int(form['revision']))
        except ValueError as e:return PlainTextResponse(str(e),status_code=409)
        return RedirectResponse('/settings/system#agy-tools',status_code=303)
    return [Route('/settings/system/agy-tools',save,methods=['POST'])]
