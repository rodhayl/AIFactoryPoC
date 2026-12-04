"""Independent native contract tests: in-memory fixtures, no agent or network."""
import copy
import hashlib
import json

import pytest

from orchestrator.native_agent_contract import (
    NativeContractError, generic_output_schema, generic_prompt,
    parse_native_report, parse_start_response,
)


CRITERIA = ['Install the application', 'Preserve existing data']


def report(**overrides):
    return dict(outcome='completed', summary='Installed; prior data preserved.',
                criteria=[{'id': 1, 'met': True, 'evidence': 'Install log'},
                          {'id': 2, 'met': True, 'evidence': 'Data checksum'}], **overrides)


def items(body=None, turn='turn-original', phase='final_answer'):
    body = report() if body is None else body
    text = body if isinstance(body, str) else json.dumps(body)
    return [{'turnId': turn, 'item': {'id': 'item-final', 'type': 'agentMessage',
                                    'phase': phase, 'text': text}}]


def test_prompt_is_functional_not_coordinator_protocol():
    prompt = generic_prompt('Install the requested correction.', CRITERIA)
    assert 'Install the requested correction.' in prompt
    assert all(c in prompt for c in CRITERIA)
    for token in ('AIOrchestrator', '[ORQ', 'nonce', 'job_id', '.orq', 'clarification_io', 'HMAC'):
        assert token not in prompt
    assert 'respuesta final' in prompt and 'sin escribir un archivo de coordinación' in prompt


def test_schema_uses_only_functional_fields_and_does_not_mutate_inputs():
    before = list(CRITERIA)
    schema = generic_output_schema(CRITERIA)
    assert schema['required'] == ['outcome', 'summary', 'criteria']
    assert schema['additionalProperties'] is False
    assert schema['properties']['criteria']['items']['properties']['id']['enum'] == [1, 2]
    schema['properties']['criteria']['items']['properties']['id']['enum'].append(3)
    assert generic_output_schema(CRITERIA)['properties']['criteria']['items']['properties']['id']['enum'] == [1, 2]
    assert CRITERIA == before


@pytest.mark.parametrize('criteria', [None, [], [''], ['   '], [1], 'not a list'])
def test_invalid_functional_criteria_rejected(criteria):
    with pytest.raises(NativeContractError): generic_prompt('Task', criteria)
    with pytest.raises(NativeContractError): generic_output_schema(criteria)


def test_start_ack_retains_native_identity_and_no_completion_verdict():
    result = parse_start_response({'turn': {'id': 'native-123', 'status': 'inProgress'}}, 'thread-123')
    assert result == {'thread_id': 'thread-123', 'turn_id': 'native-123', 'turn_status': 'inProgress'}
    assert not any(k in result for k in ('success', 'acceptance', 'met'))


@pytest.mark.parametrize('response', [None, {}, {'turn': {}}, {'turn': {'id': '', 'status': 'inProgress'}},
    {'turn': {'id': 'turn-1', 'status': 'idle'}}, {'turn': {'id': 'turn-1', 'status': []}},
    {'threadId': 'wrong', 'turn': {'id': 'turn-1', 'status': 'inProgress'}},
    {'thread': {'id': 'wrong'}, 'turn': {'id': 'turn-1', 'status': 'inProgress'}},
    {'turn': {'id': 'turn-1', 'status': 'inProgress', 'threadId': 'wrong'}}])
def test_start_rejects_invalid_ack_or_cross_thread(response):
    with pytest.raises(NativeContractError): parse_start_response(response, 'thread-123')


def test_completed_report_remains_a_declaration_not_acceptance():
    body = items(); before = copy.deepcopy(body)
    value = parse_native_report('turn-original', 'completed', body, CRITERIA)
    assert value['declared_outcome'] == 'completed' and value['all_criteria_declared_met']
    assert value['verification'] == 'DECLARED_ONLY' and value['acceptance'] == 'NOT_REVIEWED'
    assert value['dependency_satisfied'] is False
    assert value['declaration_consistent'] is True and len(value['report_sha256']) == 64
    assert 'success' not in value and 'technical_status' not in value
    assert body == before


