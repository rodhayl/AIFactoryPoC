"""Publish scheduled instructions to the existing Git CONTROL, never execute them.

One immutable assignment per job, one append to CONTROL, normal fast-forward push.
The existing reader/bridge/owner is solely responsible for receipt and execution.
No checkout, accept, finish, CLI queue, agent launch, or reader-state writes.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, asdict


class DeliveryError(ValueError):
    """Safe diagnostic, without raw Git output or remote credentials."""


@dataclass(frozen=True)
class ControlDelivery:
    remote: str
    remote_url: str
    branch: str
    control_path: str
    assignments_dir: str
    enabled: bool = False

    def target(self):
        body = json.dumps(asdict(self), sort_keys=True, separators=(',', ':')).encode()
        return {'mode': 'control', 'channel_sha256': hashlib.sha256(body).hexdigest()}


def repository_path(value):
    return (isinstance(value, str) and bool(value) and not value.startswith('-')
            and '\\' not in value and all(ord(c) >= 32 for c in value)
            and not PurePosixPath(value).is_absolute()
            and all(p not in ('', '.', '..', '.git') for p in value.split('/')))


def parse_config(raw):
    if not isinstance(raw, dict) or set(raw) - set(ControlDelivery.__dataclass_fields__):
        raise DeliveryError('Canal CONTROL: configuración desconocida')
    if type(raw.get('enabled', False)) is not bool:
        raise DeliveryError('Canal CONTROL: enabled debe ser booleano')
    for k in ('remote', 'remote_url', 'branch', 'control_path', 'assignments_dir'):
        if not isinstance(raw.get(k), str) or not raw[k]:
            raise DeliveryError(f'Canal CONTROL: falta {k}')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]*', raw['remote']):
        raise DeliveryError('Canal CONTROL: remote no válido')
    branch = raw['branch']
    if (branch in ('main', 'master', 'HEAD') or not repository_path(branch)
            or any(x in branch for x in ('..', '@{', ':', '~', '^', '?', '*', '[', ' '))
            or branch.endswith(('/', '.', '.lock'))):
        raise DeliveryError('Canal CONTROL: rama no válida o protegida')
    for k in ('control_path', 'assignments_dir'):
        if not repository_path(raw[k]):
            raise DeliveryError(f'Canal CONTROL: {k} no es una ruta de repositorio válida')
    url = raw['remote_url']
    # URL is an identity, not a place to install or store new credentials.
    if '\n' in url or '\r' in url or (url.startswith(('http://', 'https://')) and '@' in url):
        raise DeliveryError('Canal CONTROL: URL no válida o contiene credenciales')
    if not (url.startswith(('https://', 'ssh://', '/')) or re.fullmatch(r'[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+:[A-Za-z0-9_./-]+', url)):
        raise DeliveryError('Canal CONTROL: transporte no admitido; usa el remoto HTTPS/SSH existente')
    return ControlDelivery(**raw)


class GitPublisher:
    def __init__(self, project, *, runner=subprocess.run):
        self.project = project
        self.cfg = project.control_delivery
        self.runner = runner
        self.env = {k:v for k,v in os.environ.items() if not k.startswith('GIT_')}
        self.env.update(GIT_TERMINAL_PROMPT='0', GIT_NO_REPLACE_OBJECTS='1')
        self.ref = 'refs/heads/' + self.cfg.branch

    def git(self, *args, data=None, env=None, ok=(0,)):
        if args[0] in ('fetch', 'ls-remote', 'push'):
            rewrites = self.git('config', '--get-regexp', r'^url\..*\.(insteadof|pushinsteadof)$', ok=(0,1))
            if rewrites.strip():
                raise DeliveryError('Hay reescrituras de URL Git; concilia un canal directo antes de publicar')
        try:
            p = self.runner(['git', '--literal-pathspecs', '-c', 'http.followRedirects=false', '-C', str(self.project.path), *args], input=data,
                            capture_output=True, env=env or self.env, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            raise DeliveryError('Git no respondió; concilia el intento conservado antes de repetir') from None
        if p.returncode not in ok:
            raise DeliveryError('Git rechazó la operación; revisa el remoto, la rama y los cambios concurrentes')
        return p.stdout

    def verify(self):
        if not self.cfg.enabled:
            raise DeliveryError('Publicación CONTROL desactivada; falta configurar y autorizar el canal')
        for flags in (('--all',), ('--push', '--all')):
            urls = self.git('remote', 'get-url', *flags, self.cfg.remote).decode().splitlines()
            if urls != [self.cfg.remote_url]:
                raise DeliveryError('El remoto no coincide con el canal CONTROL fijado')
        # Do not bypass mandatory local controls or run arbitrary checkout hooks.
        hook_path = self.git('rev-parse', '--git-path', 'hooks/pre-push').decode().strip()
        hook = Path(hook_path)
        if not hook.is_absolute():
            hook = self.project.path / hook
        if hook.exists() and os.access(hook, os.X_OK):
            raise DeliveryError('Existe un hook pre-push ejecutable: revisa su integración antes de automatizar CONTROL')
        if self.git('config', '--get-all', 'push.pushOption', ok=(0,1)).strip():
            raise DeliveryError('Hay opciones push del repositorio sin conciliar; no se publica CONTROL')
        remote_head = self.git('ls-remote', '--symref', self.cfg.remote_url, 'HEAD').decode()
        if f'ref: {self.ref}\tHEAD' in remote_head:
            raise DeliveryError('El canal no puede publicar en la rama predeterminada')

    def tip(self):
        self.git('fetch', '--no-tags', '--no-write-fetch-head', '--no-recurse-submodules',
                 self.cfg.remote_url, self.ref)
        raw = self.git('ls-remote', '--refs', self.cfg.remote_url, self.ref).decode().splitlines()
        if len(raw) != 1 or raw[0].split('\t')[1:] != [self.ref]:
            raise DeliveryError('La rama CONTROL no existe o no tiene identidad única')
        sha = raw[0].split('\t')[0]
        if not re.fullmatch('[0-9a-f]{40}|[0-9a-f]{64}', sha):
            raise DeliveryError('Git devolvió una identidad inválida')
        # The branch may advance between fetch and ls-remote. Fail safely if this
        # exact snapshot is unavailable; never build from a different tip.
        self.git('cat-file', '-e', sha + '^{commit}')
        return sha

    def blob(self, commit, path, *, optional=False):
        entry = self.git('ls-tree', '-z', commit, '--', path)
        if not entry:
            if optional:
                return None
            raise DeliveryError('Falta el CONTROL canónico en la rama configurada')
        parts = entry.split(b'\x00')
        if len(parts) != 2 or parts[-1] or parts[0].split(b'\t', 1)[1] != path.encode():
            raise DeliveryError('Ruta CONTROL no es un archivo único')
        meta = parts[0].split(b'\t', 1)[0].split()
        if meta[:2] != [b'100644', b'blob']:
            raise DeliveryError('CONTROL y encargos deben ser archivos normales, no enlaces ni ejecutables')
        body = self.git('cat-file', 'blob', meta[2].decode())
        if len(body) > 5_000_000:
            raise DeliveryError('CONTROL supera el presupuesto de publicación')
        return body

    def build(self, parent, assignment_path, assignment, control):
        with tempfile.TemporaryDirectory(prefix='orq-control-index-') as directory:
            env = dict(self.env, GIT_INDEX_FILE=str(Path(directory) / 'index'),
                       GIT_AUTHOR_NAME='AIOrchestrator', GIT_AUTHOR_EMAIL='aiorchestrator@localhost',
                       GIT_COMMITTER_NAME='AIOrchestrator', GIT_COMMITTER_EMAIL='aiorchestrator@localhost')
            self.git('read-tree', parent, env=env)
            for path, body in ((assignment_path, assignment), (self.cfg.control_path, control)):
                blob = self.git('hash-object', '-w', '--stdin', data=body).decode().strip()
                self.git('update-index', '--add', '--cacheinfo', '100644', blob, path, env=env)
            tree = self.git('write-tree', env=env).decode().strip()
            commit = self.git('commit-tree', tree, '-p', parent, data=b'Add scheduled CONTROL assignment [skip ci]\n', env=env).decode().strip()
        return commit

    def publish(self, commit):
        parent = self.git('rev-parse', commit + '^').decode().strip()
        if self.tip() != parent:
            raise DeliveryError('La rama avanzó desde la preparación; no se sustituye el trabajo ajeno')
        # Normal FF push, never +ref/--force/force-with-lease. A concurrent writer
        # advancing the parent causes rejection, preserving its work.
        self.git('push', '--porcelain', '--no-follow-tags', '--recurse-submodules=no', self.cfg.remote_url, commit + ':' + self.ref)

    def contains(self, commit, tip):
        return self._ancestor(commit, tip)

    def _ancestor(self, commit, tip):
        # Return code matters here (both successful and rejected probes are silent).
        try:
            p = self.runner(['git', '-C', str(self.project.path), 'merge-base', '--is-ancestor', commit, tip],
                            capture_output=True, env=self.env, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            raise DeliveryError('No se pudo conciliar la publicación CONTROL') from None
        if p.returncode not in (0, 1):
            raise DeliveryError('No se pudo conciliar la publicación CONTROL')
        return p.returncode == 0


def assignment(job, objective=None, job_result_binding=None):
    data = {'schema': 'aiorchestrator-control-assignment/1', 'job_id': job['id'],
            'task_id': job['task_id'], 'task_revision': job['task_revision'],
            'occurrence_id': job['occurrence_id'], 'project_id': job['project_id'],
            'title': job['title'], 'objective': objective if objective is not None else job['title'],
            'instructions': job['instructions'],
            'criteria': json.loads(job['criteria_json'])}
    if job_result_binding is not None:
        from .control_job_protocol import ASSIGNMENT_SCHEMA, validate_binding
        validate_binding(job_result_binding)
        data.update(schema=ASSIGNMENT_SCHEMA, job_result_binding=job_result_binding)
    return (json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode()


def deliver(db, project, jid, *, publisher_factory=GitPublisher, reconcile=False, followup_binding=None, job_result_binding=None):
    """At-most-one push attempt; a replay only verifies its retained commit.

    Push exit 0 isn't enough: remote ancestry and both payloads are verified.
    Publication is NOT receipt, acceptance, execution, or completion of CONTROL.
    """
    from .db import now
    job = db.job(jid)
    if reconcile and job['status'] != 'control_uncertain':
        return
    if job['status'] in ('control_published', 'control_blocked', 'failed', 'cancelled') or (job['status'] == 'control_uncertain' and not reconcile):
        return
    intent = db.intent(jid, 'send_prompt')
    detail = intent['detail']
    cfg = project.control_delivery
    attempted = intent['state'] in ('in_flight', 'done', 'uncertain')

    def owns_transition(c):
        current = c.execute('SELECT status FROM jobs WHERE id=?', (jid,)).fetchone()
        retained = c.execute("SELECT state,detail_json FROM intents WHERE job_id=? AND kind='send_prompt'", (jid,)).fetchone()
        if current['status'] in ('control_published', 'cancelled'):
            return False
        if not attempted:
            return retained['state'] == 'planned' and current['status'] not in ('control_uncertain',)
        saved = json.loads(retained['detail_json'])
        return (retained['state'] in ('in_flight','uncertain') and
                saved.get('attempt_id') == detail.get('attempt_id') and saved.get('commit') == detail.get('commit'))

    try:
        target = json.loads(job['target_json'])
        if not cfg or target != cfg.target():
            raise DeliveryError('Canal CONTROL ausente o cambiado: vuelve a revisar la programación antes de publicar')
        pub = publisher_factory(project)
        pub.verify()
        revision = db.task_revision(job['task_id'], job['task_revision'])
        if revision is None:
            raise DeliveryError('No se conserva la revisión de tarea; no se reconstruye ni publica otro encargo')
        # Recovery always uses the contract retained BEFORE its first effect,
        # never a new configuration passed by the current runner.
        if attempted:
            job_result_binding = detail.get('job_result_binding')
        from .control_job_protocol import ProtocolError
        try:
            body = assignment(job, revision['objective'], job_result_binding)
        except (ProtocolError, TypeError, KeyError):
            raise DeliveryError('El contrato nativo retenido no es válido; conserva el intento y concilia sin publicar otro encargo') from None
        path = cfg.assignments_dir + '/' + jid + '.json'
        digest = hashlib.sha256(body).hexdigest()
        marker = f'<!-- AIORCHESTRATOR {jid} sha256={digest} -->'
        tip = pub.tip()
        if reconcile and not attempted:
            raise DeliveryError('No hay intento incierto conciliable; no se publica')
        if attempted:
            commit = detail.get('commit')
            if not isinstance(commit, str) or not re.fullmatch('[0-9a-f]{40}|[0-9a-f]{64}', commit) or not pub.contains(commit, tip):
                raise DeliveryError('Intento CONTROL previo sin publicación confirmada; no se reintenta automáticamente')
        else:
            if job['cancel_requested']:
                with db.tx() as c:
                    if not owns_transition(c):
                        return
                    db.update_job(jid, c, status='cancelled', finished_at=now(), status_detail='Cancelado antes de publicar CONTROL')
                    db.release(jid, c)
                return
            existing = pub.blob(tip, path, optional=True)
            control = pub.blob(tip, cfg.control_path)
            if existing is not None or marker.encode() in control:
                raise DeliveryError('Ya existe una identidad de encargo CONTROL sin intento local conciliado')
            try:
                control.decode('utf-8')
            except UnicodeDecodeError:
                raise DeliveryError('CONTROL no es texto UTF-8; no se modifica') from None
            # Full instruction lives in an immutable file; CONTROL is the canonical
            # entrypoint and explicitly instructs its current owner to read it.
            addition = (f'\n\n{marker}\n## Encargo programado {jid}\n\n'
                        f'Lee el encargo completo en `{path}` de este commit (SHA256 {digest}).\n'
                        'Conserva el propietario y las aceptaciones pendientes. Concilia los efectos anteriores '
                        'sin aceptar ni finalizar CONTROL sólo por este encargo independiente. Cada job_id/occurrence_id identifica una ocurrencia; '
                        'no repitas esa misma ocurrencia si ya fue atendida. '
                        'Este encargo no amplía permisos, no sustituye pausas vigentes ni autoriza un segundo ejecutor.\n'
                        'La publicación no acredita recepción, ejecución ni finalización.\n').encode()
            if job_result_binding is not None:
                addition += (f"El encargo incluye un contrato nativo por job y retorno en `{job_result_binding['result_path']}` "
                             f"de la rama `{job_result_binding['return_branch']}`. Conserva ese contrato y el commit exacto "
                             "de esta publicación. Sólo tras terminar realmente este job, su propietario puede ligar "
                             "evidencia existente mediante el productor control_job_protocol.py; no uses finish "
                             "--whole-assignment-completed para cerrar el job ni cambies el CONTROL global. "
                             "Un recibo íntegro es una declaración, no aceptación ni verificación de criterios.\n").encode()
            commit = pub.build(tip, path, body, control + addition)
            detail = {'attempt_id':uuid.uuid4().hex, 'commit':commit, 'parent':tip, 'assignment_path':path, 'assignment_sha256':digest,
                      'control_sha256':hashlib.sha256(control + addition).hexdigest(),
                      'publication':'attempted', 'receipt':'UNVERIFIED', 'execution':'UNVERIFIED',
                      'followup_binding':followup_binding, 'job_result_binding':job_result_binding}
            # Last local cancellation check and effect intent are one transaction.
            with db.tx() as c:
                latest = c.execute('SELECT status,cancel_requested FROM jobs WHERE id=?', (jid,)).fetchone()
                send = c.execute("SELECT state FROM intents WHERE job_id=? AND kind='send_prompt'", (jid,)).fetchone()
                if latest['status'] in ('cancelled','control_published','control_uncertain','control_blocked') or send['state'] != 'planned':
                    return  # Another runner owns/finished the effect; never start a second push.
                if latest['cancel_requested']:
                    db.update_job(jid, c, status='cancelled', finished_at=now(), status_detail='Cancelado antes de publicar CONTROL')
                    db.release(jid, c)
                    return
                if db.defer_unaccepted_dependencies(jid, c):
                    return
                db.set_intent(jid, 'send_prompt', 'in_flight', detail, c)
                db.update_job(jid, c, status='sending', attempts=job['attempts']+1,
                              status_detail='Publicando el encargo en CONTROL; no se envía a Herdr')
            attempted = True
            pub.publish(commit)
            tip = pub.tip()
            if not pub.contains(commit, tip):
                raise DeliveryError('El remoto no confirma el commit CONTROL publicado')
        if (pub.blob(tip, path) != body or marker.encode() not in pub.blob(tip, cfg.control_path)
                or hashlib.sha256(pub.blob(commit, cfg.control_path)).hexdigest() != detail['control_sha256']):
            raise DeliveryError('La publicación no conserva la instrucción y referencia esperadas')
        detail.update(publication='verified', observed_tip=tip)
        with db.tx() as c:
            if not owns_transition(c):
                return
            db.set_intent(jid, 'ensure_agent', 'not_applicable', {'reason':'Existing CONTROL owner only'}, c)
            db.set_intent(jid, 'send_prompt', 'done', detail, c)
            db.update_job(jid, c, status='control_published', sent_at=now(), finished_at=now(),
                          status_detail='Publicado en CONTROL; recepción y ejecución no verificadas')
            db.release(jid, c)
            db.event(jid, 'control_published', 'Commit verificado en el canal Git. No acredita recepción ni ejecución.', c)
    except DeliveryError as e:
        with db.tx() as c:
            if not owns_transition(c):
                return
            state = 'control_uncertain' if attempted else 'control_blocked'
            db.set_intent(jid, 'send_prompt', 'uncertain' if attempted else 'planned', detail, c)
            db.update_job(jid, c, status=state, finished_at=now(), status_detail=str(e))
            db.release(jid, c)
            # No recurring publication storm when a channel is blocked. Existing
            # uncertain project jobs also fence reserve_next until reconciled.
            schedules = c.execute("SELECT id FROM schedules WHERE task_id IN (SELECT id FROM tasks WHERE project_id=?) AND state='active'", (job['project_id'],)).fetchall()
            for schedule in schedules:
                c.execute("UPDATE schedules SET state='paused', updated_at=? WHERE id=?", (now(), schedule['id']))
                db.event(None, 'control_paused', 'Canal CONTROL bloqueado; conciliar antes de reanudar', c, schedule_id=schedule['id'])
            db.event(jid, state, str(e) + '; programaciones del proyecto pausadas, sin reintento automático', c)
