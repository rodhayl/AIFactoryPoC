"""Classify retained ACP evidence before continuing an already approved goal."""
import hashlib
import json
import time

from .goals import retained_causes, digest, enc, path
from .goal_git import git, identity


REPORT_ONLY = ("El turno terminó pero el informe final no era válido. Antes de repetir ningún cambio, "
               "comprueba qué se hizo ya en tu rama. Si existe el archivo/commit autorizado, "
               "no lo rehagas: devuelve su SHA completo y un único informe JSON con "
               "outcome, summary y una entrada {id,met,evidence} por criterio. Si la entrega es un texto, incluye su contenido en summary. "
               "Si no se pudo realizar, indica la causa real y el paso pendiente.")
TECHNICAL = ("El turno devolvió un fallo técnico confirmado. Comprueba primero los efectos "
             "ya realizados, conserva los válidos y resuelve únicamente la causa y el trabajo "
             "pendiente dentro del alcance aprobado; no repitas cambios ya efectuados.")
PERMISSION = ("Antigravity solicitó un permiso que el puente no concedió. No se reenvía la acción. "
              "Consulta el intento original y resuelve la autorización pendiente antes de continuar.")
INTERRUPTED = ("La sesión no terminó normalmente. Comprueba el estado del intento original "
               "antes de reenviar: una desconexión no prueba que no haya efectos.")


MISSING_ATTACHMENT = ("Falta evidencia de ejecución independiente. Este destino sólo adjunta el informe del agente. "
                      "Consulta los criterios pendientes y las pruebas conservadas en esta tarjeta.")


def diagnosis(db, q, item):
    """None unless a genuine local ACP terminal receipt matches the job and objective's session."""
    if item.get('note') == MISSING_ATTACHMENT:
        return 'missing_attachment'
    if not item.get('job') or not q.get('session'):
        return None
    job=db.job(item['job'])
    if not job or job['status'] not in ('failed','succeeded'):
        return None
    try:
        t=json.loads(job['target_json'])
        if t.get('mode')!='goal_acp' or t.get('goal')!=q['id']:
            return None
        e=json.loads(job['result_json'])['native_evidence']
        raw=e['content']; value=json.loads(raw)
        if not (e['id']=='acp:'+job['id'] and e['sha256']==hashlib.sha256(raw.encode()).hexdigest()
                and value['source']=='acp_agent_report' and value['backend']=='antigravity'
                and value['dispatch_id']==job['id'] and value['session_id']==q['session']):
            return None
        if value.get('permission_blocked') is True:
            return 'permission'
        if value.get('stop_reason')!='end_turn':
            return 'interrupted'
        report=value['report']
        if report.get('report_error'):
            return 'report'
        # A declared block is information, not permission to try a different route.
        if report.get('declared_outcome')=='blocked':
            return 'blocked'
        return 'technical' if job['status']=='failed' else 'criteria'
    except (KeyError,TypeError,ValueError,AttributeError):
        return None


def advise(code):
    return {'permission':PERMISSION,'interrupted':INTERRUPTED,'report':REPORT_ONLY,
            'technical':TECHNICAL,'blocked':"El ejecutor declaró un bloqueo. Revisa la causa en "
            "el intento original; no se sustituye una denegación por otro envío."}.get(code,'')


def can_resume(code):
    return code in ('report','technical','criteria')



def evidence_signal(rt,q,item):
    """Observe only authorized paths for this card; hints never satisfy a criterion."""
    a=next((v for v in json.loads(q['plan']) if v['id']==item['name']),None)
    auth=json.loads(q['authority'])
    if not a or not auth.get('work_branch') or auth.get('recovery_sources')=='receipt':
        return None
    paths=sorted({path(c['path']) for c in a['criteria'] if c.get('path')})
    if not paths:
        return None
    repo=rt.repo(q)
    if not repo or identity(repo)[1]!=auth['work_branch']:
        return None
    # Git metadata only: don't read checkout symlinks or execute filters/hooks.
    tree=git(repo,'ls-tree','HEAD','--',*paths)
    working=git(repo,'-c','core.fsmonitor=false','status','--porcelain=v1','--untracked-files=all',
                '--ignore-submodules=all','--',*paths)
    return digest([tree,working])


ACTIONS = {
    'report': 'Corrige sólo el informe de lo observado. No repitas el trabajo ya realizado.',
    'git': 'Reconcilia primero tu rama, los archivos permitidos y el commit/publicación. Indica el SHA real; no inventes ni repitas un efecto.',
    'remaining': 'Contrasta tus resultados con los criterios pendientes y completa únicamente lo que falta en el alcance original.'
}


