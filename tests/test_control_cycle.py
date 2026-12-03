"""F2 adapter tests. Local Git fixture only, never the configured Trading checkout."""
from dataclasses import replace
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from orchestrator.config import Project
from orchestrator.db import DB
from orchestrator.bridge_manager import Bridge, Ownership, BridgeError
from orchestrator.control_reader import ControlReader, ReaderConfig, ReaderError, parse_config, canonical
from orchestrator.control_cycle import ControlCycles, reader_exclusion

BRANCH = 'fix/pipeline-maintainability-20261027'
CONTROL = 'docs/coordination/TRADING_LINUX_CONTROL.md'


def git(repo, *args):
    result = subprocess.run(['git', '-C', str(repo), *args], capture_output=True, check=True)
    return result.stdout.decode().strip()


@pytest.fixture
def native(tmp_path):
    source = os.environ.get('CONTROL_READER_FIXTURE')
    if not source:
        pytest.skip('Native integration requires the separately pinned, unmodified published reader')
    script = Path(source)
    assert script.is_file()
    bare, writer, checkout = (tmp_path / x for x in ('remote.git', 'writer', 'checkout'))
    git(tmp_path, 'init', '--bare', str(bare))
    git(tmp_path, 'init', '-b', BRANCH, str(writer))
    git(writer, 'config', 'user.name', 'AIO infrastructure fixture')
    git(writer, 'config', 'user.email', 'fixture@example.invalid')
    git(writer, 'remote', 'add', 'origin', str(bare))
    def publish(body=None):
        if body is not None:
            path = writer / CONTROL
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
            git(writer, 'add', CONTROL)
        git(writer, 'commit', '--allow-empty', '-m', 'Infrastructure fixture only')
        git(writer, 'push', 'origin', 'HEAD:refs/heads/' + BRANCH)
        return git(writer, 'rev-parse', 'HEAD')
    initial = publish(b'CONTROL infrastructure fixture A. No Trading execution.\n')
    git(tmp_path, 'clone', '--branch', BRANCH, str(bare), str(checkout))
    spec = ReaderConfig(str(script), hashlib.sha256(script.read_bytes()).hexdigest(), sys.executable,
                        'existing-owner', 'local-test:' + str(bare), True)
    project = Project('fixture', 'Infrastructure fixture', checkout, 'control',
                      checkout / '.git/trading-linux-control-reader-v1/state.json',
                      control_followup_source='native', control_followup_owner=spec.executor_id, control_reader=spec)
    bridge = Bridge('fixture', 'origin', str(bare), BRANCH, CONTROL, spec.source,
                    'f2a580ec-6483-5818-bdf1-f6538e00cb20', '/unused-codex',
                    'control-event-bridge.wait.lock', 'control-event-bridge-v1', initial, True)
    cfg = SimpleNamespace(projects={'fixture': project}, bridges={'fixture': bridge},
                          inbound_sources={'native': SimpleNamespace(project_id='fixture', expected_source=spec.source, enabled=True)})
    db = DB(tmp_path / 'app.sqlite')
    calls = []
    def runner(args, **kwargs):
        calls.append(args)
        return subprocess.run(args, **kwargs)
    def reader_factory(p, c, **kwargs):
        return ControlReader(p, c, local_test_remote=bare, runner=runner, **kwargs)
    cycles = ControlCycles(db, cfg, reader_factory=reader_factory)
    reader = reader_factory(project, spec)
    guard_calls = []
    def guard():
        guard_calls.append(True)
    def act(kind, **fields):
        v = cycles.view('fixture')
        return cycles.action('fixture', kind, fields, revision=v['revision'], fingerprint=v['fingerprint'], guard=guard)
    return SimpleNamespace(**locals())


def observed(n):
    return n.cycles.observe('fixture', guard=n.guard, force=True)


def accept(n, value=None):
    r = value or observed(n)
    return n.act('accept', control_sha256=r['control_sha256'], control_commit=r['control_commit'])


