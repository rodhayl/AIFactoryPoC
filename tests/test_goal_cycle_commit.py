"""AIO-owned commits after native terminal returns; transport here is controlled."""
import json
import subprocess
import pytest
from orchestrator import goal_cycle_commit as owner
from orchestrator.goal_runtime import Runtime
from orchestrator.goal_git import git, sha
from orchestrator.goals import GoalError
from test_goal_cycles import pilot, approve, dispatch, finish, items, FILES
from test_native_executor_independent import native_queue
from test_orchestrator import env


def start(pilot):
    x = pilot
    x.policy['commit_owner'] = 'aio'
    approve(x)
    job = dispatch(x)
    assert 'no declares un SHA propio' in x.db.job(job)['instructions']
    return x, job


def test_aio_commit_cycle_readonly_git(pilot):
    x, job = start(pilot)
    heads = []
    for number, (name, content) in enumerate([
        ('booking.sql', (FILES/'booking-first.sql').read_text()),
        ('booking.sql', (FILES/'booking-fixed.sql').read_text()),
        ('usage.txt', 'Para liberar el hueco hay que cancelar.\n'),
    ]):
        if number:
            x.rt.tick()
            x.rpc.start_value['turn']['id'] = 'owner-turn-' + str(number)
            job = dispatch(x)
        if number == 1:
            assert 'Prueba pendiente: cancelar_libera_hueco' in x.db.job(job)['instructions']
        # Same relevant filesystem restriction as native Codex: files writable, .git read-only.
        command = ['/usr/bin/bwrap','--unshare-all','--die-with-parent','--cap-drop','ALL',
                   '--ro-bind','/usr','/usr','--symlink','usr/lib','/lib','--symlink','usr/lib64','/lib64',
                   '--dev','/dev','--tmpfs','/tmp','--bind',str(x.repo),'/work',
                   '--ro-bind',str(x.repo/'.git'),'/work/.git','--chdir','/work','--',
                   '/usr/bin/python3.12','-I','-c',
                   "from pathlib import Path; import sys; Path(sys.argv[1]).write_text(sys.stdin.read()); "
                   "exec(\"try:\\n Path('.git/index.lock').touch()\\nexcept OSError:\\n pass\\nelse:\\n raise AssertionError('Git writable')\")", name]
        subprocess.run(command,input=content,text=True,check=True,timeout=10)
        finish(x, job, '')  # Authenticity is exercised separately in the real native trial.
        x.rt.tick()
        heads.append(sha(x.repo,'HEAD'))
        assert git(x.repo,'show','-s','--format=%an <%ae>') == 'AIOrchestrator <aio@localhost>'
        assert owner.changed_paths(x.repo) == set()
        x.rt = Runtime(x.cfg,x.db,None,x.m)
    x.rt.tick()
    assert x.rt.goals.get(x.g)['state'] == 'ready_review'
    assert [i['attempt'] for i in items(x)] == [2,1] and len(x.rpc.starts) == 3
    assert len(set(heads)) == 3
    checks = [json.loads(e[0]) for e in x.db.rows("SELECT message FROM events WHERE kind='goal_cycle_test' ORDER BY id")]
    assert [c['head'] for c in checks] == heads
    assert [c['cases']['cancelar_libera_hueco'] for c in checks] == [False,True,True]
    assert all(c['cases']['solo_una_confirmacion'] for c in checks)
    assert not x.db.reserve_next()
    assert all(x.m._closures().get(x.m.queued_remote_job(x.m.local_bridge.config.machine_id,c['job'])['id'])['acceptance']=='NOT_REVIEWED' for c in checks)


@pytest.mark.parametrize('point', ['before_cas','after_cas'])
def test_same_commit_recovered_after_restart(pilot, monkeypatch, point):
    x, job = start(pilot)
    (x.repo/'booking.sql').write_text((FILES/'booking-fixed.sql').read_text())
    base = sha(x.repo,'HEAD')
    finish(x,job,'')
    real = owner.git
    def interrupted(repo,*args,**kwargs):
        if args[0]=='update-ref':
            if point=='after_cas':
                real(repo,*args,**kwargs)
            raise GoalError('simulated process loss at CAS')
        return real(repo,*args,**kwargs)
    monkeypatch.setattr(owner,'git',interrupted)
    x.rt.tick()
    intent = json.loads(x.db.one('SELECT value FROM settings WHERE key=?',('cycle-commit:'+job,))[0])
    monkeypatch.setattr(owner,'git',real)
    x.rt = Runtime(x.cfg,x.db,None,x.m)
    x.rt.tick()
    assert sha(x.repo,'HEAD') == intent['head']
    assert git(x.repo,'rev-list','--count',base+'..HEAD')=='1'
    assert items(x)[0]['state']=='verified' and items(x)[0]['job']==job
    assert len(x.rpc.starts)==1
    assert x.db.one('SELECT count(*) FROM events WHERE job_id=? AND kind=?',(job,owner.COMMIT_EVENT))[0]==1


