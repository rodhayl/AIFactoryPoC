"""Validation of a terminal report and its observed turn identity."""

import hashlib
import json
import re

MAX_REPORT_BYTES = 200_000

MAX_CRITERIA = 100

MAX_SUMMARY_CHARS = 2000

TOTAL_EVIDENCE_CHARS = 7000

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
        report = json.loads(text, object_pairs_hook=unique, parse_constant=constant)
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
    final, seen = [], set()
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
    _require(len(final) == 1, 'FINAL_COUNT', 'Se requiere una única respuesta final del mismo turno.')
    return {
        **parse_execution_report(final[0].get('text'), criteria, completed=turn_status == 'completed'),
        'turn_id': turn_id, 'turn_status': turn_status, 'final_item_id': final[0]['id'],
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
