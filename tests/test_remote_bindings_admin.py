import time
import pytest
from orchestrator.remote_machines import RemoteMachineError
from test_remote_admin_ssh import admin, prepare, apply

SELECTION=[{'candidate_id':'a'*64,'dispatch_enabled':False,'handoff_confirmed':False}]


def bindings_setup(admin):
    admin.manager.cfg.remote_admin['machine']['actions'] += ['bindings_inventory','add_bindings']
    original=admin.transport.call
    def call(profile,request):
        result=original(profile,request);result['component']='bindings'
        if request['action']=='bindings_inventory':
            result['binding_inventory']={'observed_at':time.time(),'diagnostics':[], 'private':'SECRET',
                'candidates':[{'candidate_id':'a'*64,'project_id':'demo','agent_id':'other','thread_id':'thread-other',
                               'backend':'control','herdr_name':'','identity_source':'control_source','phase':'control_channel','existing':False,'raw':'SECRET'}]}
        else:result['bindings'].append({'project_id':'demo','agent_id':'other','thread_id':'thread-other','backend':'control',
                            'dispatch_enabled':False,'operations':['status','results']})
        return result
    admin.transport.call=call


def test_inventory_is_readonly_without_pause_and_sanitizes_candidates(admin):
    bindings_setup(admin)
    with admin.store.connect() as c:
        machine=admin.store.machine('machine',c);machine['status']='ready';admin.store.put(machine,c)
    rec=prepare(admin,'bindings_inventory')
    assert rec['phase']=='prepared' and rec['plan']['binding_inventory']['candidates'][0]['herdr_name']==''
    assert 'SECRET' not in str(rec) and admin.manager.get_machine('machine')['status']=='ready'


def test_add_readonly_binding_does_not_grant_dispatch_and_recovery_retains_selection(admin):
    bindings_setup(admin)
    rec=admin.prepare('machine','add_bindings',admin.manager.get_machine('machine')['revision'],'bindings-request-001','owner',binding_selection=SELECTION)
    assert rec['phase']=='prepared' and rec['binding_selection']==SELECTION
    assert rec['plan']['bindings'][-1]['agent_id']=='other' and not rec['plan']['bindings'][-1]['dispatch_enabled']
    admin.transport.fail=True;assert apply(admin,rec)['phase']=='uncertain'
    admin.transport.fail=False
    recovery=prepare(admin,'review',key='bindings-recovery-01')
    assert recovery['binding_selection']==SELECTION
    assert apply(admin,recovery)['phase']=='applied'


def test_add_selection_is_bound_and_dispatch_requires_explicit_handoff(admin):
    bindings_setup(admin)
    revision=admin.manager.get_machine('machine')['revision']
    with pytest.raises(RemoteMachineError):admin.prepare('machine','add_bindings',revision,'bindings-request-001','owner',binding_selection=[{**SELECTION[0],'dispatch_enabled':True}])
    assert not admin.transport.calls
    rec=admin.prepare('machine','add_bindings',revision,'bindings-request-001','owner',binding_selection=SELECTION)
    with pytest.raises(RemoteMachineError):admin.prepare('machine','add_bindings',revision,rec['id'],'owner',binding_selection=[{**SELECTION[0],'candidate_id':'b'*64}])