@pytest.mark.parametrize('violation',['outside','moved','symlink','index'])
def test_owner_rejects_scope_or_base_change(pilot,violation):
    x,job=start(pilot)
    (x.repo/'booking.sql').write_text((FILES/'booking-fixed.sql').read_text())
    if violation=='outside':
        (x.repo/'outside.txt').write_text('not authorized')
    elif violation=='moved':
        git(x.repo,'commit','--allow-empty','-qm','foreign writer')
    elif violation=='symlink':
        (x.repo/'booking.sql').unlink()
        (x.repo/'booking.sql').symlink_to('reference.py')
    else:
        git(x.repo,'add','booking.sql')
    before=sha(x.repo,'HEAD')
    finish(x,job,'')
    x.rt.tick()
    assert sha(x.repo,'HEAD')==before
    assert not x.db.one('SELECT 1 FROM settings WHERE key=?',('cycle-commit:'+job,))
    assert items(x)[0]['state']=='running' and len(x.rpc.starts)==1
    assert not x.db.reserve_next()


def invalid_report(x, job, status='completed'):
    from test_native_executor_independent import one_criterion_turn
    turn = one_criterion_turn()
    turn['id'] = x.rpc.start_value['turn']['id']
    turn['status'] = status
    turn['items'][0]['turnId'] = turn['id']
    body = json.loads(turn['items'][0]['item']['text'])
    body['criteria'].append(dict(id=2, met=True, evidence='Unrequested claim, not evidence.'))
    turn['items'][0]['item']['text'] = json.dumps(body)
    x.rpc.turn_value = turn
    remote = x.m.queued_remote_job(x.m.local_bridge.config.machine_id,job)
    x.m.refresh_job(x.m.local_bridge.config.machine_id,remote['id'],'operator')
    closure = x.m._closures().get(remote['id'])
    assert x.db.job(job)['status'] == 'failed' and closure['acceptance'] == 'NOT_REVIEWED'
    return remote, closure


def test_invalid_report_independent_verification_and_restart(pilot):
    x, job = start(pilot)
    (x.repo/'booking.sql').write_text((FILES/'booking-first.sql').read_text())
    remote, closure = invalid_report(x, job)
    x.rt.tick()
    assert items(x)[0]['state'] == 'followup'
    first_head = sha(x.repo,'HEAD')
    x.rt = Runtime(x.cfg,x.db,None,x.m)
    x.rt.tick()
    x.rpc.start_value['turn']['id'] = 'correction-invalid-report'
    correction = dispatch(x)
    assert 'cancelar_libera_hueco' in x.db.job(correction)['instructions']
    (x.repo/'booking.sql').write_text((FILES/'booking-fixed.sql').read_text())
    other, failed = invalid_report(x, correction)
    x.rt.tick()
    assert items(x)[0]['state'] == 'verified'
    correction_head = sha(x.repo,'HEAD')
    x.rt = Runtime(x.cfg,x.db,None,x.m)
    x.rt.tick()
    x.rpc.start_value['turn']['id'] = 'dependent-on-verified-files'
    dependent = dispatch(x)
    (x.repo/'usage.txt').write_text('Para liberar el hueco, cancelar.\n')
    finish(x,dependent,'')
    x.rt.tick()
    x.rt = Runtime(x.cfg,x.db,None,x.m)
    x.rt.tick()
    assert x.rt.goals.get(x.g)['state'] == 'ready_review'
    assert [i['attempt'] for i in items(x)] == [2,1]
    assert len(x.rpc.starts) == 3 and not x.db.reserve_next()
    assert git(x.repo,'rev-list','--count',first_head+'..HEAD') == '2'
    for r, old, jid, head, released in [
        (remote, closure, job, first_head, False),
        (other, failed, correction, correction_head, True),
    ]:
        now = x.m._closures().get(r['id'])
        assert now['receipt_sha256'] == old['receipt_sha256']
        assert now['technical_status'] == 'failed' and now['acceptance'] == 'NOT_REVIEWED'
        assert x.db.job(jid)['status'] == 'failed'
        report = json.loads(now['receipt']['evidence'][0]['content'])['report']
        assert report['report_error'] == 'INVALID_CRITERION' and report['declared_outcome'] is None
        check = json.loads(x.db.one("SELECT message FROM events WHERE job_id=? AND kind='goal_cycle_test'", (jid,))[0])
        assert (check['receipt'], check['head']) == (old['receipt_sha256'], head)
        assert check['cases'] == dict(cancelar_libera_hueco=released, solo_una_confirmacion=True)
    assert x.db.one("SELECT count(*) FROM events WHERE kind='goal_cycle_report_invalid'")[0] == 2


@pytest.mark.parametrize('status', ['failed','interrupted'])
def test_noncompleted_turn_cannot_register_files(pilot, status):
    x, job = start(pilot)
    (x.repo/'booking.sql').write_text((FILES/'booking-fixed.sql').read_text())
    base = sha(x.repo,'HEAD')
    invalid_report(x,job,status)
    x.rt.tick()
    assert sha(x.repo,'HEAD') == base
    assert not x.db.one("SELECT 1 FROM events WHERE kind='goal_cycle_commit'")
    assert len(x.rpc.starts) == 1 and not x.db.reserve_next()
