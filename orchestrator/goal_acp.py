"""Explicit local first-use ACP on the existing goal queue and executor journal."""
import hashlib
import json
import os
from pathlib import Path
import pwd
import shlex
import sqlite3
import stat
import threading
import time

from .acp_backends import LAUNCHERS
from .acp_executor import AcpError, AcpExecutor, launcher_path
from .goal_git import identity
from .goals import GoalError, enc, need
from .remote_bridge import Journal


def validate_profile(cfg, project_root):
    path = Path(cfg.goal_new_checkout)
    launcher = Path(cfg.acp)
    home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    need(cfg.goal_new_checkout and cfg.goal_new_branch and cfg.acp and not cfg.thread_id
         and not cfg.enabled and not cfg.dispatch_enabled and not cfg.handoff_confirmed
         and launcher == home / '.local/bin' / cfg.agent_id
         and LAUNCHERS.get(launcher.name) == 'antigravity'
         and path.is_absolute() and path.resolve() == path and path != Path(project_root).resolve()
         and Path(cfg.project_path) not in (path, *path.parents)
         and path not in Path(cfg.project_path).parents and identity(path)[1] == cfg.goal_new_branch,
         'Primer uso requiere alias Antigravity sin vínculo y rama de demostración aislada.')
    return path


def trust_step(cfg):
    return ('En Linux, abre únicamente la revisión de confianza del checkout con: cd '
            + shlex.quote(cfg.goal_new_checkout) + ' && ' + shlex.quote(cfg.acp)
            + '. Si el operador reconoce la carpeta, puede confirmar el aviso de confianza de esa carpeta. '
              'Cierra la CLI sin enviar un mensaje y deja que AIO vuelva a comprobar la ruta.')