def finish_fields(n, accepted):
    path = n.tmp_path / ('report-' + accepted['control_sha256'] + '.txt')
    path.write_bytes(b'Completed isolated infrastructure assignment. No project/business outcome.\n')
    return dict(control_sha256=accepted['control_sha256'], acceptance_id=accepted['acceptance']['id'],
                receipt_sha256=hashlib.sha256(path.read_bytes()).hexdigest(), receipt_file=str(path),
                whole_assignment_completed=True)


def test_native_complete_cycle_same_bytes_no_relaunch(native):
    n = native
    first = observed(n)
    assert first['status'] == 'NEW'
    accepted = accept(n, first)
    assert accepted['accepted_now']
    n.publish()  # Different commit, identical bytes: same acceptance, no new work.
    same = observed(n)
    assert same['acceptance']['id'] == accepted['acceptance']['id']
    assert same['control_sha256'] == first['control_sha256']
    result = n.act('finish', **finish_fields(n, accepted))
    assert result['status'] == 'FINISHED'
    assert observed(n)['status'] == 'NO_CHANGE'
    assert not n.db.rows('SELECT * FROM jobs')
    assert not n.db.rows('SELECT * FROM reservations')
    assert len(n.db.rows('SELECT * FROM control_cycle_operations')) == 2


def test_native_successor_keeps_old_pending_and_finish_is_exact(native):
    old = accept(native)
    native.publish(b'CONTROL infrastructure fixture B. Preserve unfinished A.\n')
    new = observed(native)
    assert new['status'] == 'NEW' and new['pending'][0]['acceptance_id'] == old['acceptance']['id']
    accepted_new = accept(native, new)
    assert len(accepted_new['pending']) == 2
    native.act('finish', **finish_fields(native, accepted_new))
    current = observed(native)
    assert current['completed'] and current['status'] == 'ACCEPTED_PENDING'
    assert [p['acceptance_id'] for p in current['pending']] == [old['acceptance']['id']]
    native.act('finish', **finish_fields(native, old))
    assert observed(native)['status'] == 'NO_CHANGE'


def test_native_other_pending_owner_blocks_accept_even_new(native):
    first = observed(native)
    other = ControlReader(native.project, replace(native.spec, executor_id='other-owner'),
                          local_test_remote=native.bare)
    other.invoke('accept', control_sha256=first['control_sha256'], control_commit=first['control_commit'])
    native.publish(b'CONTROL new fixture while another owner has unfinished effects.\n')
    new = observed(native)
    assert new['status'] == 'NEW'
    with pytest.raises(ReaderError, match='otro propietario'):
        accept(native, new)
    assert not native.db.rows('SELECT * FROM control_cycle_operations')


def test_native_changed_control_between_view_and_accept(native):
    first = observed(native)
    native.publish(b'CONTROL changed after observation.\n')
    with pytest.raises(ReaderError, match='cambió'):
        accept(native, first)
    assert not native.db.rows('SELECT * FROM control_cycle_operations')


@pytest.mark.parametrize('kind', ['accept', 'finish'])
def test_lost_native_response_reconciles_without_repeating_effect(native, kind):
    n = native
    first = observed(n)
    if kind == 'accept':
        fields = dict(control_sha256=first['control_sha256'], control_commit=first['control_commit'])
    else:
        fields = finish_fields(n, accept(n, first))
    normal = n.cycles.reader_factory
    effect_calls = []
    def factory(p, cfg, **kw):
        reader = normal(p, cfg, **kw)
        invoke = reader.invoke
        def lost(command='check', **fields):
            if command == kind:
                effect_calls.append(command)
                invoke(command, **fields)
                raise ReaderError('Lost response after authentic native effect')
            return invoke(command, **fields)
        reader.invoke = lost
        return reader
    n.cycles.reader_factory = factory
    with pytest.raises(ReaderError, match='Lost response'):
        n.act(kind, **fields)
    assert n.db.one('SELECT state FROM control_cycle_operations WHERE kind=?', (kind,))[0] == 'uncertain'
    # Restart adapter, preserve same DB/state; check authentic snapshots, not a timeout/ACK.
    n.cycles = ControlCycles(n.db, n.cfg, reader_factory=normal)
    n.cycles.observe('fixture', guard=n.guard, force=True)
    assert n.db.one('SELECT state FROM control_cycle_operations WHERE kind=?', (kind,))[0] == 'done'
    v = n.cycles.view('fixture')
    result = n.cycles.action('fixture', kind, fields, revision=-999, fingerprint=v['fingerprint'], guard=n.guard)
    assert result['reconciled']
    assert effect_calls == [kind]


