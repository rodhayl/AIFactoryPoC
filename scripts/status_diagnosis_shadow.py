#!/usr/bin/env python3
"""Summarize supplied offline observations. No model, network or agent calls.

The original row format remains valid. Optional row `reference` and per-mode
`evidence` are pseudonymous identifiers only, never URLs, quotations or private
logs. Optional `action` uses ACTIONS below. Optional `human_effect` has exactly
basis='observed', record_ref, operator_ms, clarifications; either measurement may
be null. They describe an actual recorded interaction, not estimated savings.
The script cannot verify the labels, independence, provenance or causality.
"""
import argparse
import json
import math
import re
import statistics
from pathlib import Path

MODES = ('direct', 'facts', 'gemma')
RATINGS = {'correct', 'wrong', 'abstained', 'unscored'}
ACTIONS = {'wait', 'verify_receipt', 'review_evidence', 'reuse_result', 'review_remaining', 'ask_permission', 'none'}
MAX_BYTES = 65536
TOKEN = re.compile(r'[A-Za-z][A-Za-z0-9_-]{0,63}')
CASE_TOKEN = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}')


def _number(value):
    return type(value) in (int, float) and 0 <= value <= 2**53 - 1 and math.isfinite(value)


def _reference(value):
    # Identifiers must be anonymized by the person producing the input. Shape
    # validation is not a guarantee against secrets disguised as identifiers.
    return isinstance(value, str) and TOKEN.fullmatch(value) is not None


def _details(row):
    if 'reference' in row and not _reference(row['reference']):
        raise ValueError('La referencia debe ser un identificador seudónimo, no contenido privado')
    detail = {'case': row['case'], 'holdout': row['holdout'], 'reference': row.get('reference'), 'modes': {}}
    for mode in MODES:
        value = row['modes'][mode]
        action = value.get('action')
        evidence = value.get('evidence')
        human = value.get('human_effect')
        if 'action' in value and (not isinstance(action, str) or action not in ACTIONS):
            raise ValueError('Acción fuera del catálogo')
        if 'evidence' in value and (not isinstance(evidence, list) or len(evidence) > 5
                or not all(_reference(ref) for ref in evidence) or len(set(evidence)) != len(evidence)):
            raise ValueError('Evidencia: hasta cinco referencias seudónimas distintas, sin texto libre')
        if 'human_effect' in value:
            if (not isinstance(human, dict) or set(human) != {'basis', 'record_ref', 'operator_ms', 'clarifications'}
                    or human['basis'] != 'observed' or not _reference(human['record_ref'])
                    or (human['operator_ms'] is not None and not _number(human['operator_ms']))
                    or (human['clarifications'] is not None and
                        (type(human['clarifications']) is not int or not 0 <= human['clarifications'] <= 2**31 - 1))
                    or all(human[name] is None for name in ('operator_ms', 'clarifications'))):
                raise ValueError('Efecto humano: sólo medidas observadas; null para lo no medido, sin estimaciones')
        detail['modes'][mode] = {'rating': value['rating'], 'action': action, 'evidence': evidence, 'human_effect': human}
    return detail


def compare(rows):
    if not isinstance(rows, list) or not 0 <= len(rows) <= 20:
        raise ValueError('Se admiten 0–20 casos; no rellenes casos inexistentes.')
    if len(json.dumps(rows, ensure_ascii=False).encode()) > MAX_BYTES:
        raise ValueError('Archivo de calificaciones demasiado grande')
    ids = set()
    out = {mode: {rating: 0 for rating in RATINGS} | {'ms': [], 'model_calls': 0} for mode in MODES}
    details = []
    extra = regressions = abstention_regressions = 0
    for ordinal, row in enumerate(rows, 1):
        required = {'ordinal', 'case', 'holdout', 'modes'}
        if (not isinstance(row, dict) or not required <= set(row) <= required | {'reference'}
                or type(row['ordinal']) is not int or row['ordinal'] != ordinal
                or not isinstance(row['case'], str) or not CASE_TOKEN.fullmatch(row['case']) or row['case'] in ids
                or type(row['holdout']) is not bool or not isinstance(row['modes'], dict)
                or set(row['modes']) != set(MODES)):
            raise ValueError('Fila incompleta, repetida o fuera de orden')
        ids.add(row['case'])
        for mode, stats in out.items():
            value = row['modes'][mode]
            required = {'rating', 'elapsed_ms', 'model_calls'}
            if (not isinstance(value, dict) or not required <= set(value) <= required | {'action', 'evidence', 'human_effect'}
                    or not isinstance(value['rating'], str) or value['rating'] not in RATINGS
                    or not _number(value['elapsed_ms']) or type(value['model_calls']) is not int
                    or value['model_calls'] not in (0, 1, 2) or (mode != 'gemma' and value['model_calls'])):
                raise ValueError('Medida de piloto inválida')
            stats[value['rating']] += 1
            stats['ms'].append(value['elapsed_ms'])
            stats['model_calls'] += value['model_calls']
        details.append(_details(row))
        facts, gemma = (row['modes'][mode]['rating'] for mode in ('facts', 'gemma'))
        extra += int(row['holdout'] and facts in ('abstained', 'wrong') and gemma == 'correct')
        regressions += int(row['holdout'] and facts == 'correct' and gemma == 'wrong')
        abstention_regressions += int(row['holdout'] and facts == 'correct' and gemma == 'abstained')
    for mode, stats in out.items():
        times = sorted(stats.pop('ms'))
        stats['p50_ms'] = statistics.median(times) if times else None
        stats['p95_ms'] = times[math.ceil(len(times) * .95) - 1] if len(times) >= 20 else None
        stats['human_observations'] = {}
        for metric in ('operator_ms', 'clarifications'):
            measured = [(r['modes'][mode]['human_effect'] or {}).get(metric) for r in details]
            values = [n for n in measured if n is not None]
            stats['human_observations'][metric] = {
                'measured_cases': len(values), 'not_measured_cases': len(rows) - len(values),
                'total': sum(values) if values else None,
                'status': 'not_measured' if not values else 'provided_partial' if len(values) < len(rows) else 'provided',
            }
    return {'actual_cases': len(rows), 'short_of_10': max(0, 10-len(rows)),
            'holdout': sum(row['holdout'] for row in rows), 'modes': out,
            'additional_correct_in_holdout': extra, 'regressions_in_holdout': regressions,
            'abstention_regressions_in_holdout': abstention_regressions,
            'supplied_case_details': details,
            'assessment_basis': 'operator_supplied_not_independently_verified',
            'human_effect_basis': 'provided_observations_not_causal_savings',
            'promotion': 'manual_only_no_live_benefit_inferred'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('labelled_jsonl', type=Path)
    args = parser.parse_args()
    if args.labelled_jsonl.stat().st_size > MAX_BYTES:
        parser.error('Archivo de calificaciones demasiado grande')
    try:
        print(json.dumps(compare([json.loads(line) for line in args.labelled_jsonl.read_text().splitlines() if line.strip()]), ensure_ascii=False))
    except (KeyError, TypeError, ValueError) as exc:
        parser.error(str(exc))
