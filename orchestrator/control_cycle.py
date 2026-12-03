"""Opt-in active reader cycle on the existing bridge worker and SQLite store.

The bridge is still the sole notification/launch-intent owner. This adapter
never queues a second prompt or manufactures a CONTROL/receipt. It wraps the
native owner's check/accept/finish, retaining uncertainty before every effect.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import fcntl
import json
import os
import stat
import time

from .control_reader import ControlReader, ReaderError, SHA, matches, canonical, digest, json_read, require

TABLES = """
CREATE TABLE IF NOT EXISTS control_cycle_pin_adoptions (
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL, before_fingerprint TEXT NOT NULL,
 after_fingerprint TEXT NOT NULL, request_json TEXT NOT NULL, request_sha256 TEXT NOT NULL,
 result_json TEXT NOT NULL, result_sha256 TEXT NOT NULL, created_at REAL NOT NULL, by_actor TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS control_cycles (
 project_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
 status TEXT NOT NULL, observed_json TEXT, observed_sha256 TEXT,
 observed_at REAL, next_check REAL NOT NULL DEFAULT 0, error TEXT
);
CREATE TABLE IF NOT EXISTS control_cycle_operations (
 operation_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
 kind TEXT NOT NULL, state TEXT NOT NULL, request_json TEXT NOT NULL,
 request_sha256 TEXT NOT NULL, result_json TEXT, result_sha256 TEXT,
 created_at REAL NOT NULL, updated_at REAL NOT NULL
);
"""


@contextmanager
def reader_exclusion(project, owner=None):
    """Same native waiter lock. No deletion, PID takeover or second wait loop."""
    path = project.control_state.parent.with_name(project.control_state.parent.name + '.wait.lock')
    # A legacy-compatible BridgeManager may ALREADY own precisely this lock.
    # flock on another fd would conflict even inside this process. Reuse the
    # verified live Ownership, never infer ownership from PID or file existence.
    if owner is not None:
        owner.verify()
        if any(held_path == path for _, held_path in owner.fds):
            yield
            owner.verify()
            return
    fd = None
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid())
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ReaderError('WAIT_HANDOFF: el lector conserva su espera; no iniciar otro ciclo') from None
        yield
        current = path.lstat()
        require((current.st_dev, current.st_ino) == (info.st_dev, info.st_ino))
    except OSError:
        raise ReaderError('No se acredita la exclusión del lector; no continuar') from None
    finally:
        if fd is not None:
            os.close(fd)


class ControlCycles:
    def __init__(self, db, cfg, *, reader_factory=ControlReader, clock=time.time):
        self.db, self.cfg, self.reader_factory, self.clock = db, cfg, reader_factory, clock
        self.projects = {p.id: p for p in cfg.projects.values() if getattr(p, 'control_reader', None)}
        if not self.projects:
            return
        with db.tx() as c:
            for statement in TABLES.split(';'):
                if statement.strip():
                    c.execute(statement)
            for pid, p in self.projects.items():
                spec, bridge = p.control_reader, cfg.bridges.get(pid)
                source = cfg.inbound_sources.get(p.control_followup_source)
                require(p.mode == 'control' and p.control_state and bridge is not None,
                        'El ciclo exige proyecto CONTROL y su puente existente, no otro transporte')
                require(source and source.project_id == pid and source.expected_source == spec.source
                        and p.control_followup_owner == spec.executor_id and bridge.source == spec.source,
                        'Lector, retorno, puente y propietario no tienen la misma identidad')
                fingerprint = spec.fingerprint(p, bridge)
                c.execute("INSERT OR IGNORE INTO control_cycles(project_id,fingerprint,status) VALUES (?,?,?)",
                          (pid, fingerprint, 'NOT_OBSERVED'))
                row = c.execute('SELECT fingerprint FROM control_cycles WHERE project_id=?', (pid,)).fetchone()
                if row['fingerprint'] != fingerprint:
                    c.execute("UPDATE control_cycles SET status='CONFIG_CHANGED',error=?,revision=revision+1 WHERE project_id=?",
                              ('Configuración distinta; conservar diario y conciliar antes de adoptar', pid))

    @staticmethod
    def _initial(row, operations):
        return (row is not None and row['status'] in ('NOT_OBSERVED','CONFIG_CHANGED')
                and row['observed_json'] is None and row['observed_sha256'] is None
                and row['observed_at'] is None and row['next_check']==0 and not operations)

    def reconcile_initial_pin(self, pid, request, *, revision, fingerprint, by):
        """Adopt only a verified pin in an unused disabled record; no native call."""
        require(pid in self.projects and set(request)=={'previous_reader_sha256','confirm_initial_pin'}
                and request['confirm_initial_pin'] is True and matches(SHA,request['previous_reader_sha256']),
                'Conciliación inicial exige hash anterior y confirmación explícita')
        require(isinstance(by,str) and 0<len(by)<=200, 'Falta actor autenticado de conciliación')
        require(str(revision).isdigit(), 'Revisión inicial inválida')
        p=self.projects[pid];bridge=self.cfg.bridges[pid];spec=p.control_reader
        current=spec.fingerprint(p,bridge)
        prior=replace(spec,sha256=request['previous_reader_sha256']).fingerprint(p,bridge)
        require(fingerprint==current and prior!=current,
                'Sólo se concilia un cambio de pin, no otro contrato ni el mismo hash')
        operation_id=digest({'project_id':pid,'before':prior,'after':current})
        payload={'project_id':pid,'revision':int(revision),'fingerprint':current,**request}
        with self.db.tx() as c:
            old=c.execute('SELECT * FROM control_cycle_pin_adoptions WHERE id=?',(operation_id,)).fetchone()
            if old:
                retained=json_read(old['request_json']);result=json_read(old['result_json'])
                require(digest(retained)==old['request_sha256'] and retained==payload
                        and digest(result)==old['result_sha256'], 'Adopción retenida distinta o ilegible; no repetir')
                row=c.execute('SELECT * FROM control_cycles WHERE project_id=?',(pid,)).fetchone()
                require(row and row['fingerprint']==current, 'El contrato cambió después de la conciliación')
                return result  # Lost ACK/double POST never rewrites audit or native state.
            row=c.execute('SELECT * FROM control_cycles WHERE project_id=?',(pid,)).fetchone()
            operations=c.execute('SELECT 1 FROM control_cycle_operations WHERE project_id=? LIMIT 1',(pid,)).fetchone()
            require(not spec.enabled, 'Desactiva el adaptador antes de conciliar; no se habilita aquí')
            require(self._initial(row,operations), 'El ciclo ya observó o intentó efectos; esta conciliación inicial no procede')
            require(row['revision']==int(revision) and row['fingerprint']==prior,
                    'Revisión obsoleta o cambió algo distinto del pin; conserva identidad y diario')
            # _command only verifies configured file bytes and the existing
            # interpreter; it does NOT run the reader or write CONTROL state.
            self.reader(p)._command('check',{})
            result={'schema':'aiorchestrator-control-initial-pin/1','project_id':pid,
                    'previous_reader_sha256':request['previous_reader_sha256'],'reader_sha256':spec.sha256,
                    'before_fingerprint':prior,'fingerprint':current,'revision':row['revision']+1,
                    'status':'NOT_OBSERVED','enabled':False,'execution_started':False}
            c.execute('INSERT INTO control_cycle_pin_adoptions VALUES(?,?,?,?,?,?,?,?,?,?)',
                      (operation_id,pid,prior,current,canonical(payload).decode(),digest(payload),
                       canonical(result).decode(),digest(result),self.clock(),by))
            c.execute("UPDATE control_cycles SET fingerprint=?,revision=revision+1,status='NOT_OBSERVED',error=NULL WHERE project_id=? AND fingerprint=? AND revision=?",
                      (current,pid,prior,int(revision)))
            require(c.execute('SELECT changes()').fetchone()[0]==1, 'El ciclo cambió durante la conciliación')
            return result

    def _get(self, pid):
        require(pid in self.projects, 'Proyecto sin adaptador CONTROL configurado')
        p = self.projects[pid]
        row = self.db.one('SELECT * FROM control_cycles WHERE project_id=?', (pid,))
        require(row and row['fingerprint'] == p.control_reader.fingerprint(p, self.cfg.bridges[pid]),
                'CONFIG_CHANGED: no reutilizar el diario con otro contrato o propietario')
        return p, row

    def reader(self, p):
        return self.reader_factory(p, p.control_reader, remote=self.cfg.bridges[p.id].remote)

    def enabled(self, pid):
        p, _ = self._get(pid)
        return p.control_reader.enabled and self.cfg.inbound_sources[p.control_followup_source].enabled

    def view(self, pid):
        if pid not in self.projects:
            return {'configured': False}
        p = self.projects[pid]
        row = self.db.one('SELECT * FROM control_cycles WHERE project_id=?', (pid,))
        result = {'configured': True, 'enabled': p.control_reader.enabled,
                  'owner': p.control_reader.executor_id, 'schema': 'trading-control-result/1',
                  'status': 'UNKNOWN', 'revision': row['revision'] if row else 0,
                  'fingerprint': p.control_reader.fingerprint(p, self.cfg.bridges[pid]),
                  'observation': None, 'observed_at': row['observed_at'] if row else None,
                  'operations': [], 'error': None}
        operations=self.db.one('SELECT 1 FROM control_cycle_operations WHERE project_id=? LIMIT 1',(pid,))
        result.update(reader_sha256=p.control_reader.sha256,
                      retained_fingerprint=row['fingerprint'] if row else None,
                      can_reconcile_initial_pin=bool(not p.control_reader.enabled and self._initial(row,operations)
                                                    and row['fingerprint']!=result['fingerprint']))
        if not row or row['fingerprint'] != result['fingerprint']:
            result.update(status='CONFIG_CHANGED', error='Contrato distinto del diario retenido')
            return result
        result.update(status=row['status'], error=row['error'])
        if row['observed_json']:
            try:
                data = json_read(row['observed_json'])
                require(digest(data) == row['observed_sha256'])
                # Native source paths/error text and unknown additive fields stay private.
                result['observation'] = {k: data[k] for k in ('status', 'control_sha256', 'control_commit',
                    'control_blob', 'acceptance', 'completed', 'pending', 'source')}
            except (ReaderError, KeyError, TypeError):
                result.update(status='UNKNOWN', error='Observación retenida ilegible; no actuar')
        for op in self.db.rows('SELECT * FROM control_cycle_operations WHERE project_id=? ORDER BY created_at', (pid,)):
            try:
                request = json_read(op['request_json'])
                require(digest(request) == op['request_sha256'])
                result['operations'].append({'id': op['operation_id'], 'kind': op['kind'], 'state': op['state'],
                    'control_sha256': request['control_sha256'], 'updated_at': op['updated_at']})
            except (ReaderError, KeyError, TypeError):
                result.update(status='UNKNOWN', error='Intención retenida ilegible; conciliar sin borrar')
        return result

    def _save_observation(self, pid, value):
        raw, checksum = canonical(value).decode(), digest(value)
        with self.db.tx() as c:
            row = c.execute('SELECT * FROM control_cycles WHERE project_id=?', (pid,)).fetchone()
            revision = row['revision'] + int(checksum != row['observed_sha256'] or row['status'] != value['status'])
            c.execute('UPDATE control_cycles SET observed_json=?,observed_sha256=?,observed_at=?,status=?,error=NULL,revision=?,next_check=? WHERE project_id=?',
                      (raw, checksum, self.clock(), value['status'], revision, self.clock() + 600, pid))

    def _check(self, pid, reader):
        # check also writes the native ledger. Record intent before invoking it.
        with self.db.tx() as c:
            c.execute("UPDATE control_cycles SET status='CHECKING',error=NULL,next_check=? WHERE project_id=?",
                      (self.clock() + 600, pid))
        try:
            result = reader.invoke('check')
        except BaseException:
            with self.db.tx() as c:
                c.execute("UPDATE control_cycles SET status='ERROR',error=?,revision=revision+1 WHERE project_id=?",
                          ('Consulta sin resultado verificable; última evidencia sólo histórica',pid))
            raise
        self._save_observation(pid, result)
        return result

    def observe(self, pid, *, guard, force=False):
        if pid not in self.projects:
            return None
        p, row = self._get(pid)
        if not self.enabled(pid) or (not force and row['next_check'] > self.clock()):
            return None
        owner = guard()  # Existing bridge OS owner, STOP and current enable state.
        try:
            with reader_exclusion(p, owner):
                result = self._check(pid, self.reader(p))
                guard()
                self._reconcile_retained(pid, self.reader(p))
                return result
        except ReaderError:
            with self.db.tx() as c:
                c.execute("UPDATE control_cycles SET status='ERROR',error=?,revision=revision+1,next_check=? WHERE project_id=?",
                          ('Consulta fallida; evidencia anterior histórica, no reenviar ni finalizar', self.clock() + 600, pid))
            raise

    def _operation(self, row):
        request = json_read(row['request_json'])
        require(digest(request) == row['request_sha256'], 'Intención CONTROL corrupta; no repetir')
        if row['result_json']:
            result = json_read(row['result_json'])
            require(digest(result) == row['result_sha256'], 'Resultado CONTROL corrupto; no repetir')
        else:
            result = None
        return request, result

    def _done(self, operation_id, result):
        with self.db.tx() as c:
            c.execute("UPDATE control_cycle_operations SET state='done',result_json=?,result_sha256=?,updated_at=? WHERE operation_id=?",
                      (canonical(result).decode(), digest(result), self.clock(), operation_id))

    def _reconcile_retained(self, pid, reader):
        p, _ = self._get(pid)
        rows = self.db.rows("SELECT * FROM control_cycle_operations WHERE project_id=? AND state!='done'", (pid,))
        if not rows:
            return
        native = {r['sha256']: r for r in reader.retained()['controls']}
        for op in rows:
            require(op['fingerprint'] == p.control_reader.fingerprint(p, self.cfg.bridges[pid]))
            request, _ = self._operation(op)
            record = native.get(request['control_sha256'])
            if not record:
                continue  # Absence does not authorize replay or invent an acceptance.
            if record['acceptance_id']:
                require(record['executor_id'] == p.control_reader.executor_id,
                        'El intento tiene otro propietario; no reasignar')
            if op['kind'] == 'accept' and record['acceptance_id']:
                self._done(op['operation_id'], {'reconciled': True, 'control_sha256': record['sha256'],
                          'acceptance_id': record['acceptance_id'], 'executor_id': record['executor_id']})
            elif op['kind'] == 'finish' and record['state'] == 'FINISHED':
                reader.retained_finished(request['control_sha256'], request['acceptance_id'], request['receipt_sha256'])
                self._done(op['operation_id'], {'reconciled': True, 'status': 'FINISHED',
                          'control_sha256': record['sha256'], 'acceptance_id': record['acceptance_id'],
                          'receipt_sha256': record['completion']['sha256']})

    def action(self, pid, kind, request, *, revision, fingerprint, guard):
        p, row = self._get(pid)
        require(self.enabled(pid), 'El adaptador está desactivado; instalar no activa el ciclo')
        require(fingerprint == row['fingerprint'], 'Formulario de otro contrato; recarga')
        require(kind in ('check', 'accept', 'finish'))
        if kind == 'check':
            require(not request and str(revision) == str(row['revision']), 'Formulario obsoleto; recarga')
            return self.observe(pid, guard=guard, force=True)
        reader = self.reader(p)
        # Validate all arguments/receipt bytes before creating any native effect intent.
        reader._command(kind, request)
        identity = {'project_id': pid, 'fingerprint': fingerprint, 'kind': kind,
                    'control_sha256': request['control_sha256']}
        if kind == 'finish':
            identity.update(acceptance_id=request['acceptance_id'], receipt_sha256=request['receipt_sha256'])
        operation_id = digest(identity)
        with reader_exclusion(p, guard()):
            guard()
            self._reconcile_retained(pid, reader) if self.db.one('SELECT 1 FROM control_cycle_operations WHERE project_id=?', (pid,)) else None
            old = self.db.one('SELECT * FROM control_cycle_operations WHERE operation_id=?', (operation_id,))
            if old and old['state'] == 'done':
                return self._operation(old)[1]  # Stale double POST is an exact no-op.
            require(str(revision) == str(row['revision']), 'Formulario obsoleto; recarga')
            # Native check validates current snapshot AND every pending owner before acceptance.
            observed = self._check(pid, reader)
            if kind == 'accept':
                require(observed['control_sha256'] == request['control_sha256'] and not observed['completed'],
                        'CONTROL cambió o ya terminó; no aceptar por una observación vieja')
                require(all(x['executor_id'] == p.control_reader.executor_id for x in observed['pending']),
                        'Hay pendientes de otro propietario; conservarlos y conciliar el relevo')
            else:
                native = [r for r in reader.retained()['controls'] if r['sha256'] == request['control_sha256']]
                require(len(native) == 1 and native[0]['acceptance_id'] == request['acceptance_id']
                        and native[0]['executor_id'] == p.control_reader.executor_id,
                        'El cierre no pertenece a la aceptación y propietario fijados')
            guard()
            # Same native commands are idempotent. A prior uncertain effect was checked above;
            # retry only its ORIGINAL request, never a changed receipt or acceptance.
            if old:
                retained, _ = self._operation(old)
                require(retained == request, 'Intento previo distinto; no reescribir su contrato')
            else:
                with self.db.tx() as c:
                    conflicts = c.execute("SELECT * FROM control_cycle_operations WHERE project_id=? AND kind='finish'", (pid,)).fetchall()
                    for other in conflicts:
                        previous, _ = self._operation(other)
                        require(kind != 'finish' or previous['control_sha256'] != request['control_sha256'],
                                'Ya existe otra intención de cierre para este CONTROL; conciliarla')
                    c.execute('INSERT INTO control_cycle_operations VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                              (operation_id, pid, fingerprint, kind, 'planned', canonical(request).decode(),
                               digest(request), None, None, self.clock(), self.clock()))
            with self.db.tx() as c:
                c.execute("UPDATE control_cycle_operations SET state='in_flight',updated_at=? WHERE operation_id=?",
                          (self.clock(), operation_id))
            try:
                guard()
                result = reader.invoke(kind, **request)
                self._done(operation_id, result)
                # Keep completion and acceptance separate from job success/dependencies.
                self._check(pid, reader)
                return result
            except BaseException:
                with self.db.tx() as c:
                    c.execute("UPDATE control_cycle_operations SET state=CASE WHEN state='done' THEN state ELSE 'uncertain' END,updated_at=? WHERE operation_id=?",
                              (self.clock(), operation_id))
                raise