@pytest.mark.parametrize('status', ['failed', 'interrupted'])
def test_terminal_native_failure_cannot_be_hidden_by_success_declaration(status):
    value = parse_native_report('turn-original', status, items(), CRITERIA)
    assert value['turn_status'] == status and value['declaration_consistent'] is False
    assert value['acceptance'] == 'NOT_REVIEWED' and not value['dependency_satisfied']


def test_completed_turn_with_unmet_criterion_is_not_objective_success():
    body = report(); body['criteria'][1]['met'] = False
    value = parse_native_report('turn-original', 'completed', items(body), CRITERIA)
    assert not value['all_criteria_declared_met'] and not value['declaration_consistent']


@pytest.mark.parametrize('outcome', ['failed', 'blocked'])
def test_normal_turn_completion_preserves_business_failure_or_block(outcome):
    body = report(); body['outcome'] = outcome; body['criteria'][1]['met'] = False
    value = parse_native_report('turn-original', 'completed', items(body), CRITERIA)
    assert value['declared_outcome'] == outcome and not value['all_criteria_declared_met']


@pytest.mark.parametrize('phase', ['commentary', 'partial_answer', 'unspecified'])
def test_no_fallback_from_commentary_or_visible_capture(phase):
    with pytest.raises(NativeContractError, match='única respuesta final'):
        parse_native_report('turn-original', 'completed', items(phase=phase), CRITERIA)


def test_all_items_must_belong_to_retained_turn_even_ignored_tool_items():
    body = items(); body.append({'turnId': 'other', 'item': {'id': 'tool-1', 'type': 'commandExecution'}})
    with pytest.raises(NativeContractError, match='otro turno'):
        parse_native_report('turn-original', 'completed', body, CRITERIA)


def test_raw_item_without_observed_turn_envelope_rejected():
    with pytest.raises(NativeContractError, match='correlación'):
        parse_native_report('turn-original', 'completed', [items()[0]['item']], CRITERIA)


def test_two_final_answers_not_silently_picked_latest():
    body = items() + items(); body[-1]['item']['id'] = 'other-final'
    with pytest.raises(NativeContractError, match='única respuesta final'):
        parse_native_report('turn-original', 'completed', body, CRITERIA)


def test_duplicate_native_item_rejected_until_pagination_reconciled():
    with pytest.raises(NativeContractError, match='duplicado'):
        parse_native_report('turn-original', 'completed', items() + items(), CRITERIA)


def test_report_before_native_terminal_does_not_close():
    with pytest.raises(NativeContractError, match='terminal'):
        parse_native_report('turn-original', 'inProgress', items(), CRITERIA)


@pytest.mark.parametrize('body', [
    '```json\n{}\n```', '{"outcome":"completed","outcome":"failed","summary":"x","criteria":[]}',
    '{"outcome":NaN,"summary":"x","criteria":[]}', '[]', 'null',
])
def test_ambiguous_or_non_json_report_not_interpreted(body):
    with pytest.raises(NativeContractError):
        parse_native_report('turn-original', 'completed', items(body), CRITERIA)


@pytest.mark.parametrize('mutation', [
    lambda body: body.update(extra='not allowed'),
    lambda body: body.update(criteria=[]),
    lambda body: body['criteria'][1].update(id=1),
    lambda body: body['criteria'][0].update(id=True),
    lambda body: body['criteria'][0].update(met='true'),
    lambda body: body['criteria'][0].update(evidence=''),
    lambda body: body['criteria'][0].update(evidence=' '),
    lambda body: body['criteria'][0].update(extra='x'),
    lambda body: body.update(summary=''),
    lambda body: body.update(outcome='accepted'),
])
def test_report_schema_exact_and_every_criterion_accounted_for(mutation):
    body = report(); mutation(body)
    with pytest.raises(NativeContractError):
        parse_native_report('turn-original', 'completed', items(body), CRITERIA)


def test_report_can_be_reordered_without_relabeling_criteria():
    body = report(); body['criteria'].reverse()
    value = parse_native_report('turn-original', 'completed', items(body), CRITERIA)
    assert [row['id'] for row in value['criteria']] == [1, 2]
    assert value['criteria'][0]['evidence'] == 'Install log'