def test_native_double_post_same_acceptance_no_second_call(native):
    first = observed(native)
    view = native.cycles.view('fixture')
    fields = dict(control_sha256=first['control_sha256'], control_commit=first['control_commit'])
    a = native.cycles.action('fixture', 'accept', fields, revision=view['revision'], fingerprint=view['fingerprint'], guard=native.guard)
    count = len(native.calls)
    b = native.cycles.action('fixture', 'accept', fields, revision=view['revision'], fingerprint=view['fingerprint'], guard=native.guard)
    assert b['acceptance']['id'] == a['acceptance']['id']
    assert len(native.calls) == count


def test_missing_native_state_after_uncertain_never_replays(native):
    first = observed(native)
    spec = native.cycles.reader_factory
    def factory(p, cfg, **kw):
        reader = spec(p, cfg, **kw)
        call = reader.invoke
        def invoke(command, **args):
            if command == 'accept':
                call(command, **args)
                raise ReaderError('lost')
            return call(command, **args)
        reader.invoke = invoke
        return reader
    native.cycles.reader_factory = factory
    with pytest.raises(ReaderError):
        accept(native, first)
    native.project.control_state.rename(native.project.control_state.with_suffix('.preserved'))
    before = len(native.calls)
    with pytest.raises(ReaderError):
        accept(native, first)
    assert len(native.calls) == before
    assert native.db.one('SELECT state FROM control_cycle_operations')[0] == 'uncertain'


def test_existing_waiter_excludes_cycle_without_reader_call(native):
    with reader_exclusion(native.project):
        with pytest.raises(ReaderError, match='WAIT_HANDOFF'):
            observed(native)
    assert not native.calls


def test_second_controller_common_dir_owner_rejected(native):
    one = Ownership(native.checkout / '.git', native.bridge)
    try:
        with pytest.raises(BridgeError, match='lock'):
            Ownership(native.checkout / '.git', native.bridge)
    finally:
        one.close()


def test_pause_before_effect_does_not_create_operation(native):
    first = observed(native)
    view = native.cycles.view('fixture')
    def stopped():
        raise ReaderError('STOP')
    before = len(native.calls)
    with pytest.raises(ReaderError, match='STOP'):
        native.cycles.action('fixture','accept',dict(control_sha256=first['control_sha256'],control_commit=first['control_commit']),
                             revision=view['revision'],fingerprint=view['fingerprint'],guard=stopped)
    assert not native.db.rows('SELECT * FROM control_cycle_operations')
    assert len(native.calls) == before


@pytest.mark.parametrize('change', ['sha', 'owner', 'source'])
def test_config_rebinding_is_not_adoption(native, change):
    observed(native)
    spec = native.spec
    if change == 'sha': spec = replace(spec, sha256='a'*64)
    elif change == 'owner': spec = replace(spec, executor_id='another-owner')
    else: spec = replace(spec, source='different-source')
    p = replace(native.project, control_reader=spec)
    cfg = SimpleNamespace(**vars(native.cfg)); cfg.projects = {'fixture':p}
    with pytest.raises(ReaderError):
        altered = ControlCycles(native.db, cfg, reader_factory=native.reader_factory)
        altered.observe('fixture', guard=native.guard, force=True)


