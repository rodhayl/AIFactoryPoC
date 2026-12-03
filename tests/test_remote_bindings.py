"""Existing Lifecycle merge with native-only Herdr inventory; no real agent calls."""
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path

import pytest

from orchestrator.config import Agent
from orchestrator.remote_bindings import BindingsMaintenance
from orchestrator.remote_bridge import RemoteBridgeError, load_config
from test_remote_lifecycle import machine, install, apply as lifecycle_apply  # noqa: F401


class NativeHerdr:
    def __init__(self, project):
        self.rows = {
            'existing': {'name':'existing','kind':'codex','cwd':str(project), 'pane_id':'p1','terminal_id':'t1','workspace_id':'w1',
                         'agent_status':'idle','agent_session':{'value':'thread1'}},
            'new-native': {'name':'new-native','kind':'codex','cwd':str(project),'pane_id':'p2','terminal_id':'t2','workspace_id':'w1',
                           'agent_status':'idle','agent_session':{'value':'thread2'}}}
        self.calls=[]; self.fail=False
    def agent_list(self):
        self.calls.append('list')
        if self.fail: raise RuntimeError('SECRET unavailable')
        return deepcopy(list(self.rows.values()))
    def agent_get(self, name): self.calls.append(('get',name)); return deepcopy(self.rows.get(name))
    def conversation_of(self, *args): raise AssertionError('New wizard must not use process fallback')
    def agent_prompt(self, *args): raise AssertionError('No prompt')
    def agent_start(self, *args): raise AssertionError('No agent start')


@pytest.fixture
def wizard(machine):
    m=machine
    m.local.agents['a2']=Agent('a2','a2','codex',(),{},('demo',))
    h=NativeHerdr(m.local.projects['demo'].path)
    return m,h


def helper(m,h,selection=None):
    return BindingsMaintenance(m.config, lifecycle=m.lifecycle(), herdr=h, binding_selection=selection)


def selected(m,h,*,dispatch=False,handoff=False):
    rows=helper(m,h).plan('bindings_inventory',release=m.tmp/'release1')['binding_inventory']['candidates']
    candidate=next(x for x in rows if x['agent_id']=='a2' and x['herdr_name']=='new-native')
    return [{'candidate_id':candidate['candidate_id'],'dispatch_enabled':dispatch,'handoff_confirmed':handoff}]


def run_plan(instance,action='add_bindings',release=None):
    plan=instance.plan(action,release=release)
    return instance.execute(action,release=release,expected_sha=plan['release']['sha'],expected_plan=plan['plan_token'],apply=True)


def test_inventory_native_identity_provenance_no_mutation_or_fallback(wizard):
    m,h=wizard; before=m.config.read_bytes()
    plan=helper(m,h).plan('bindings_inventory',release=m.tmp/'release1')
    assert m.config.read_bytes()==before and not m.unit.exists()
    rows=plan['binding_inventory']['candidates']
    assert any(x['existing'] for x in rows)
    assert all(x['identity_source']=='herdr_agent_session' for x in rows)
    assert all(x['phase']=='idle' for x in rows)
    assert not any(c[0]=='systemctl' and c[2] in ('start','stop') for c in m.calls)
    with pytest.raises(RemoteBridgeError,match='sólo lectura'):
        helper(m,h).execute('bindings_inventory',release=m.tmp/'release1',apply=True)


def test_native_identity_missing_preserves_registered_binding_and_other_options(wizard):
    m,h=wizard; h.rows['existing'].pop('agent_session')
    plan=helper(m,h).plan('bindings_inventory',release=m.tmp/'release1')
    rows=plan['binding_inventory']['candidates']
    old=next(x for x in rows if x['existing'])
    assert old['thread_id']=='thread1' and old['phase']=='unknown' and old['identity_source']=='configured_binding'
    assert 'native_identity_missing' in plan['binding_inventory']['diagnostics']
    assert any(x['thread_id']=='thread2' and not x['existing'] for x in rows)
    assert m.config.read_bytes()==m.initial


def test_wrong_kind_for_configured_alias_is_not_new_candidate(wizard):
    m,h=wizard
    h.rows={'orq-a2-demo':{**h.rows['new-native'],'name':'orq-a2-demo','kind':'different-provider'}}
    plan=helper(m,h).plan('bindings_inventory',release=m.tmp/'release1')
    assert all(x['existing'] for x in plan['binding_inventory']['candidates'])
    assert 'agent_kind_mismatch' in plan['binding_inventory']['diagnostics']


def test_failed_inventory_retains_existing_unknown_without_error_text(wizard):
    m,h=wizard; h.fail=True
    plan=helper(m,h).plan('bindings_inventory',release=m.tmp/'release1')
    assert all(x['existing'] and x['phase']=='unknown' for x in plan['binding_inventory']['candidates'])
    assert plan['binding_inventory']['diagnostics']==['herdr_unavailable']
    assert 'SECRET' not in json.dumps(plan)


def test_add_readonly_binding_preserves_original_permissions_and_uses_existing_lifecycle(wizard):
    m,h=wizard; selection=selected(m,h); old=load_config(m.config).bindings[0]
    result=run_plan(helper(m,h,selection),release=m.tmp/'release1')
    assert result['verified'] and result['action']=='add_bindings'
    cfg=load_config(m.config)
    assert cfg.bindings[0]==old and len(cfg.bindings)==2
    assert cfg.bindings[1].agent_id=='a2' and not cfg.bindings[1].dispatch_enabled and not cfg.bindings[1].handoff_confirmed
    assert Path(result['backup']).is_dir()