def supervised_next(rt,q,item,a):
    code=diagnosis(rt.db,q,item)
    if not can_resume(code):
        # For ordinary admissions this path is reached only after assess validated
        # the terminal closure and committed the list of missing criteria.
        if not json.loads(q['authority']).get('ordinary_job') or item['state'] != 'followup':
            return ''
        code = 'criteria'
    opts=['report','remaining']
    sources = json.loads(q['authority']).get('recovery_sources')
    if sources != 'receipt' and any(c['kind'].startswith(('git_','artifact_')) for c in a['criteria']):
        opts.append('git')
    fallback='report' if code=='report' else ('git' if 'git' in opts else 'remaining')
    # The supervisor may choose an approved next step, not commands, identities or permissions.
    try:
        causes = retained_causes(item.get('cause'))
        labels = [c["label"] for c in a["criteria"]]
        pending = set()
        for cause in causes:
            matches = [label for label in labels if cause == label or cause.startswith(label+" — ")]
            if matches:
                pending.add(max(matches, key=len))
        payload = dict(objetivo=q["objective"], criterios=[v for v in labels if v in pending],
                       diagnostico=code, opciones=opts)
        if sources:
            rows = rt.db.rows("SELECT kind,message FROM events WHERE job_id=? AND kind GLOB 'goal_check_[0-9]*' ORDER BY id DESC LIMIT 16",
                              (item["job"],))
            from .goal_checks import historical_observation
            payload["comprobaciones"] = []
            for row in rows:
                index = row["kind"].removeprefix("goal_check_")
                observation = historical_observation(row["message"],item["job"],int(index)) if index.isdecimal() else None
                payload["comprobaciones"].append({"criterio":index,"estado":observation.get("status") if observation else "unknown"})
        if a.get("scenarios"):
            payload["recorridos_pendientes"] = [s for s in a["scenarios"] if any(s in reason for reason in causes)]
        advice=rt.call(rt.reviewer,q,'recovery',payload,
            'goal-recovery:'+q['id']+':'+item['job'])
        selected=advice['next']
        if selected not in opts: selected=fallback
    except Exception:
        selected=fallback
    detail = ""
    if sources == "receipt_git" and selected == "git":
        try:
            signal = evidence_signal(rt,q,item)
        except (ValueError,OSError):
            signal = None
        if signal:
            detail = " AIO observó el estado de las rutas de esta tarjeta; referencia "+signal+"."
    return ACTIONS[selected]+detail

def can_request_review(rt,q,item):
    if diagnosis(rt.db,q,item)!='permission':
        return False
    # Historical turns were cancelled by the old client. Never reinterpret an actual
    # operator denial or an opaque operation as authorization, even if a page is replayed.
    return not rt.db.one("SELECT 1 FROM events WHERE job_id=? AND kind IN "
                         "('acp_permission_denied','acp_permission_opaque')",(item['job'],))


def terminal_retry(rt,q,item,*,operator=False,request_decision=False):
    """Never resend a prompt here. Reconcile an eligible terminal attempt via stable CAS.

    Existing old-style stalls gain a useful recovery instruction once, not a perpetual retry.
    A deliberate retry must name the last job shown to the operator. Journal uncertainty,
    permission denials and explicit model-reported blocks are never unlocked by this helper.
    """
    if json.loads(q['authority']).get('cycle'):
        return False
    limit = json.loads(q['authority']).get('max_followups')
    if limit is not None and item['attempt'] > limit:
        return False
    if q['paused'] or q['state']!='active' or item['state']!='stalled':
        return False
    code=diagnosis(rt.db,q,item)
    ask=operator and request_decision and can_request_review(rt,q,item)
    if not can_resume(code) and not ask:
        message=advise(code)
        if message and item['note']!=message:
            rt.db.conn().execute("UPDATE goal_items SET note=? WHERE goal=? AND name=? AND state='stalled' AND job=?",
                                 (message,q['id'],item['name'],item['job']))
        return False
    one=json.loads(q['authority']).get('one_attempt')
    causes=retained_causes(item.get('cause'))
    help_text=("Comprueba el estado de la tarea sin repetir lo ya hecho. Si hace falta una herramienta, "
               "solicita su opción nativa de una sola vez y espera la decisión de la persona. "
               "La cancelación anterior no dio permiso." if ask else advise(code))
    if not operator and one:
        return False
    if not operator and (not help_text or help_text in causes):
        key=("recover",q['id'],item['job'])
        now=time.monotonic()
        if now<rt.due.get(key,0):
            return False
        rt.due[key]=now+30
        signal=evidence_signal(rt,q,item)
        if not signal:
            return False
        evidence=json.loads(item.get('result') or '{}')
        previous=evidence.get('_observacion_recuperacion')
        if previous==signal:
            return False
        evidence['_observacion_recuperacion']=signal
        rt.db.conn().execute("UPDATE goal_items SET result=? WHERE goal=? AND name=? AND state='stalled' AND job=?",
                             (enc(evidence),q['id'],item['name'],item['job']))
        if previous is None:
            return False  # establish baseline before claiming any change
        observed="Han cambiado los archivos autorizados de esta tarea; reconcilia antes de realizar otros cambios."
        if observed not in causes: causes.append(observed)
    if help_text and help_text not in causes:
        causes.append(help_text)
    with rt.db.tx() as c:
        n=c.execute("UPDATE goal_items SET state='followup',cause=?,note=? WHERE goal=? AND name=? "
                    "AND state='stalled' AND job=?",(json.dumps(causes,ensure_ascii=False,separators=(',',':')),
                    'Retomando el mismo encargo desde su recibo: se conserva el trabajo anterior.',
                    q['id'],item['name'],item['job'])).rowcount
        if n and operator:
            rt.db.event(item['job'], 'supervision_manual_continuation', 'El operador solicitó la continuación.', c)
    return bool(n)