def test_untrusted_report_errors_do_not_leak_output():
    secret = 'do-not-print-this-private-value'
    body = report(); body['summary'] = secret; body['criteria'][0]['met'] = secret
    with pytest.raises(NativeContractError) as caught:
        parse_native_report('turn-original', 'completed', items(body), CRITERIA)
    assert secret not in str(caught.value)


def test_report_budget_schema_and_prompt_are_consistent():
    criteria = ['criterion'] * 100
    schema = generic_output_schema(criteria)
    assert schema['properties']['summary']['maxLength'] == 2000
    assert schema['properties']['criteria']['items']['properties']['evidence']['maxLength'] == 70
    prompt = generic_prompt('Task', criteria)
    assert '2000 caracteres' in prompt and '70 caracteres' in prompt
    with pytest.raises(NativeContractError): generic_output_schema(['criterion'] * 101)


def test_unicode_worst_case_report_fits_actual_wrapper_evidence_budget():
    from orchestrator.control import canonical
    criteria = ['criterion'] * 100
    body = {'outcome': 'completed', 'summary': '\U0001f600'*2000,
            'criteria': [{'id': i, 'met': True, 'evidence': '\U0001f600'*70} for i in range(1,101)]}
    declaration = parse_native_report('turn-original', 'completed', items(body), criteria)
    content = canonical({'source':'native_agent_report','thread_id':'x'*128,'turn_id':'y'*128,
        'turn_status':'completed','report':declaration,
        'criteria_verification':'DECLARED_NOT_INDEPENDENTLY_VERIFIED','acceptance':'NOT_REVIEWED'}).decode()
    assert len(content.encode()) < 128000
    result = {'dispatch_id':'z'*128,'technical_status':'succeeded','phase':'validated_native_report',
        'summary':declaration['summary'],'acceptance':'NOT_INFERRED','cursor':'','has_more':False,
        'evidence':[{'id':'native:'+'x'*128,'kind':'result','sha256':'0'*64,'content':content}]}
    assert len(canonical(result)) < 200000


@pytest.mark.parametrize('field', ['summary', 'evidence'])
def test_over_budget_final_is_rejected_not_truncated(field):
    body = report()
    if field == 'summary': body['summary'] = 'x'*2001
    else: body['criteria'][0]['evidence'] = 'x'*3501
    with pytest.raises(NativeContractError): parse_native_report('turn-original', 'completed', items(body), CRITERIA)


def test_completed_unphased_json_fence_keeps_original_hash():
    body = items(phase=None)
    original = "```json\n" + body[0]['item']['text'] + "\n```"
    body[0]['item']['text'] = original
    report = parse_native_report('turn-original', 'completed', body, CRITERIA)
    assert report['final_selection'] == 'completed_unphased_message'
    assert report['report_sha256'] == hashlib.sha256(original.encode()).hexdigest()
    assert report['acceptance'] == 'NOT_REVIEWED' and not report['dependency_satisfied']


@pytest.mark.parametrize('status', ['inProgress', 'failed', 'interrupted'])
def test_unphased_report_requires_completed_turn(status):
    with pytest.raises(NativeContractError):
        parse_native_report('turn-original', status, items(phase=None), CRITERIA)


def test_two_unphased_reports_are_ambiguous():
    body = items(phase=None) + items(phase=None)
    body[1]['item']['id'] = 'another-message'
    with pytest.raises(NativeContractError, match='única respuesta final'):
        parse_native_report('turn-original', 'completed', body, CRITERIA)


@pytest.mark.parametrize('wrapper', ['prefix', 'suffix', 'two_fences'])
def test_json_fence_does_not_extract_from_prose_or_multiple_reports(wrapper):
    body = items(phase=None)
    fenced = '```json\n'+body[0]['item']['text']+'\n```'
    body[0]['item']['text'] = {'prefix':'Done: '+fenced, 'suffix':fenced+' Done', 'two_fences':fenced+'\n'+fenced}[wrapper]
    with pytest.raises(NativeContractError):
        parse_native_report('turn-original', 'completed', body, CRITERIA)
