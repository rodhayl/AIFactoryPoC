"""New side intents must participate in the existing drained-owner boundary."""
import json
import pytest

from orchestrator import continuation_messages as cm
from orchestrator.local_state_migration import _rows, StateMigrationError
from orchestrator.native_binding_migration import HandoverError
from test_native_binding_migration import migration, record


def insert(x, state='UNCERTAIN', corrupt=False):
    payload = {'dispatch_id':'old-dispatch', 'message_id':'continuation-test-001',
               'expected_observation_sha256':'c'*64, 'message_text':'Synthetic user response'}
    value = cm.ack(payload, state)
    if corrupt: value['message_state'] = 'DELIVERED' if state == 'BLOCKED' else 'BLOCKED'
    with x.journal.connection() as c:
        c.execute('INSERT INTO continuation_messages VALUES(?,?,?,?,?,?,?)',
                  (payload['message_id'], payload['dispatch_id'], 'c'*64, 'a'*64, 'd'*64,
                   state, cm.canonical(value).decode()))


@pytest.mark.parametrize('state', ['DELIVERED','BLOCKED'])
def test_resolved_transport_keeps_history_and_allows_drained_boundary(migration, state):
    x = migration
    insert(x, state)
    before = cm.journal_get(x.journal, 'continuation-test-001')
    _rows(x.journal.path, drained=True)
    record(x)
    assert cm.journal_get(x.journal, 'continuation-test-001') == before


@pytest.mark.parametrize('mode', ['uncertain','corrupt','mismatch'])
def test_uncertain_or_illegible_message_blocks_both_migrations(migration, mode):
    x = migration
    insert(x, 'UNCERTAIN' if mode == 'uncertain' else 'BLOCKED', corrupt=mode == 'mismatch')
    if mode == 'corrupt':
        with x.journal.connection() as c: c.execute("UPDATE continuation_messages SET result_json='invalid'")
    before = cm.journal_get(x.journal, 'continuation-test-001')
    with pytest.raises(StateMigrationError): _rows(x.journal.path, drained=True)
    with pytest.raises(HandoverError): record(x)
    assert cm.journal_get(x.journal, 'continuation-test-001') == before


def test_older_journal_without_optional_message_table_remains_compatible(migration):
    x = migration
    with x.journal.connection() as c: c.execute('DROP TABLE continuation_messages')
    _rows(x.journal.path, drained=True)
    record(x)
