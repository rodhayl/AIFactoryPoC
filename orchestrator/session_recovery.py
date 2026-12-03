"""Resume the configured Codex thread in Herdr, without sending any prompt.

Native execution remains independent of its optional terminal UI. Durable intent
and the existing owner lock prevent duplicate launches after an ambiguous reply.
"""
from dataclasses import asdict
import fcntl
import hashlib
import json
import re
from contextlib import contextmanager

from .herdr import HerdrError
from .native_executor import NativeExecutionError, NativeTransportError

KEY = re.compile(r'[A-Za-z0-9_-]{16,128}\Z')
MESSAGES = {
    'not_checked': 'Todavía no se ha solicitado recuperar la sesión.',
    'available': 'Sesión disponible en Herdr; no se ha enviado ningún mensaje.',
    'working': 'El hilo sigue trabajando. No se interrumpe ni se abre otra interfaz.',
    'recovering': 'Recuperación registrada; no vuelvas a iniciar la misma sesión.',
    'uncertain': 'Arranque sin resultado confirmado. Se conserva el intento; no se repite.',
    'native_unavailable': 'El canal nativo existente no está disponible. No se crea otro servidor.',
    'identity': 'El panel, directorio o hilo no coincide; no se modifica el ocupante.',
    'blocked': 'Herdr no confirmó la recuperación. Revisa su interfaz; no se responden permisos.',
    'closed': 'Codex cerrado en Herdr. Apertura automática desactivada; el servidor nativo continúa disponible.',
    'closing': 'Cierre registrado; espera su resultado antes de otra acción.',
    'close_uncertain': 'Cierre sin confirmar. No se repite ni se reabre mientras siga pendiente.',
    'configuration': 'El vínculo cambió; conserva el intento y revisa la configuración.',
}


