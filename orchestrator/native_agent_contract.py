"""Executor-neutral task/report contract owned by the external coordinator.

No filesystem, network, session or permission effects. Native turn identity is
validated by the caller's authenticated transport, then retained here alongside
the executor's declaration. A declaration is never user acceptance or proof.
"""
from __future__ import annotations

import hashlib
import json
import re


MAX_REPORT_BYTES = 200_000  # Raw native input budget; output has a stricter envelope.
MAX_CRITERIA = 100
MAX_SUMMARY_CHARS = 2000
TOTAL_EVIDENCE_CHARS = 7000  # Worst-case ensure_ascii output costs 12 bytes/character.
TURN_STATUSES = frozenset(('inProgress', 'completed', 'interrupted', 'failed'))
OUTCOMES = ('completed', 'failed', 'blocked')
_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}')


class NativeContractError(ValueError):
    """Safe, stable diagnostic; never include untrusted output or secrets."""
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def _require(condition, code, message):
    if not condition:
        raise NativeContractError(code, message)


def _identity(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _criteria(criteria):
    _require(isinstance(criteria, (list, tuple)) and 0 < len(criteria) <= MAX_CRITERIA
             and all(isinstance(c, str) and c.strip() for c in criteria),
             'INVALID_CRITERIA', 'Se requieren criterios funcionales explícitos.')
    return tuple(criteria)


def _evidence_limit(criteria):
    return min(16000, TOTAL_EVIDENCE_CHARS // len(criteria))


def generic_prompt(instructions, criteria):
    """A normal task and report request: no coordinator identity or private IPC."""
    criteria = _criteria(criteria)
    _require(isinstance(instructions, str) and instructions.strip(),
             'INVALID_INSTRUCTIONS', 'Faltan las instrucciones funcionales.')
    return '\n'.join((
        'Tarea:', instructions.strip(), '', 'Criterios:',
        *(f'{i}. {text}' for i, text in enumerate(criteria, 1)), '',
        'Al terminar, devuelve un informe JSON en tu respuesta final, sin escribir un archivo de coordinación.',
        'Usa outcome: completed, failed o blocked; summary: resumen del resultado; '
        'criteria: una lista con id, met (booleano) y evidence para cada criterio.',
        'Incluye todos los criterios con sus números anteriores. Declara sólo lo observado; '
        'un criterio no probado no se da por cumplido. No declares aceptación del usuario.',
        'Si no puedes completar el trabajo, conserva el progreso e indica el bloqueo o fallo. '
        'No incluyas secretos ni registros extensos: referencia la evidencia conservada.',
        f'Resume en un máximo de {MAX_SUMMARY_CHARS} caracteres; cada evidence admite '
        f'como máximo {_evidence_limit(criteria)} caracteres. Usa referencias breves y resultados concretos.',
    ))


def generic_output_schema(criteria):
    """Per-turn report schema; this grants no tools, access or execution scope."""
    criteria = _criteria(criteria)
    return {
        'type': 'object', 'additionalProperties': False,
        'required': ['outcome', 'summary', 'criteria'],
        'properties': {
            'outcome': {'type': 'string', 'enum': list(OUTCOMES)},
            'summary': {'type': 'string', 'minLength': 1, 'maxLength': MAX_SUMMARY_CHARS},
            'criteria': {
                'type': 'array', 'minItems': len(criteria), 'maxItems': len(criteria),
                'items': {
                    'type': 'object', 'additionalProperties': False,
                    'required': ['id', 'met', 'evidence'],
                    'properties': {
                        'id': {'type': 'integer', 'enum': list(range(1, len(criteria) + 1))},
                        'met': {'type': 'boolean'},
                        'evidence': {'type': 'string', 'minLength': 1, 'maxLength': _evidence_limit(criteria)},
                    },
                },
            },
        },
    }


def parse_start_response(result, thread_id):
    """Parse the *result* of the correlated RPC, not an arbitrary notification.

The official response may omit thread identity. The transport must bind the RPC
response to its outstanding request and authenticated connection. Optional native
thread identity, when returned, must match. This is an ACK, not completion.
"""
    _require(_identity(thread_id), 'INVALID_THREAD', 'Hilo de destino inválido.')
    _require(isinstance(result, dict) and isinstance(result.get('turn'), dict),
             'INVALID_START_RESPONSE', 'Falta el turno nativo del envío.')
    if 'threadId' in result:
        _require(result['threadId'] == thread_id, 'THREAD_MISMATCH', 'Respuesta de otro hilo.')
    if 'thread' in result:
        _require(isinstance(result['thread'], dict) and result['thread'].get('id') == thread_id,
                 'THREAD_MISMATCH', 'Respuesta de otro hilo.')
    turn = result['turn']
    if 'threadId' in turn:
        _require(turn['threadId'] == thread_id, 'THREAD_MISMATCH', 'Turno de otro hilo.')
    _require(_identity(turn.get('id')) and isinstance(turn.get('status'), str)
             and turn.get('status') in TURN_STATUSES,
             'INVALID_START_RESPONSE', 'Identidad o estado nativo del turno inválido.')
    return {'thread_id': thread_id, 'turn_id': turn['id'], 'turn_status': turn['status']}


def _decode_report(text):
    _require(isinstance(text, str), 'INVALID_REPORT', 'La respuesta final no es texto JSON.')
    try:
        raw = text.encode('utf-8')
    except UnicodeError:
        raise NativeContractError('INVALID_REPORT', 'La respuesta final no es UTF-8 válido.') from None
    _require(0 < len(raw) <= MAX_REPORT_BYTES, 'REPORT_SIZE', 'Informe fuera del presupuesto retenido.')

    def unique(pairs):
        output = {}
        for key, value in pairs:
            _require(key not in output, 'INVALID_REPORT', 'Informe con campos duplicados.')
            output[key] = value
        return output

    def constant(_value):
        raise NativeContractError('INVALID_REPORT', 'Informe con constantes JSON inválidas.')

    try:
        # A single outer JSON fence is formatting, not a second report. Keep the
        # hash of the exact native bytes; never extract JSON from surrounding prose.
        body = text.strip()
        if body.startswith("```json\n") and body.endswith("\n```"):
            body = body[len("```json\n"):-len("\n```")]
        report = json.loads(body, object_pairs_hook=unique, parse_constant=constant)
    except (ValueError, RecursionError):
        raise NativeContractError('INVALID_REPORT', 'Informe JSON final incompatible.') from None
    return raw, report


def parse_native_report(turn_id, turn_status, items, criteria):
    """Validate a complete page-assembled set of official turn-item envelopes.

Each entry is ``{turnId, item}``, as returned by thread/items/list. Callers using
turn.items must verify the enclosing native turn ID *before* normalizing it.
Do not attach the requested ID to items whose observed identity is unverified.
The caller also proves pagination complete and retains original bytes privately.
"""
    criteria = _criteria(criteria)
    _require(_identity(turn_id), 'INVALID_TURN', 'Identidad de turno inválida.')
    _require(turn_status in ('completed', 'failed', 'interrupted'),
             'TURN_NOT_TERMINAL', 'El turno nativo aún no tiene estado terminal válido.')
    _require(isinstance(items, list), 'INVALID_ITEMS', 'Falta el conjunto de elementos nativos.')
    final, unphased, seen = [], [], set()
    for entry in items:
        _require(isinstance(entry, dict) and entry.get('turnId') == turn_id,
                 'TURN_MISMATCH', 'Elemento de otro turno o sin correlación nativa.')
        item = entry.get('item')
        _require(isinstance(item, dict) and _identity(item.get('id'))
                 and isinstance(item.get('type'), str),
                 'INVALID_ITEMS', 'Elemento nativo incompatible.')
        _require(item['id'] not in seen, 'DUPLICATE_ITEM', 'Elemento nativo duplicado; concilia la paginación.')
        seen.add(item['id'])
        if item['type'] == 'agentMessage' and item.get('phase') == 'final_answer':
            final.append(item)
        elif item['type'] == 'agentMessage' and item.get('phase') is None:
            unphased.append(item)
    # Codex defines phase as optional for providers that omit it. Only a sole
    # unphased report in a completed, fully paginated turn can use that contract.
    selection = 'explicit_phase'
    if not final and turn_status == 'completed' and len(unphased) == 1:
        final = unphased
        selection = 'completed_unphased_message'
    _require(len(final) == 1, 'FINAL_COUNT', 'Se requiere una única respuesta final del mismo turno.')
    return {
        **parse_execution_report(final[0].get('text'), criteria, completed=turn_status == 'completed'),
        'turn_id': turn_id, 'turn_status': turn_status, 'final_item_id': final[0]['id'],
        'final_selection': selection,
    }


def parse_execution_report(text, criteria, *, completed):
    criteria = _criteria(criteria)
    raw, report = _decode_report(text)
    _require(isinstance(report, dict) and set(report) == {'outcome', 'summary', 'criteria'},
             'INVALID_REPORT', 'Campos del informe final incompatibles.')
    _require(report['outcome'] in OUTCOMES and isinstance(report['summary'], str)
             and 0 < len(report['summary']) <= MAX_SUMMARY_CHARS and report['summary'].strip(),
             'INVALID_REPORT', 'Resultado o resumen final incompatible.')
    rows = report['criteria']
    _require(isinstance(rows, list) and len(rows) == len(criteria),
             'INVALID_CRITERION', 'El informe debe declarar todos los criterios.')
    ids = set()
    for row in rows:
        _require(isinstance(row, dict) and set(row) == {'id', 'met', 'evidence'}
                 and type(row['id']) is int and 1 <= row['id'] <= len(criteria)
                 and row['id'] not in ids and type(row['met']) is bool
                 and isinstance(row['evidence'], str) and row['evidence'].strip()
                 and 0 < len(row['evidence']) <= _evidence_limit(criteria),
                 'INVALID_CRITERION', 'Criterio ausente, repetido o incompatible.')
        ids.add(row['id'])
    # Preserve contradictory declarations as declarations, never promote them.
    return {
        'report_sha256': hashlib.sha256(raw).hexdigest(),
        'declared_outcome': report['outcome'], 'summary': report['summary'],
        'criteria': sorted(rows, key=lambda row: row['id']),
        'all_criteria_declared_met': all(row['met'] for row in rows),
        'declaration_consistent': not (report['outcome'] == 'completed'
                                       and (not completed or not all(row['met'] for row in rows))),
        'verification': 'DECLARED_ONLY', 'acceptance': 'NOT_REVIEWED',
        'dependency_satisfied': False,
    }