def test_adding_binding_keeps_installed_release_not_stale_profile_checkout(wizard):
    m,h=wizard; install(m)
    lifecycle_apply(m.lifecycle(),'update',release=m.tmp/'release2',expected_sha='2'*40)
    result=run_plan(helper(m,h,selected(m,h)),release=m.tmp/'release1')
    assert result['release']['sha']=='2'*40 and '/release2/' in m.unit.read_text()


def test_dispatch_requires_explicit_handoff_and_never_starts_native_agent(wizard):
    m,h=wizard
    with pytest.raises(RemoteBridgeError,match='relevo'):
        helper(m,h,selected(m,h,dispatch=True)).plan('add_bindings',release=m.tmp/'release1')
    result=run_plan(helper(m,h,selected(m,h,dispatch=True,handoff=True)),release=m.tmp/'release1')
    added=load_config(m.config).bindings[-1]
    assert added.dispatch_enabled and added.handoff_confirmed and 'dispatch' in added.operations


def test_changed_native_thread_since_selection_is_rejected_before_writes(wizard):
    m,h=wizard; selection=selected(m,h)
    h.rows['new-native']['agent_session']['value']='different-thread'
    with pytest.raises(RemoteBridgeError,match='destino observado cambió'):
        helper(m,h,selection).plan('add_bindings',release=m.tmp/'release1')
    assert m.config.read_bytes()==m.initial and not m.unit.exists()


def test_existing_binding_cannot_be_reselected_to_change_permissions(wizard):
    m,h=wizard
    plan=helper(m,h).plan('bindings_inventory',release=m.tmp/'release1')
    key=next(x['candidate_id'] for x in plan['binding_inventory']['candidates'] if x['existing'])
    with pytest.raises(RemoteBridgeError,match='ya existe'):
        helper(m,h,[{'candidate_id':key,'dispatch_enabled':True,'handoff_confirmed':True}]).plan('add_bindings',release=m.tmp/'release1')
    assert m.config.read_bytes()==m.initial


def test_added_binding_lost_start_reply_recovers_once_without_new_inventory(wizard):
    m,h=wizard;original=m.run;once=[True]
    def lost(argv):
        result=original(argv)
        if argv[:3]==['systemctl','--user','start'] and once[0]:
            once[0]=False
            raise RemoteBridgeError('lost reply after start','UNCERTAIN')
        return result
    m.run=lost
    with pytest.raises(RemoteBridgeError):run_plan(helper(m,h,selected(m,h)),release=m.tmp/'release1')
    assert len(load_config(m.config).bindings)==2 and m.active
    h.fail=True
    result=run_plan(helper(m,h),'review',release=m.tmp/'release1')
    assert result['verified'] and len(load_config(m.config).bindings)==2
    assert not [v for v in m.calls if v[:3]==['systemctl','--user','stop']], 'Recovery of an already-applied initial binding must not interrupt the running bridge'
    assert len([v for v in m.calls if v[:3]==['systemctl','--user','start']])==1


def test_binding_recovery_inactive_starts_without_stop_or_rewrite(wizard):
    m,h=wizard;original=m.run;once=[True]
    def failed(argv):
        if argv[:3]==['systemctl','--user','start'] and once[0]:
            once[0]=False;raise RemoteBridgeError('not started','UNCERTAIN')
        return original(argv)
    m.run=failed
    with pytest.raises(RemoteBridgeError):run_plan(helper(m,h,selected(m,h)),release=m.tmp/'release1')
    before=m.config.stat().st_mtime_ns
    result=run_plan(helper(m,h),'review',release=m.tmp/'release1')
    assert result['verified'] and m.active and before==m.config.stat().st_mtime_ns
    assert not [v for v in m.calls if v[:3]==['systemctl','--user','stop']]


def test_official_agent_field_identifies_kind_without_legacy_fields(wizard):
    """Retained Brain037: kind/agent_kind absent, agent=codex, exact native id."""
    m,h=wizard
    for row in h.rows.values():
        row.pop('kind')
        row['agent']='codex'
    before=m.config.read_bytes()
    plan=helper(m,h).plan('bindings_inventory',release=m.tmp/'release1')
    assert 'agent_kind_mismatch' not in plan['binding_inventory']['diagnostics']
    assert all(x['identity_source']=='herdr_agent_session' for x in plan['binding_inventory']['candidates'])
    assert any(x['thread_id']=='thread2' for x in plan['binding_inventory']['candidates'])
    assert m.config.read_bytes()==before and not m.unit.exists()


def test_official_agent_field_never_overrides_explicit_wrong_kind(wizard):
    m,h=wizard
    for row in h.rows.values():
        row['kind']='claude'
        row['agent']='codex'
    plan=helper(m,h).plan('bindings_inventory',release=m.tmp/'release1')
    assert 'agent_kind_mismatch' in plan['binding_inventory']['diagnostics']
    assert all(x['identity_source']=='configured_binding' for x in plan['binding_inventory']['candidates'])


def test_null_kind_does_not_hide_explicit_agent_kind(wizard):
    m,h=wizard
    for row in h.rows.values():
        row['kind']=None
        row['agent_kind']='claude'
        row['agent']='codex'
    plan=helper(m,h).plan('bindings_inventory',release=m.tmp/'release1')
    assert 'agent_kind_mismatch' in plan['binding_inventory']['diagnostics']
    assert all(x['identity_source']=='configured_binding' for x in plan['binding_inventory']['candidates'])