@pytest.mark.parametrize('change', ['declaration','hash','control','acceptance'])
def test_invalid_or_partial_completion_preserves_acceptance(native,change):
    a=accept(native); fields=finish_fields(native,a)
    if change=='declaration': fields['whole_assignment_completed']=False
    elif change=='hash': fields['receipt_sha256']='0'*64
    elif change=='control': fields['control_sha256']='0'*64
    else: fields['acceptance_id']='0'*32
    with pytest.raises(ReaderError): native.act('finish',**fields)
    assert observed(native)['status']=='ACCEPTED_PENDING'
    assert not native.db.rows("SELECT * FROM control_cycle_operations WHERE kind='finish'")


def test_wait_wrapper_returns_native_pending_not_new_wait_loop(native):
    a=accept(native)
    result=native.reader.invoke('wait')
    assert result['status']=='ACCEPTED_PENDING' and result['wait']['poll_seconds']==600
    assert result['acceptance']['id']==a['acceptance']['id']


def test_check_error_preserves_previous_observation(native):
    first=observed(native)
    git(native.writer,'push','origin','--delete',BRANCH)
    with pytest.raises(ReaderError): observed(native)
    view=native.cycles.view('fixture')
    assert view['status']=='ERROR' and view['observation']['control_sha256']==first['control_sha256']
    assert not native.db.rows('SELECT * FROM control_cycle_operations')


def test_native_tick_is_600_seconds_without_second_clock(native):
    observed(native); before=len(native.calls)
    assert native.cycles.observe('fixture',guard=native.guard) is None
    assert len(native.calls)==before


def test_disabled_config_has_no_reader_effect(native):
    native.cycles.projects['fixture']=replace(native.project,control_reader=replace(native.spec,enabled=False))
    assert native.cycles.observe('fixture',guard=native.guard,force=True) is None
    assert not native.calls


def test_config_rejects_unpinned_or_unknown_fields():
    for raw in ({}, {'enabled':True}, {'path':'/x','sha256':'a'*64,'python':'/x','executor_id':'owner','source':'x','extra':True}):
        with pytest.raises(ReaderError): parse_config(raw)
    assert parse_config(None) is None


@pytest.mark.parametrize('raw', ['{"schema":1,"schema":1}', '{"x":NaN}', 'null', '[]', 'garbage'])
def test_output_contract_never_turns_malformed_response_into_no_change(tmp_path,raw):
    script=tmp_path/'reader.py';script.write_text('# inert fixture\n')
    cfg=ReaderConfig(str(script),hashlib.sha256(script.read_bytes()).hexdigest(),sys.executable,'owner','source')
    p=Project('fixture','fixture',tmp_path,'control',tmp_path/'state.json')
    def runner(*args,**kwargs): return SimpleNamespace(stdout=raw.encode(),stderr=b'',returncode=0)
    with pytest.raises(ReaderError): ControlReader(p,cfg,runner=runner).invoke('check')


def test_control_changes_during_native_accept_keeps_uncertainty(native):
    first=observed(native)
    normal=native.cycles.reader_factory
    def factory(p,cfg,**kw):
        reader=normal(p,cfg,**kw);invoke=reader.invoke
        def race(command='check',**fields):
            if command=='accept': native.publish(b'CONTROL changed during native acceptance.\n')
            return invoke(command,**fields)
        reader.invoke=race;return reader
    native.cycles.reader_factory=factory
    with pytest.raises(ReaderError): accept(native,first)
    assert native.db.one('SELECT state FROM control_cycle_operations')[0]=='uncertain'
    assert native.reader.pending()==[]
    assert not native.db.rows('SELECT * FROM jobs')


def test_legacy_reader_pin_changed_before_check_never_executes(native):
    native.cycles.projects['fixture']=replace(native.project,control_reader=replace(native.spec,sha256='0'*64))
    with pytest.raises(ReaderError): observed(native)
    assert not native.calls