def trusted(cfg):
    # The installed agy aliases start the provider with their private profile HOME.
    # Consult the provider's saved directory decision only; never modify its settings.
    home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    settings = home / ('.' + cfg.agent_id + '_home') / '.gemini/antigravity-cli/settings.json'
    try:
        fd = os.open(settings, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as data:
            info = os.fstat(data.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o022 or info.st_size > 1024 * 1024):
                return False
            recorded = json.load(data).get('trustedWorkspaces')
        return isinstance(recorded, list) and cfg.goal_new_checkout in recorded
    except (OSError, ValueError, TypeError, AttributeError):
        return False


class GoalAcp:
    def __init__(self, runtime):
        self.rt, self.db = runtime, runtime.db
        self.profiles = {c.machine_id: c for c in getattr(runtime.cfg, 'local_project_bridges', ())
                         if c.goal_new_checkout}
        from .goal_permissions import GoalPermissions
        self.permissions=GoalPermissions(self.db)
        self.executors = {}
        self.lock = threading.Lock()

    def config_for(self, q):
        cfg = self.profiles.get(q['machine'])
        scope = json.loads(q['authority'])
        need(cfg and (cfg.project_id, cfg.agent_id, cfg.goal_new_checkout, cfg.acp) ==
             (q['project'], q['agent'], scope.get('new_checkout'), scope.get('new_launcher'))
             and cfg.goal_new_branch == scope.get('work_branch'),
             'El alias o checkout de la conversación nueva cambió.')
        validate_profile(cfg, Path(__file__).resolve().parents[1])
        launcher_path(cfg.acp, verify=True)
        return cfg

    def blocked(self, q):
        cfg = self.config_for(q)
        return '' if trusted(cfg) else trust_step(cfg)

    def executor(self, cfg):
        # Reuse the designated local bridge journal location; no second dispatcher.
        with self.lock:
            if cfg.machine_id not in self.executors:
                directory = self.rt.cfg.data_dir / 'local-project-bridges' / cfg.machine_id
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                info = directory.lstat()
                need(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
                     and not info.st_mode & 0o077, 'Diario ACP del objetivo no privado.')
                path = directory / 'journal.sqlite'
                try:
                    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                    os.close(fd)
                except FileExistsError:
                    info = path.lstat()
                    need(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                         and info.st_nlink == 1 and not info.st_mode & 0o077, 'Diario ACP no verificable.')
                from .acp_executor import managed_connection
                self.executors[cfg.machine_id] = AcpExecutor(Journal(path, cfg.machine_id,
                    self.rt.remotes.authority_id),connect=managed_connection(self.db))
            return self.executors[cfg.machine_id]

    def context(self, job):
        target = json.loads(job['target_json'])
        correspondence = self.db.one('SELECT goal FROM goal_attempts WHERE job=?', (job['id'],))
        need(correspondence and correspondence['goal'] == target.get('goal'), 'Falta la intención del objetivo.')
        q = self.rt.goals.get(correspondence['goal'])
        cfg = self.config_for(q)
        need((job['project_id'], job['agent_id'], target.get('machine')) ==
             (q['project'], q['agent'], cfg.machine_id)
             and target.get('session') in ('', q['session']), 'Identidad del encargo ACP modificada.')
        return q, cfg, target

    def dispatch(self, jid):
        job = self.db.job(jid)
        q, cfg, target = self.context(job)
        with self.db.tx() as tx:
            if self.db.intent(jid, 'send_prompt')['state'] != 'planned':
                return
            job = self.db.job(jid)
            q = self.rt.goals.get(q['id'])
            if job['cancel_requested']:
                return
            held = {r['resource'] for r in tx.execute(
                'SELECT resource FROM reservations WHERE job_id=?', (jid,))}
            shared_root = 'project:' + q['project']
            scoped = getattr(self.db, 'lane_resources', lambda _job: None)(job)
            need(q['state'] == 'active' and not q['paused']
                 and 'goal-acp:' + cfg.machine_id in held
                 and (shared_root in held or (scoped and set(scoped) <= held)),
                 'Falta la reserva vigente del objetivo o de su espacio aislado.')
            if not trusted(cfg):
                self.db.update_job(jid, tx, status='queued', status_detail=trust_step(cfg))
                self.db.release(jid, tx)
                return
            self.db.set_intent(jid, 'send_prompt', 'in_flight', {'goal':q['id'], 'command':jid}, tx)
            self.db.update_job(jid, tx, status='sending', sent_at=time.time(), attempts=1)

        def guard():
            if not trusted(self.config_for(q)):
                raise AcpError(trust_step(cfg), 'acp_setup_blocked')

        options = {}
        if not target['session']:
            known = {c.thread_id for c in getattr(self.rt.cfg, 'local_project_bridges', ()) if c.thread_id}
            known.update(x['session'] for x in self.db.rows("SELECT session FROM goals WHERE session<>''"))
            options = {'new_guard': guard, 'excluded_sessions': known}
        from .ticket_preparation import freeze_ready_acp_note
        sending = self.db.job(jid)
        self.executor(cfg).dispatch(cfg.acp, target['session'], cfg.goal_new_checkout,
                                    {'command_id':jid,'payload':{'instructions':job['instructions'],
                                                                'criteria':json.loads(job['criteria_json'])}},
                                    ready_auxiliary=(lambda: freeze_ready_acp_note(self.db, sending, jid))
                                    if self.rt.cfg.prepare_tickets else None,
                                    permission_handler=lambda sid,params,until,connected: self.permissions.ask(
                                        q['id'], jid, cfg, sid, params, until, connected), **options)

    def retryable_setup(self, q, item, *, automatic=False):
        """Match a finished setup transport failure to this exact, already bound task."""
        auth = json.loads(q['authority'])
        if (q['paused'] or q['state'] != 'active' or not q['session'] or item['state'] != 'stalled'
                or not auth.get('new_checkout') or (auth.get('max_followups') is not None and
                (not auth.get('autonomy') or item['attempt'] > auth['max_followups'])) or not item['job']):
            return False
        job = self.db.job(item['job'])
        if not job or job['status'] != 'error' or job['task_id'] != item['task']:
            return False
        try:
            saved, cfg, target = self.context(job)
            if saved['id'] != q['id'] or target['session'] != q['session']:
                return False
            intent = self.db.intent(job['id'], 'send_prompt')
            if intent['state'] != 'done' or intent['detail'].get('command') != job['id']:
                return False
            path = self.rt.cfg.data_dir / 'local-project-bridges' / cfg.machine_id / 'journal.sqlite'
            from contextlib import closing
            with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)) as db:
                db.row_factory = sqlite3.Row
                row = db.execute('SELECT * FROM acp_executions WHERE command_id=?',(job['id'],)).fetchone()
            if not row or (row['state'],row['launcher'],row['cwd'],row['session']) != (
                    'PRE_SEND_REJECTED',cfg.acp,cfg.goal_new_checkout,q['session']):
                return False
            diagnostic = json.loads(row['result_json'])
            # Older bridges recorded an unclassified Python exception during the read-only
            # inventory with exactly these fields. The next dispatch verifies the same
            # provider, session and directory again before it is allowed to write.
            inventory_interrupted = diagnostic == {
                'stage': 'session_setup', 'rpc': 'session/list', 'code': 'acp_error',
            }
            if (diagnostic.get('stage') != 'session_setup' or
                    ((automatic or not inventory_interrupted) and diagnostic.get('code') not in ('acp_timeout','acp_eof'))):
                return False
            request = {'command_id':job['id'], 'payload':{'instructions':job['instructions'],
                       'criteria':json.loads(job['criteria_json'])}}
            from .remote_machines import canonical
            expected = canonical([cfg.acp,q['session'],cfg.goal_new_checkout,request])
            return row['fingerprint'] == hashlib.sha256(expected).hexdigest()
        except (OSError, ValueError, KeyError, sqlite3.Error):
            return False

    def auto_setup(self, q, item):
        auth = json.loads(q['authority'])
        if auth.get('verification_version') != 1 or auth.get('one_attempt') or not self.retryable_setup(q,item,automatic=True):
            return False
        count = self.db.one("SELECT count(*) FROM events e JOIN goal_attempts a ON a.job=e.job_id "
                            "WHERE a.goal=? AND a.name=? AND e.kind='goal_setup_recovery'", (q['id'],item['name']))[0]
        job = self.db.job(item['job'])
        if count >= 2:
            return False
        if not job['finished_at'] or time.time() < job['finished_at'] + 15 * (count+1):
            return True
        self.retry_setup(q,item,automatic=True)
        return True

    def retry_setup(self, q, item, *, automatic=False):
        need(self.retryable_setup(q,item,automatic=automatic), 'Falta un fallo de conexión comprobado antes del envío.')
        with self.db.tx() as tx:
            current=self.rt.goals.get(q['id'])
            need(current['state']=='active' and not current['paused'] and current['revision']==q['revision']
                 and current['session']==q['session'], 'El objetivo cambió.')
            changed=tx.execute("UPDATE goal_items SET state='followup',note=? WHERE goal=? AND name=? "
                               "AND job=? AND state='stalled'",
                               (('Reconexión automática de la misma sesión.' if automatic else 'El operador solicitó volver a conectar la misma sesión.'),q['id'],item['name'],item['job']))
            need(changed.rowcount==1, 'El intento ya cambió.')
            self.db.event(item['job'],'goal_setup_recovery' if automatic else 'supervision_manual_continuation',
                          'Reconexión solicitada tras un fallo anterior al prompt.',tx)

    def reconcile(self, q, job):
        _, cfg, target = self.context(job)
        jid = job['id']
        if self.db.intent(jid, 'send_prompt')['state'] == 'planned':
            return None
        executor = self.executor(cfg)
        row = executor._row(jid)
        if not row or row['launcher'] != cfg.acp or row['cwd'] != cfg.goal_new_checkout:
            raise GoalError('Intento ACP sin confirmación; se conserva la reserva y no se reenvía.')
        session = row['session']
        need(not target['session'] or target['session'] == session, 'La sesión ACP retenida cambió.')
        with self.db.tx() as tx:
            if session:
                current = self.rt.goals.get(q['id'])['session']
                need(not current or current == session, 'Sesión de objetivo incompatible.')
                tx.execute("UPDATE goals SET session=? WHERE id=? AND session=''", (session,q['id']))
            if (not session and not target['session'] and not q['session']
                    and row['state'] in ('UNCERTAIN', 'CREATION_UNCONFIRMED_PROMPT_UNSENT')):
                intent = self.db.intent(jid, 'send_prompt')
                expected = {'goal': q['id'], 'command': jid}
                request = {'command_id': jid, 'payload': {'instructions': job['instructions'],
                           'criteria': json.loads(job['criteria_json'])}}
                if (intent['state'] == 'in_flight' and intent['detail'] == expected
                        and executor.reconcile_unsent_creation(cfg.acp, cfg.goal_new_checkout, request)):
                    note = ('El transporte de creación terminó antes de enviar la tarea. '
                            'La conversación pudo crearse sin devolver su ID. Reserva liberada.')
                    self.db.update_job(jid, tx, status='error', finished_at=time.time(), status_detail=note)
                    self.db.set_intent(jid, 'send_prompt', 'done', dict(expected, prompt_sent=False,
                                       session_creation='unknown'), tx)
                    self.db.event(jid, 'acp_prompt_unsent', note, tx)
                    self.db.release(jid, tx)
                    return None
            if row['state'] == 'PRE_SEND_REJECTED':
                if job['status'] not in ('failed','error'):
                    diagnostic = json.loads(row['result_json'])
                    detail = ('La conexión para retomar la sesión agotó su plazo antes de enviar el prompt.'
                              if diagnostic.get('stage') == 'session_setup' and diagnostic.get('code') == 'acp_timeout'
                              else 'ACP detuvo la operación antes del primer prompt.')
                    self.db.update_job(jid, tx, status='error', finished_at=time.time(), status_detail=detail)
                    self.db.set_intent(jid,'send_prompt','done',{'command':jid},tx)
                    self.db.release(jid,tx)
                return None
            if row['state'] != 'TERMINAL':
                if row['state'] == 'UNCERTAIN' or jid not in executor.active:
                    saved = json.loads(row['result_json'])
                    if not session and not target['session']:
                        detail = 'Falta confirmar la creación de la conversación. No se ha enviado la instrucción de trabajo.'
                    else:
                        detail = 'Falta confirmar el efecto del intento en la sesión ACP.'
                    reason = {'acp_timeout': 'Plazo de respuesta agotado.', 'acp_frame_limit': 'Respuesta demasiado grande.',
                              'acp_eof': 'El proveedor cerró la conexión.'}.get(saved.get('code'))
                    phase = {'session_new': 'creación', 'prompt_write': 'escritura del prompt',
                             'prompt_result': 'retorno del prompt'}.get(saved.get('stage'))
                    if phase and reason:
                        detail += ' Fase: ' + phase + '. ' + reason
                    if job['status'] != 'uncertain' or (phase and job['status_detail'] != detail):
                        self.db.update_job(jid, tx, status='uncertain', status_detail=detail)
                return None
            result = json.loads(row['result_json'])
            evidence, = result['evidence']
            receipt = json.loads(evidence['content'])
            need(session and result['dispatch_id'] == jid and evidence['id'] == 'acp:' + jid
                 and receipt['source'] == 'acp_agent_report' and receipt['dispatch_id'] == jid
                 and receipt['session_id'] == session and receipt['backend'] == 'antigravity'
                 and hashlib.sha256(evidence['content'].encode()).hexdigest() == evidence['sha256'],
                 'El recibo ACP no coincide con el intento y la sesión.')
            status = result['technical_status']
            need(status in ('succeeded','failed'), 'Falta el resultado terminal ACP.')
            if job['status'] not in ('succeeded','failed'):
                report = receipt['report']
                self.db.update_job(jid, tx, status=status, finished_at=time.time(),
                                   result_json=enc({'ok':status=='succeeded','data':report,
                                                    'native_evidence':evidence,'acceptance':'NOT_REVIEWED'}),
                                   status_detail='Recibo del ejecutor ACP correlacionado; turno libre.')
                self.db.set_intent(jid,'send_prompt','done',{**self.db.intent(jid,'send_prompt')['detail'],
                                                             'command':jid,'session':session,
                                                             'receipt_sha256':evidence['sha256']},tx)
                self.db.release(jid,tx)
            return {'receipt':{'evidence':[evidence]},'receipt_sha256':evidence['sha256']}