class SessionRecovery:
    def __init__(self, runtime):
        self.runtime = runtime
        self.db = runtime.manager.db
        self.key = 'session_recovery:' + runtime.config.machine_id
        self.fingerprint = hashlib.sha256(json.dumps(asdict(runtime.config), sort_keys=True).encode()).hexdigest()

    def _get(self, key=None):
        row = self.db.one('SELECT value FROM settings WHERE key=?', (key or self.key,))
        if not row:
            return {}
        try:
            value = json.loads(row['value'])
            return value if isinstance(value, dict) else {'fingerprint': 'invalid'}
        except (ValueError, TypeError):
            return {'fingerprint': 'invalid'}

    def _save(self, record, request=None):
        with self.db.tx() as c:
            for key in [self.key] + ([request] if request else []):
                c.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                          (key, json.dumps(record, sort_keys=True)))

    def view(self):
        record = self._get()
        code = record.get('code', 'not_checked')
        if record and record.get('fingerprint') != self.fingerprint:
            code = 'configuration'
        return {'code': code, 'message': MESSAGES.get(code, MESSAGES['configuration']),
                'at': record.get('at'), 'auto_open': record.get('auto_open', False) is True,
                'supported': self.runtime.binding.backend == 'codex', 'can_close': code == 'available'}

    @contextmanager
    def locked(self):
        # The directory is already private/validated by LocalAgentBridge.
        import os, stat
        path = self.runtime.state_dir / 'session-recovery.lock'
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077:
                raise ValueError('Invalid recovery lock')
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def recover(self, request_key, *, auto_open=False, by="operator"):
        if not isinstance(request_key, str) or not KEY.fullmatch(request_key) or type(auto_open) is not bool:
            raise ValueError('Solicitud de recuperación no válida')
        runtime = self.runtime; cfg = runtime.config; h = runtime.adapter.herdr
        request = self.key + ':request:' + request_key
        with runtime.lock, self.locked():
            prior_request = self._get(request)
            if prior_request:
                if (prior_request.get('fingerprint') != self.fingerprint
                        or prior_request.get('auto_open') != auto_open or prior_request.get('by') != str(by)[:200]):
                    raise ValueError('La solicitud pertenece a otra recuperación')
                return self.view()
            prior = self._get()
            if prior and prior.get('fingerprint') != self.fingerprint:
                raise ValueError(MESSAGES['configuration'])
            if runtime.binding.backend != 'codex' or not cfg.enabled or not cfg.handoff_confirmed:
                raise ValueError('Recuperación no autorizada para este destino')
            record = {'fingerprint': self.fingerprint, 'auto_open': auto_open, 'at': runtime.manager.clock(),
                      'code': 'recovering', 'physical': prior.get('physical'), 'by': str(by)[:200],
                      'effect_uncertain': prior.get('effect_uncertain', prior.get('code') in ('recovering','uncertain')),
                      'close_pending': prior.get('close_pending', False)}
            def save(code):
                if code == 'available':
                    record['effect_uncertain'] = False
                record.update(code=code, at=runtime.manager.clock());self._save(record, request)
                return self.view()
            # Request ownership is committed before any external action. A process
            # crash leaves recovering, which is never interpreted as "not sent".
            self._save(record, request)
            launch = False
            try:
                if record['close_pending']:
                    physical = record.get('physical')
                    if not physical or h.pane_get(physical['pane_id']) is not None:
                        return save('close_uncertain')
                    record['close_pending'] = False
                native = runtime.adapter.native.identity(cfg.native_endpoint, cfg.thread_id, cfg.project_path)
                if native['agent_status'] == 'working':
                    return save('working')
                if native['agent_status'] not in ('idle','done'):
                    return save('identity')
                physical = prior.get('physical') or {k: getattr(cfg, k) for k in
                           ('pane_id', 'terminal_id', 'workspace_id')}
                info = h.agent_get(physical['pane_id'])
                if info:
                    self._physical(info, physical, cfg.project_path)
                    session = info.get('agent_session') or {}
                    if (info.get('agent') != 'codex'
                            or session.get('value') not in (None, cfg.thread_id)):
                        return save('identity')
                    record['physical'] = physical
                    return save('available')
                if record['effect_uncertain']:
                    return save('uncertain')
                pane = h.pane_get(physical['pane_id'])
                if pane:
                    self._physical(pane, physical, cfg.project_path)
                    if pane.get('agent') or pane.get('agent_status') not in (None, 'unknown'):
                        return save('identity')
                else:
                    # A closed tab may have removed the pane. Reuse only our exact
                    # labelled workspace, never a generic project/session search.
                    label = 'aio-session-' + cfg.machine_id
                    matches = [w for w in h.workspace_list() if w.get('label') == label]
                    if len(matches) > 1:
                        return save('identity')
                    if matches:
                        panes = h.pane_list(matches[0]['workspace_id'])
                        if len(panes) != 1:
                            return save('identity')
                        pane = panes[0]
                        physical = {k: pane[k] for k in ('pane_id','terminal_id','workspace_id')}
                        self._physical(pane, physical, cfg.project_path)
                        if pane.get('agent') or pane.get('agent_status') not in (None, 'unknown'):
                            return save('identity')
                    else:
                        launch = True;record['effect_uncertain'] = True;self._save(record, request)
                        created = h.workspace_create(cfg.project_path, label, {})
                        physical = {**created['root_pane'], 'workspace_id': created['workspace']['workspace_id']}
                        physical = {k: physical[k] for k in ('pane_id','terminal_id','workspace_id')}
                        record['physical'] = physical
                        self._save(record, request)
                # No prompt, profile/security override, --last, shell command, new
                # app-server or new Codex thread. --remote attaches to our existing
                # verified native server; Herdr enforces the empty shell prompt.
                record['physical'] = physical;record['effect_uncertain'] = True;self._save(record, request);launch = True
                h.agent_start('aio-session-' + cfg.machine_id, 'codex', physical['pane_id'],
                              ('resume', cfg.thread_id, '--remote', cfg.native_endpoint, '--cd', cfg.project_path),
                              runtime.manager.cfg.agent_start_timeout_ms)
                info = h.agent_get(physical['pane_id'])
                self._physical(info, physical, cfg.project_path)
                session = info.get('agent_session') or {}
                if info.get('agent') != 'codex' or session.get('value') not in (None, cfg.thread_id):
                    return save('identity')
                runtime.adapter.native.identity(cfg.native_endpoint, cfg.thread_id, cfg.project_path)
                return save('available')
            except NativeTransportError:
                return save('uncertain' if launch else 'native_unavailable')
            except NativeExecutionError:
                return save('uncertain' if launch else 'identity')
            except HerdrError:
                return save('uncertain' if launch else 'blocked')
            except (ValueError, OSError, KeyError, TypeError):
                return save('uncertain' if launch else 'identity')

    def close(self, request_key, *, by="operator"):
        """Close only the saved idle UI, never the shared server or a job."""
        if not isinstance(request_key, str) or not KEY.fullmatch(request_key):
            raise ValueError('Solicitud de cierre no válida')
        runtime = self.runtime; cfg = runtime.config; h = runtime.adapter.herdr
        request = self.key + ':close:' + request_key
        with runtime.lock, self.locked():
            old_request = self._get(request)
            if old_request:
                if old_request.get('fingerprint') != self.fingerprint or old_request.get('by') != str(by)[:200]:
                    raise ValueError('La solicitud pertenece a otro cierre')
                return self.view()
            prior = self._get()
            if prior and prior.get('fingerprint') != self.fingerprint:
                raise ValueError(MESSAGES['configuration'])
            if runtime.binding.backend != 'codex' or not cfg.enabled or not cfg.handoff_confirmed:
                raise ValueError('Cierre no autorizado para este destino')
            record = {**prior, 'fingerprint': self.fingerprint, 'at': runtime.manager.clock(), 'by': str(by)[:200]}
            def save(code):
                record.update(code=code, at=runtime.manager.clock());self._save(record, request)
                return self.view()
            closing = False
            try:
                # A queued job is left intact, but unresolved/active jobs and
                # reservations veto closure even if native reports stale idle.
                if (self.db.one("SELECT 1 FROM jobs WHERE project_id=? AND (status NOT IN ('queued','succeeded','failed','cancelled') OR (status='queued' AND (attempts>0 OR sent_at IS NOT NULL)))", (cfg.project_id,))
                        or self.db.one("SELECT 1 FROM reservations r JOIN jobs j ON j.id=r.job_id WHERE j.project_id=?", (cfg.project_id,))
                        or self.db.one("SELECT 1 FROM intents i JOIN jobs j ON j.id=i.job_id WHERE j.project_id=? AND j.status NOT IN ('succeeded','failed','cancelled') AND i.state IN ('in_flight','uncertain')", (cfg.project_id,))):
                    return save('working')
                native = runtime.adapter.native.identity(cfg.native_endpoint, cfg.thread_id, cfg.project_path)
                if native['agent_status'] != 'idle':
                    return save('working')
                physical = prior.get('physical')
                if not physical:
                    return save('identity')
                pane = h.pane_get(physical['pane_id'])
                if pane is None:
                    record.update(auto_open=False, close_pending=False, effect_uncertain=False)
                    return save('closed')
                self._physical(pane, physical, cfg.project_path)
                if prior.get('close_pending'):
                    return save('close_uncertain')
                info = h.agent_get(physical['pane_id'])
                self._physical(info, physical, cfg.project_path)
                session = info.get('agent_session') or {}
                if (info.get('agent') != 'codex' or info.get('agent_status') not in ('idle','done')
                        or session.get('value') not in (None, cfg.thread_id)):
                    return save('identity')
                # Revalidate the exact physical occupant just before the only
                # mutation. No workspace close, signal, keys or global pkill.
                self._physical(h.pane_get(physical['pane_id']), physical, cfg.project_path)
                latest = runtime.adapter.native.identity(cfg.native_endpoint, cfg.thread_id, cfg.project_path)
                if latest['agent_status'] != 'idle':
                    return save('working')
                record.update(auto_open=False, close_pending=True)
                save('closing');closing = True
                h.pane_close(physical['pane_id'])
                if h.pane_get(physical['pane_id']) is not None:
                    return save('close_uncertain')
                record.update(close_pending=False, effect_uncertain=False)
                return save('closed')
            except NativeTransportError:
                return save('close_uncertain' if closing else 'native_unavailable')
            except NativeExecutionError:
                return save('close_uncertain' if closing else 'identity')
            except HerdrError:
                return save('close_uncertain' if closing else 'blocked')
            except (ValueError, OSError, KeyError, TypeError):
                return save('close_uncertain' if closing else 'identity')

    @staticmethod
    def _physical(info, expected, cwd):
        if (not isinstance(info, dict) or info.get('cwd') != cwd or info.get('foreground_cwd') not in (None, cwd)
                or any(info.get(k) != expected[k] for k in ('pane_id','terminal_id','workspace_id'))):
            raise ValueError('Physical identity mismatch')
