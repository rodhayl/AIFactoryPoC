"""Pure offline scoring contract; these rows are unit fixtures, not pilot evidence."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys

import pytest

from scripts.status_diagnosis_shadow import compare


def row(ordinal=1, facts='correct', gemma='correct', holdout=True):
    return {'ordinal': ordinal, 'case': f'c{ordinal}', 'holdout': holdout,
            'modes': {mode: {'rating': rating, 'elapsed_ms': ordinal, 'model_calls': int(mode == 'gemma')}
                      for mode, rating in [('direct', 'abstained'), ('facts', facts), ('gemma', gemma)]}}


def test_zero_eligible_cases_has_explicit_deficit_and_no_claim():
    report = compare([])
    assert report['actual_cases'] == report['holdout'] == 0 and report['short_of_10'] == 10
    assert report['additional_correct_in_holdout'] == report['regressions_in_holdout'] == 0
    assert report['supplied_case_details'] == []
    for stats in report['modes'].values():
        assert stats['p50_ms'] is stats['p95_ms'] is None and stats['model_calls'] == 0
        for metric in stats['human_observations'].values():
            assert metric['status'] == 'not_measured' and metric['total'] is None
    assert report['promotion'] == 'manual_only_no_live_benefit_inferred'


def test_old_rows_retained_no_metrics_imputed_and_p95_only_with_twenty():
    report = compare([row()])
    assert report['modes']['facts']['correct'] == 1 and report['modes']['gemma']['p50_ms'] == 1
    assert report['modes']['facts']['p95_ms'] is None
    assert report['supplied_case_details'][0]['reference'] is None
    assert report['supplied_case_details'][0]['modes']['facts']['action'] is None
    assert report['modes']['facts']['human_observations']['clarifications']['not_measured_cases'] == 1
    assert compare([row(i) for i in range(1, 21)])['modes']['facts']['p95_ms'] == 19
    with pytest.raises(ValueError):
        compare([row(i) for i in range(1, 22)])


def test_holdout_separates_error_from_abstention_and_excludes_adjustment_cases():
    rows = [row(1, 'abstained', 'correct'), row(2, 'correct', 'wrong'), row(3, 'correct', 'abstained'),
            row(4, 'correct', 'unscored'), row(5, 'correct', 'wrong', False), row(6, 'wrong', 'correct', False)]
    report = compare(rows)
    assert report['holdout'] == 4 and report['additional_correct_in_holdout'] == 1
    assert report['regressions_in_holdout'] == report['abstention_regressions_in_holdout'] == 1
    assert report['assessment_basis'] == 'operator_supplied_not_independently_verified'


def test_optional_supplied_references_and_observed_effect_remain_traceable():
    first, second = row(), row(2)
    first['reference'] = 'ref-case-1'
    first['modes']['gemma'].update(action='review_evidence', evidence=['sample-1','sample-2'],
        human_effect={'basis':'observed','record_ref':'human-1','operator_ms':0, 'clarifications':None})
    second['modes']['gemma']['human_effect'] = {'basis':'observed','record_ref':'human-2','operator_ms':4000,'clarifications':1}
    before = deepcopy([first, second])
    report = compare([first, second])
    assert [first, second] == before
    provided = report['supplied_case_details'][0]
    assert provided['reference'] == 'ref-case-1' and provided['modes']['gemma']['evidence'] == ['sample-1','sample-2']
    observations = report['modes']['gemma']['human_observations']
    assert observations['operator_ms'] == dict(measured_cases=2, not_measured_cases=0, total=4000, status='provided')
    assert observations['clarifications'] == dict(measured_cases=1, not_measured_cases=1, total=1, status='provided_partial')
    assert report['human_effect_basis'] == 'provided_observations_not_causal_savings'
    assert 'saved_ms' not in json.dumps(report)


@pytest.mark.parametrize('field,value', [
    ('action','run_shell'), ('evidence',['https://private.invalid/report']),
    ('evidence',['sample-1']*2), ('evidence',['sample-'+str(i) for i in range(6)]),
    ('evidence','free text'), ('evidence',['a@example.invalid']),
    ('evidence',['/private/session']), ('evidence',['token=do-not-export']),
])
def test_optional_fields_reject_free_text_and_out_of_catalog_values(field, value):
    case = row(); case['modes']['gemma'][field] = value
    with pytest.raises(ValueError): compare([case])


@pytest.mark.parametrize('change', [
    {'basis':'estimated'}, {'operator_ms':-1}, {'operator_ms':True},
    {'operator_ms':float('inf')}, {'clarifications':0.5},
    {'clarifications':True}, {'record_ref':'https://private.invalid'},
    {'operator_ms':None,'clarifications':None}, {'minutes_saved':4},
])
def test_human_effect_rejects_estimates_invalid_values_and_imputed_savings(change):
    case = row()
    case['modes']['gemma']['human_effect'] = dict(basis='observed', record_ref='human-1', operator_ms=200, clarifications=0) | change
    with pytest.raises(ValueError): compare([case])


def test_limit_order_identity_and_call_contract_remain_enforced():
    for cases in ([row(), row()], [row(2)], [row() | {'extra': 'unsupported'}],
                  [row() | {'case':'x'*65536}], [row() | {'case':'una nota privada'}],
                  [row() | {'reference':'free text'}]):
        with pytest.raises(ValueError): compare(cases)
    for mode, calls in [('direct',1), ('facts',1), ('gemma',3)]:
        case = row(); case['modes'][mode]['model_calls'] = calls
        with pytest.raises(ValueError): compare([case])
    case = row(); case['modes']['gemma']['model_calls'] = 2
    assert compare([case])['modes']['gemma']['model_calls'] == 2


def test_cli_empty_input_and_file_bound(tmp_path):
    script = Path(__file__).resolve().parents[1] / 'scripts/status_diagnosis_shadow.py'
    source = tmp_path / 'empty.jsonl'; source.write_text('')
    completed = subprocess.run([sys.executable, str(script), str(source)], capture_output=True, text=True)
    assert completed.returncode == 0 and json.loads(completed.stdout)['actual_cases'] == 0
    source.write_text(' '*65537)
    too_big = subprocess.run([sys.executable, str(script), str(source)], capture_output=True, text=True)
    assert too_big.returncode != 0 and 'demasiado grande' in too_big.stderr
