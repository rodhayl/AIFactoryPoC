"""Native finite CONTROL result protocol and standalone, stdlib-only producer.

Run this file with ``python3 -I -B control_job_protocol.py --help``. It never
executes a job, accepts/finishes CONTROL, fetches, commits, pushes or starts an
agent. An explicit completion declaration binds an EXISTING report to the exact
published assignment. Hashes establish integrity, not scientific truth/authorship.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys

SCHEMA = 'aiorchestrator-control-job-result/1'
BINDING_SCHEMA = 'aiorchestrator-control-job-return/1'
ASSIGNMENT_SCHEMA = 'aiorchestrator-control-assignment/2'
MAX_BYTES = 5_000_000  # Same retained-file budget as CONTROL, not an execution cap.
OID = r'[0-9a-f]{40}|[0-9a-f]{64}'
SHA = r'[0-9a-f]{64}'
ID = r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}'
IDENTITY = ('job_id', 'task_id', 'task_revision', 'occurrence_id', 'project_id')


class ProtocolError(ValueError):
    """Safe diagnostics only; never propagate Git stderr or arbitrary receipt data."""


def need(condition, message='Resultado de encargo incompatible o sin identidad íntegra.'):
    if not condition:
        raise ProtocolError(message)


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode('ascii')


def sha(value):
    return hashlib.sha256(value).hexdigest()


def _pairs(items):
    out = {}
    for k, v in items:
        need(k not in out, 'JSON con claves duplicadas.')
        out[k] = v
    return out


def _constant(_):
    raise ProtocolError('JSON con constantes no finitas.')


def decode(raw):
    need(len(raw) <= MAX_BYTES, 'El archivo supera el presupuesto de lectura.')
    try:
        return json.loads(raw, object_pairs_hook=_pairs, parse_constant=_constant)
    except (UnicodeError, ValueError):
        raise ProtocolError('JSON ausente o incompatible.') from None


def path_ok(value):
    return (isinstance(value, str) and bool(value) and not value.startswith('-')
            and '\\' not in value and all(ord(c) >= 32 and ord(c) != 127 for c in value)
            and not PurePosixPath(value).is_absolute()
            and all(p not in ('', '.', '..', '.git') for p in value.split('/')))


def text_ok(value):
    return (isinstance(value, str) and 0 < len(value) <= 4096
            and all(ord(c) >= 32 and ord(c) != 127 for c in value))


def branch_for(ref, remote):
    need(isinstance(ref, str) and isinstance(remote, str))
    prefix = 'refs/heads/' if ref.startswith('refs/heads/') else 'refs/remotes/' + remote + '/'
    need(ref.startswith(prefix), 'Fija una rama local completa del remoto configurado.')
    branch = ref[len(prefix):]
    need(path_ok(branch) and branch not in ('HEAD', 'main', 'master')
         and not any(x in branch for x in ('..', '@{', ':', '~', '^', '?', '*', '[', ' '))
         and not any(p.endswith(('.', '.lock')) for p in branch.split('/')),
         'Rama de retorno no válida o protegida.')
    return branch


def validate_binding(binding):
    need(isinstance(binding, dict) and set(binding) == {
        'schema', 'source_id', 'source_key', 'expected_source', 'expected_owner', 'thread_id',
        'remote', 'remote_url', 'delivery_branch', 'return_ref', 'return_branch', 'result_path', 'control_path'})
    need(binding['schema'] == BINDING_SCHEMA)
    for name in ('source_id', 'expected_owner', 'thread_id'):
        need(matches(ID, binding[name]))
    need(matches(SHA, binding['source_key']) and text_ok(binding['expected_source']))
    need(matches(r'[A-Za-z0-9][A-Za-z0-9_-]*', binding['remote']) and text_ok(binding['remote_url']))
    need(path_ok(binding['result_path']) and path_ok(binding['control_path']))
    need(branch_for(binding['return_ref'], binding['remote']) == binding['return_branch']
         and binding['return_branch'] != binding['delivery_branch'],
         'La rama de retorno no puede ser el canal de entrega.')
    return binding


def identity(assignment):
    out = {k: assignment[k] for k in IDENTITY}
    need(all(matches(ID, out[k]) for k in ('job_id', 'task_id', 'project_id'))
         and type(out['task_revision']) is int and out['task_revision'] > 0
         and (out['occurrence_id'] is None or matches(ID, out['occurrence_id'])))
    return out


def event_id(who, publication, binding):
    # A native result identity, NOT a bridge/queue notification or execution ACK.
    return sha(canonical({'identity': who, 'publication': publication, 'binding': binding}))


def date(value):
    need(isinstance(value, str) and len(value) <= 64)
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        need(parsed.utcoffset() is not None, 'La fecha debe incluir zona horaria.')
    except ValueError:
        raise ProtocolError('Fecha del resultado no válida.') from None
    return value


class LocalGit:
    """Read exact local objects only, never invoke network, hooks or user aliases."""
    def __init__(self, repo):
        self.repo = Path(repo)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        self.env.update(GIT_TERMINAL_PROMPT='0', GIT_NO_REPLACE_OBJECTS='1',
                        GIT_OPTIONAL_LOCKS='0', GIT_NO_LAZY_FETCH='1')

    def run(self, *args, ok=(0,)):
        try:
            p = subprocess.run(['git', '--no-lazy-fetch', '--literal-pathspecs', '-C', str(self.repo), *args],
                               capture_output=True, timeout=10, env=self.env)
        except (OSError, subprocess.TimeoutExpired):
            raise ProtocolError('Git local no disponible; no se consulta la red.') from None
        need(p.returncode in ok, 'No se pudo leer el objeto Git local fijado.')
        return p.stdout

    def verify(self, binding):
        validate_binding(binding)
        need(Path(self.run('rev-parse', '--show-toplevel').decode().strip()).resolve() == self.repo.resolve(),
             'El repositorio no coincide con la ruta fijada.')
        need(self.run('remote', 'get-url', '--all', binding['remote']).decode().splitlines() == [binding['remote_url']],
             'El remoto no coincide con el repositorio fijado.')

    def commit(self, ref):
        value = self.run('rev-parse', '--verify', ref + '^{commit}').decode().strip()
        need(matches(OID, value))
        return value

    def blob(self, commit, path):
        need(matches(OID, commit) and path_ok(path))
        rows = self.run('ls-tree', '-z', commit, '--', path).split(b'\0')
        need(len(rows) == 2 and not rows[1] and b'\t' in rows[0], 'Falta un archivo normal en el commit fijado.')
        meta, found = rows[0].split(b'\t', 1)
        fields = meta.split()
        need(len(fields) == 3 and fields[:2] == [b'100644', b'blob'] and found == path.encode(),
             'El resultado y su evidencia deben ser archivos normales, no enlaces.')
        blob = fields[2].decode()
        need(matches(OID, blob))
        need(int(self.run('cat-file', '-s', blob)) <= MAX_BYTES, 'El archivo supera el presupuesto de lectura.')
        body = self.run('cat-file', 'blob', blob)
        need(len(body) <= MAX_BYTES)
        return body, blob


def published(git, commit, assignment_path):
    """Verify the exact native assignment and its CONTROL reference without state/1."""
    need(matches(OID, commit) and path_ok(assignment_path))
    raw, _ = git.blob(commit, assignment_path)
    assignment = decode(raw)
    need(isinstance(assignment, dict) and assignment.get('schema') == ASSIGNMENT_SCHEMA,
         'El encargo publicado no declara el protocolo nativo por job; no se reasigna retrospectivamente.')
    who = identity(assignment)
    binding = validate_binding(assignment.get('job_result_binding'))
    git.verify(binding)
    control, _ = git.blob(commit, binding['control_path'])
    digest = sha(raw)
    marker = f"<!-- AIORCHESTRATOR {who['job_id']} sha256={digest} -->".encode()
    reference = f"Lee el encargo completo en `{assignment_path}` de este commit (SHA256 {digest}).".encode()
    need(control.count(marker) == 1 and control.count(reference) == 1,
         'El commit exacto no conserva la referencia íntegra del encargo.')
    publication = {'commit': commit, 'assignment_path': assignment_path, 'assignment_sha256': digest,
                   'control_sha256': sha(control)}
    return who, publication, binding


def validate_result(raw, who, publication, binding):
    value = decode(raw)
    need(isinstance(value, dict) and set(value) == {'data', 'sha256'})
    data = value['data']
    need(isinstance(data, dict) and set(data) == {
        'schema', 'identity', 'publication', 'binding', 'event_id', 'declaration', 'completed_at', 'receipt'}
        and data['schema'] == SCHEMA and value['sha256'] == sha(canonical(data)))
    need(isinstance(data['identity'], dict) and set(data['identity']) == set(IDENTITY))
    need(identity(data['identity']) == who and data['publication'] == publication and data['binding'] == binding,
         'El resultado pertenece a otro encargo, publicación, origen o propietario.')
    need(data['event_id'] == event_id(who, publication, binding)
         and data['declaration'] == 'job-completed')
    date(data['completed_at'])
    receipt = data['receipt']
    need(isinstance(receipt, dict) and set(receipt) == {'path', 'sha256'}
         and path_ok(receipt['path']) and matches(SHA, receipt['sha256'])
         and receipt['path'] not in (binding['result_path'], binding['control_path'], publication['assignment_path']))
    return data


def produce(repo, publication_commit, assignment_path, evidence_commit, receipt_path,
            executor_id, thread_id, completed_at):
    """Return deterministic native bytes from exact existing Git evidence.

    Caller declares completion. This function cannot verify work or criteria.
    Dirty worktree bytes are never read; evidence must already be committed.
    The resulting JSON and unchanged evidence must be published on return_branch
    by its existing owner using its existing workflow, outside this producer.
    """
    git = LocalGit(repo)
    who, publication, binding = published(git, publication_commit, assignment_path)
    need(executor_id == binding['expected_owner'] and thread_id == binding['thread_id'],
         'El productor no coincide con el propietario e hilo fijados.')
    need(matches(OID, evidence_commit) and path_ok(receipt_path))
    # Do not let an unrelated historical branch masquerade as the configured return.
    need(git.commit(binding['return_ref']) == evidence_commit,
         'La evidencia debe proceder del tip exacto de la rama de retorno fijada.')
    body, _ = git.blob(evidence_commit, receipt_path)
    need(bool(body), 'El recibo de evidencia está vacío.')
    data = {'schema': SCHEMA, 'identity': who, 'publication': publication, 'binding': binding,
            'event_id': event_id(who, publication, binding), 'declaration': 'job-completed',
            'completed_at': date(completed_at), 'receipt': {'path': receipt_path, 'sha256': sha(body)}}
    raw = canonical({'data': data, 'sha256': sha(canonical(data))}) + b'\n'
    validate_result(raw, who, publication, binding)
    return raw


def write_result(path, raw):
    """Exclusive creation; exact replay is a no-op, conflicting output is preserved."""
    path = Path(path)
    # Walk every parent without symlinks, so --output cannot redirect a write.
    absolute = path.absolute()
    parentfd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in absolute.parts[1:-1]:
            need(part not in ('.', '..'), 'Ruta de salida no canónica.')
            fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parentfd)
            os.close(parentfd)
            parentfd = fd
        try:
            fd = os.open(absolute.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parentfd)
        except FileExistsError:
            fd = os.open(absolute.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parentfd)
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(stream.fileno())
                need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                     and stream.read(MAX_BYTES + 1) == raw,
                     'Existe otra salida; se conserva sin sobrescribir y debe conciliarse.')
            return
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(parentfd)
    finally:
        os.close(parentfd)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('repo', 'publication-commit', 'assignment-path', 'evidence-commit', 'receipt-path',
                'executor-id', 'thread-id', 'completed-at', 'output'):
        parser.add_argument('--' + key, required=True)
    parser.add_argument('--job-completed', action='store_true', required=True,
                        help='Declara terminado sólo este job; no finaliza el CONTROL global ni verifica criterios.')
    args = vars(parser.parse_args(argv))
    output = args.pop('output')
    args.pop('job_completed')
    try:
        raw = produce(**args)
        write_result(output, raw)
    except (OSError, ValueError, KeyError, TypeError):
        print('No se pudo producir el recibo: revisa contrato, objetos locales, identidad y salida sin sobrescribir.', file=sys.stderr)
        return 2
    print('Recibo nativo generado o ya idéntico. No publicado; CONTROL y criterios permanecen sin cambios.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
