"""Pinned subprocess adapter for the existing CONTROL reader, not a new reader.

check/wait write observations in the native reader. No call here launches an
agent, changes the owner, or treats an ACK as whole-assignment completion.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess

SCHEMA = 'trading-control-result/1'
SHA = re.compile(r'[0-9a-f]{64}')
OID = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})')
ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]*')


class ReaderError(ValueError):
    """Safe diagnostic; never include native stderr, private paths or error text."""


def require(value, message='Respuesta CONTROL incompatible; conserva el intento'):
    if not value:
        raise ReaderError(message)


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode('ascii')


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def json_read(raw):
    def pairs(items):
        result = {}
        for k, v in items:
            require(k not in result)
            result[k] = v
        return result
    try:
        return json.loads(raw, object_pairs_hook=pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(ReaderError('JSON no finito')))
    except (ValueError, UnicodeError, RecursionError):
        raise ReaderError('JSON CONTROL ilegible; no es ausencia de trabajo') from None


def regular_read(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as f:
            info = os.fstat(f.fileno())
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
                    'Archivo CONTROL no regular; no se ejecuta ni sigue un enlace')
            return f.read()
    except OSError:
        raise ReaderError('Archivo CONTROL no disponible; conserva identidad y estado') from None


@dataclass(frozen=True)
class ReaderConfig:
    path: str
    sha256: str
    python: str
    executor_id: str
    source: str
    enabled: bool = False

    def fingerprint(self, project, bridge):
        return digest({'reader': {k: v for k, v in asdict(self).items() if k != 'enabled'}, 'project': project.id,
                       'repo': str(project.path), 'state': str(project.control_state),
                       'bridge': bridge.fingerprint(project)})


def parse_config(raw):
    if raw is None:
        return None
    require(isinstance(raw, dict) and not set(raw) - set(ReaderConfig.__dataclass_fields__),
            'control_reader contiene campos desconocidos')
    require(all(isinstance(raw.get(k), str) and raw[k] for k in ('path', 'sha256', 'python', 'executor_id', 'source')),
            'control_reader exige lector/hash/intérprete/propietario/fuente explícitos')
    require(matches(SHA, raw['sha256']) and matches(ID, raw['executor_id']))
    require(Path(raw['path']).is_absolute() and Path(raw['python']).is_absolute(),
            'El lector y el intérprete deben ser rutas absolutas existentes')
    require(type(raw.get('enabled', False)) is bool)
    return ReaderConfig(**raw)


def pending(value):
    require(isinstance(value, list))
    seen = set()
    for item in value:
        require(isinstance(item, dict) and matches(SHA, item.get('control_sha256'))
                and matches(re.compile(r'[0-9a-f]{32}'), item.get('acceptance_id'))
                and matches(ID, item.get('executor_id')))
        require(item['control_sha256'] not in seen)
        seen.add(item['control_sha256'])
    return value


class ControlReader:
    def __init__(self, project, config, *, remote='origin', runner=subprocess.run,
                 local_test_remote=None):
        self.project, self.config, self.remote, self.runner = project, config, remote, runner
        # Never parsed from service configuration. Explicit native integration fixtures only.
        self.local_test_remote = local_test_remote

    def pending(self):
        """The native protocol has no pending command: always consume check.pending."""
        return self.invoke('check')['pending']

    def _command(self, command, fields):
        require(command in ('check', 'wait', 'accept', 'finish'))
        cfg = self.config
        body = regular_read(cfg.path)
        require(hashlib.sha256(body).hexdigest() == cfg.sha256,
                'El lector cambió respecto al hash fijado; no se ejecuta')
        require(Path(cfg.python).is_absolute() and Path(cfg.python).is_file())
        # Execute the VERIFIED bytes, not a pathname that could change after hashing.
        args = [cfg.python, '-I', '-B', '-', '--repo', str(self.project.path), '--remote', self.remote]
        if self.local_test_remote is not None:
            args += ['--local-test-remote', str(self.local_test_remote)]
        args.append(command)
        allowed = {'check': set(), 'wait': {'after_control_sha256', 'after_coordinator_commit'},
                   'accept': {'control_sha256', 'control_commit'},
                   'finish': {'control_sha256', 'acceptance_id', 'receipt_sha256', 'receipt_file',
                              'receipt_commit', 'receipt_path', 'whole_assignment_completed'}}[command]
        require(not set(fields) - allowed)
        for k in ('control_sha256', 'after_control_sha256', 'receipt_sha256'):
            if fields.get(k) is not None:
                require(matches(SHA, fields[k]))
        for k in ('control_commit', 'receipt_commit', 'after_coordinator_commit'):
            if fields.get(k) is not None:
                require(matches(OID, fields[k]))
        if command in ('accept', 'finish'):
            require(matches(SHA, fields.get('control_sha256')))
            args += ['--executor-id', cfg.executor_id]
        if command == 'accept':
            require(matches(OID, fields.get('control_commit')))
        if command == 'finish':
            require(fields.get('whole_assignment_completed') is True,
                    'Finalizar requiere declarar completado TODO el CONTROL, no un ACTION, ACK o bloqueo')
            require(matches(re.compile(r'[0-9a-f]{32}'), fields.get('acceptance_id')))
            require(matches(SHA, fields.get('receipt_sha256'))
                    and fields['receipt_sha256'] != fields['control_sha256'])
            local = fields.get('receipt_file')
            require(bool(local) != bool(fields.get('receipt_commit') or fields.get('receipt_path')))
            if local:
                require(isinstance(local, str) and Path(local).is_absolute())
                receipt = regular_read(local)
                require(bool(receipt) and hashlib.sha256(receipt).hexdigest() == fields['receipt_sha256'],
                        'El recibo auténtico no coincide con los bytes declarados')
            else:
                from .control_delivery import repository_path
                require(matches(OID, fields.get('receipt_commit')) and repository_path(fields.get('receipt_path')))
        for k, v in fields.items():
            if v is None:
                continue
            args.append('--' + k.replace('_', '-'))
            if k != 'whole_assignment_completed':
                args.append(str(v))
        return args, body

    def invoke(self, command='check', **fields):
        args, body = self._command(command, fields)
        try:
            process = self.runner(args, input=body, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  cwd=self.project.path, check=False)
        except (OSError, subprocess.SubprocessError):
            raise ReaderError('Resultado del lector incierto; concilia el MISMO intento') from None
        result = json_read(process.stdout)
        require(isinstance(result, dict) and result.get('schema') == SCHEMA)
        if process.returncode != 0 or result.get('status') == 'ERROR':
            raise ReaderError('El lector devolvió ERROR o salida inesperada; no ejecutar ni finalizar')
        require(not process.stderr, 'El lector devolvió diagnóstico inesperado; conserva el intento')
        pending(result.get('pending'))  # Also NEW and FINISHED: never omit older owners.
        if command == 'finish':
            require(result.get('status') == 'FINISHED' and type(result.get('finished_now')) is bool
                    and result.get('control_sha256') == fields['control_sha256']
                    and result.get('acceptance_id') == fields['acceptance_id'])
            receipt = result.get('receipt')
            require(isinstance(receipt, dict) and receipt.get('sha256') == fields['receipt_sha256'])
            self.retained_finished(fields['control_sha256'], fields['acceptance_id'], fields['receipt_sha256'])
        else:
            self.validate_observation(result)
            if command == 'accept':
                a = result.get('acceptance')
                require(result['control_sha256'] == fields['control_sha256'] and not result['completed']
                        and a and a['executor_id'] == self.config.executor_id)
        return result

    def validate_observation(self, value):
        require(value.get('status') in ('NEW', 'ACCEPTED_PENDING', 'NO_CHANGE'))
        require(value.get('source') == self.config.source and matches(SHA, value.get('control_sha256'))
                and matches(OID, value.get('control_commit')) and matches(OID, value.get('control_blob'))
                and type(value.get('completed')) is bool and type(value.get('accepted_now')) is bool)
        expected = self.project.control_state.parent / (value['control_sha256'] + '.snapshot')
        require(value.get('snapshot') == str(expected), 'Snapshot ajeno al estado fijado')
        body = regular_read(expected)
        require(hashlib.sha256(body).hexdigest() == value['control_sha256'])
        algo = hashlib.sha1 if len(value['control_blob']) == 40 else hashlib.sha256
        require(algo(b'blob ' + str(len(body)).encode() + b'\0' + body).hexdigest() == value['control_blob'])
        a = value.get('acceptance')
        if a is not None:
            require(isinstance(a, dict) and matches(re.compile(r'[0-9a-f]{32}'), a.get('id'))
                    and matches(ID, a.get('executor_id')) and isinstance(a.get('accepted_at'), str)
                    and matches(OID, a.get('control_commit')) and matches(OID, a.get('accepted_remote_commit')))
        require(not value['accepted_now'] or a is not None)
        require(not value['completed'] or a is not None)
        entries = pending(value['pending'])
        current = [p for p in entries if p['control_sha256'] == value['control_sha256']]
        require((not a and not value['completed'] and not current and value['status'] == 'NEW')
                or (a and (value['completed'] or len(current) == 1)))
        if current:
            require(not value['completed'] and current[0]['acceptance_id'] == a['id']
                    and current[0]['executor_id'] == a['executor_id'])
        expected_status = 'NEW' if a is None else ('ACCEPTED_PENDING' if not value['completed'] or entries else 'NO_CHANGE')
        require(value['status'] == expected_status)

    def retained(self):
        from .control import read_state
        result = read_state(self.project.control_state)
        require(result['ok'] and result['integrity'] and result['compatible']
                and result['source'] == self.config.source and not result['counts']['UNKNOWN'],
                'Estado del propietario no verificable; no recuperar por inferencia')
        return result

    def retained_finished(self, control_sha256, acceptance_id, receipt_sha256):
        rows = [r for r in self.retained()['controls'] if r['sha256'] == control_sha256]
        require(len(rows) == 1 and rows[0]['state'] == 'FINISHED'
                and rows[0]['acceptance_id'] == acceptance_id
                and rows[0]['executor_id'] == self.config.executor_id
                and rows[0]['completion']['sha256'] == receipt_sha256,
                'No consta cierre íntegro del mismo CONTROL, aceptación, dueño y recibo')
        return rows[0]
