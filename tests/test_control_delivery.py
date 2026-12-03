"""Real local Git protocol, synthetic assignments. No real project or agent runs."""
import json
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import pytest

from orchestrator.config import Project
from orchestrator.control_delivery import ControlDelivery, DeliveryError, GitPublisher, assignment, deliver, parse_config
from orchestrator import scheduling
from orchestrator.timing import Spec
from test_orchestrator import env  # noqa

BRANCH='coordination/test-control'
CONTROL='docs/CONTROL.md'


def git(repo, *args, data=None):
    p = subprocess.run(['git', '-C', str(repo), *args], input=data, capture_output=True)
    assert p.returncode == 0, p.stderr
    return p.stdout


@pytest.fixture
def channel(env, tmp_path):
    remote = tmp_path/'remote.git'
    git(tmp_path, 'init', '--bare', str(remote))
    repo = env.proj
    git(repo, 'init')
    git(repo, 'config', 'user.name', 'Fixture')
    git(repo, 'config', 'user.email', 'fixture@example.invalid')
    git(repo, 'checkout', '-b', BRANCH)
    (repo/'docs').mkdir()
    (repo/CONTROL).write_bytes(b'# Existing CONTROL\nExisting instruction, preserve exactly.\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'fixture base')
    git(repo, 'remote', 'add', 'origin', str(remote))
    git(repo, 'push', 'origin', BRANCH)
    cfg = ControlDelivery('origin', str(remote), BRANCH, CONTROL, 'docs/assignments', True)
    project = Project('controltest', 'CONTROL fixture', repo, 'control', repo/'state.json', cfg)
    env.cfg.projects['controltest'] = project
    return SimpleNamespace(project=project, cfg=cfg, repo=repo, remote=remote, env=env)


def job(ch, **kwargs):
    e=ch.env
    args=dict(dedup_key='key'+str(len(e.db.jobs()))*20, project_id='controltest', agent_id='control',
              title='Synthetic job', instructions='Write an isolated fixture result; no real services.',
              criteria=['Synthetic criterion'], created_by='fixture@example.invalid', target=ch.cfg.target())
    args.update(kwargs)
    jid,_=e.db.create_job(**args)
    return jid


def remote_tip(ch):
    return git(ch.remote,'rev-parse','refs/heads/'+ch.cfg.branch).decode().strip()


def test_publish_preserves_worktree_index_and_control_and_is_not_execution(channel):
    ch=channel; e=ch.env; jid=job(ch)
    head=git(ch.repo,'rev-parse','HEAD'); index=git(ch.repo,'write-tree')
    (ch.repo/'dirty.txt').write_text('Unrelated local work')
    before=git(ch.remote,'show',remote_tip(ch)+':'+CONTROL)
    assert e.db.reserve_next()==jid
    deliver(e.db,ch.project,jid)
    j=e.db.job(jid); d=e.db.intent(jid,'send_prompt')['detail']
    assert j['status']=='control_published' and j['result_json'] is None
    assert j['attempts']==1 and d['receipt']==d['execution']=='UNVERIFIED'
    body=git(ch.remote,'show',remote_tip(ch)+':'+CONTROL)
    assert body.startswith(before) and jid.encode() in body
    saved=git(ch.remote,'show',remote_tip(ch)+':'+d['assignment_path'])
    assert saved==assignment(j) and json.loads(saved)['instructions']==j['instructions']
    assert e.db.reservations()==[] and not e.herdr.prompts and not e.herdr.agents
    assert git(ch.repo,'rev-parse','HEAD')==head and git(ch.repo,'write-tree')==index
    assert (ch.repo/'dirty.txt').read_text()=='Unrelated local work'
    tip=remote_tip(ch); deliver(e.db,ch.project,jid)
    assert remote_tip(ch)==tip and e.db.job(jid)['attempts']==1


def test_two_occurrences_same_scheduler_queue_distinct_immutable_assignments(channel):
    ch=channel;e=ch.env
    rev=dict(title='Recurring', objective='Synthetic', agent_id='control', target=ch.cfg.target(),
             priority=0,depends_on=[],instructions='One synthetic operation per occurrence',criteria=['One receipt'])
    sid,_=scheduling.create(e.db,create_key='k'*20,project_id='controltest',rev=rev,
                           spec=Spec('interval','UTC',1000,1600,interval_s=600),activate=True,by='fixture',at=990)
    scheduler=scheduling.Scheduler(e.db)
    scheduler.tick(1000);scheduler.tick(1000)
    jid=e.db.reserve_next();assert jid
    outcome=e.engine.run(jid,'new'); assert outcome[0]=='done'
    assert e.db.job(jid)['status']=='control_published'
    scheduler.tick(1600); other=e.db.reserve_next();assert other and other!=jid
    e.engine.run(other,'new')
    assert len(e.db.jobs())==2 and e.db.job(other)['status']=='control_published'
    assert e.db.one('SELECT state FROM schedules WHERE id=?',(sid,))['state']=='finished'
    assert git(ch.remote,'rev-list','--count',remote_tip(ch)).strip()==b'3'
    assert not e.herdr.prompts and not e.herdr.agents
    # Publication cannot satisfy existing technical success dependencies.
    dep=job(ch)
    with e.db.tx() as c:
        rev=e.db.task_revision(e.db.job(dep)['task_id'])
        c.execute('UPDATE task_revisions SET depends_on_json=? WHERE task_id=?',
                  (json.dumps([e.db.job(jid)['task_id']]),rev['task_id']))
    assert e.db.reserve_next() is None


@pytest.mark.parametrize('change', ['disabled','missing','target_changed','remote','default_branch','control_missing','symlink'])
def test_channel_rejections_never_push(channel,change):
    ch=channel;e=ch.env;jid=job(ch);before=remote_tip(ch)
    p=ch.project
    if change=='disabled': p=replace(p,control_delivery=replace(ch.cfg,enabled=False))
    if change=='missing': p=replace(p,control_delivery=None)
    if change=='target_changed': p=replace(p,control_delivery=replace(ch.cfg,assignments_dir='other'))
    if change=='remote': git(ch.repo,'remote','set-url','--push','origin',str(ch.remote.parent/'wrong'))
    if change=='default_branch': git(ch.remote,'symbolic-ref','HEAD','refs/heads/'+BRANCH)
    if change in ('control_missing','symlink'):
        p=replace(p,control_delivery=replace(ch.cfg,control_path='absent'))
        e.db.update_job(jid,target_json=json.dumps(p.control_delivery.target()))
    deliver(e.db,p,jid)
    assert e.db.job(jid)['status']=='control_blocked'
    assert e.db.job(jid)['attempts']==0 and remote_tip(ch)==before
    assert not e.herdr.prompts
    assert e.db.cancel(jid,'fixture')=='cancelled'


class Crash(BaseException): pass


def test_crash_after_push_recovery_only_reads_existing_commit(channel):
    ch=channel;e=ch.env;jid=job(ch)
    class Publisher(GitPublisher):
        def publish(self, commit):
            super().publish(commit)
            raise Crash()
    with pytest.raises(Crash): deliver(e.db,ch.project,jid,publisher_factory=Publisher)
    tip=remote_tip(ch);assert e.db.intent(jid,'send_prompt')['state']=='in_flight'
    class NoPush(GitPublisher):
        def publish(self,commit): raise AssertionError('must not push again')
    deliver(e.db,ch.project,jid,publisher_factory=NoPush)
    assert e.db.job(jid)['status']=='control_published' and remote_tip(ch)==tip
    assert e.db.job(jid)['attempts']==1


def test_crash_before_push_remains_uncertain_no_automatic_retry(channel):
    ch=channel;e=ch.env;jid=job(ch);before=remote_tip(ch)
    class Publisher(GitPublisher):
        def publish(self, commit): raise Crash()
    with pytest.raises(Crash): deliver(e.db,ch.project,jid,publisher_factory=Publisher)
    deliver(e.db,ch.project,jid)
    assert e.db.job(jid)['status']=='control_uncertain' and remote_tip(ch)==before
    other=job(ch);assert e.db.reserve_next() is None
    assert e.db.cancel(jid,'fixture')=='not_cancellable'
    deliver(e.db,ch.project,jid,reconcile=True)
    assert e.db.job(jid)['status']=='control_uncertain' and remote_tip(ch)==before
    assert e.db.job(jid)['attempts']==1


def test_push_denied_is_uncertain_retained_paused_and_never_retried(channel):
    ch=channel;e=ch.env;jid=job(ch);before=remote_tip(ch)
    hooks=ch.remote/'hooks';hook=hooks/'pre-receive'
    hook.write_text('#!/bin/sh\necho forbidden >&2\nexit 1\n');hook.chmod(0o700)
    deliver(e.db,ch.project,jid)
    assert e.db.job(jid)['status']=='control_uncertain'
    assert remote_tip(ch)==before and e.db.intent(jid,'send_prompt')['detail']['commit']
    hook.unlink()  # Own synthetic fixture only. Recovery still must not retry.
    deliver(e.db,ch.project,jid,reconcile=True)
    assert remote_tip(ch)==before and e.db.job(jid)['attempts']==1


def test_concurrent_writer_is_preserved_no_force_push(channel):
    ch=channel;e=ch.env;jid=job(ch)
    class Concurrent(GitPublisher):
        def publish(self,commit):
            (ch.repo/'others.txt').write_text('Other writer')
            git(ch.repo,'add','others.txt');git(ch.repo,'commit','-m','Other writer')
            git(ch.repo,'push','origin',BRANCH)
            super().publish(commit)
    deliver(e.db,ch.project,jid,publisher_factory=Concurrent)
    assert e.db.job(jid)['status']=='control_uncertain'
    assert git(ch.remote,'show',remote_tip(ch)+':others.txt')==b'Other writer'
    assert b'AIORCHESTRATOR' not in git(ch.remote,'show',remote_tip(ch)+':'+CONTROL)


def test_pre_send_cancellation_and_changed_channel_stop_publication(channel):
    ch=channel;e=ch.env;jid=job(ch);before=remote_tip(ch)
    assert e.db.reserve_next()==jid and e.db.cancel(jid,'fixture')=='requested'
    deliver(e.db,ch.project,jid)
    assert e.db.job(jid)['status']=='cancelled' and remote_tip(ch)==before


def test_false_push_success_does_not_claim_publication(channel):
    ch=channel;e=ch.env;jid=job(ch)
    class NoEffect(GitPublisher):
        def publish(self,commit): pass
    deliver(e.db,ch.project,jid,publisher_factory=NoEffect)
    assert e.db.job(jid)['status']=='control_uncertain'


def test_config_disabled_by_default_and_rejects_unsafe_paths(channel):
    cfg=dict(remote='origin',remote_url=str(channel.remote),branch=BRANCH,control_path=CONTROL,assignments_dir='docs/jobs')
    assert parse_config(cfg).enabled is False
    for field, value in [('branch','main'),('branch','master'),('branch','a..b'),('control_path','../escape'),
                         ('assignments_dir','/tmp'),('remote','--upload-pack'),('remote_url','https://token@host/repo'),('enabled','yes')]:
        with pytest.raises(DeliveryError): parse_config({**cfg,field:value})


def test_web_full_control_flow_and_read_only_pages(channel):
    from starlette.testclient import TestClient
    from orchestrator.web import create_app
    from orchestrator.dispatcher import Dispatcher
    from test_scheduling import HDR, L, TZ
    ch=channel;e=ch.env;at=L('2026-11-20T09:00')
    app=create_app(e.cfg,e.db,Dispatcher(e.db,e.engine,.01),e.herdr,b'x'*32,clock=lambda:at)
    c=TestClient(app,client=('127.0.0.1',1234))
    page=c.get('/schedules/new',headers=HDR).text
    csrf=page.split('name="csrf" value="')[1].split('"')[0]
    key=page.split('name="request_key" value="')[1].split('"')[0]
    data=dict(csrf=csrf,request_key=key,title='Synthetic CONTROL',project='controltest',agent='control',
              target_mode='control',priority='0',instructions='<script>synthetic only</script>',criteria='Retained criterion',
              kind='once',tz=TZ,run_at='2026-11-20T10:00',grace_min='15')
    r=c.post('/schedules/preview',headers=HDR,data=data)
    assert r.status_code==200 and '&lt;script&gt;' in r.text and 'recepción y ejecución' in r.text.lower()
    assert c.post('/schedules/preview',headers=HDR,data={**data,'agent':'a1'}).status_code==400
    data['control_channel_sha256']=ch.cfg.target()['channel_sha256']
    r=c.post('/schedules',headers=HDR,data={**data,'activate':'1'},follow_redirects=False)
    assert r.status_code==303
    sid=r.headers['location'].split('/')[-1]
    assert c.post('/schedules',headers=HDR,data={**data,'activate':'1'},follow_redirects=False).headers['location']==f'/schedules/{sid}?dup=1'
    scheduling.Scheduler(e.db).tick(L('2026-11-20T10:00'))
    jid=e.db.reserve_next();e.engine.run(jid,'new')
    tid=e.db.job(jid)['task_id'];tip=remote_tip(ch)
    for route in ('/', '/tasks', '/tasks/'+tid, '/schedules/'+sid, '/schedules/'+sid+'/edit', '/jobs/'+jid, '/projects/controltest/control'):
        response=c.get(route,headers=HDR)
        assert response.status_code==200, route
        if route=='/jobs/'+jid:
            assert 'Publicado en CONTROL' in response.text and 'No hay recibo de cierre global verificable en la observación actual' in response.text
            assert 'comprobación técnica superada' not in response.text.lower()
    assert remote_tip(ch)==tip and not e.herdr.prompts


def test_edit_supersedes_pending_and_pause_no_dispatch(channel):
    ch=channel;e=ch.env
    rev=dict(title='Before',objective='x',agent_id='control',target=ch.cfg.target(),priority=0,
             depends_on=[],instructions='Original',criteria=['c'])
    spec=Spec('interval','UTC',1000,2200,interval_s=600)
    sid,_=scheduling.create(e.db,create_key='s'*20,project_id='controltest',rev=rev,spec=spec,
                           activate=True,by='fixture',at=999)
    sched=scheduling.Scheduler(e.db);sched.tick(1000)
    old=e.db.jobs()[0]['id']
    out=scheduling.edit(e.db,sid,expected_revision='1.1',rev={**rev,'instructions':'Changed'},spec=spec,by='fixture',at=1001)
    assert out['task_revision']==2 and e.db.job(old)['status']=='cancelled'
    assert scheduling.pause(e.db,sid,'fixture')=='ok'
    sched.tick(1600);assert len(e.db.jobs())==1
    assert e.db.reserve_next() is None and not e.herdr.prompts


def test_uncertain_pauses_recurring_schedule_and_read_only_reconcile(channel):
    ch=channel;e=ch.env
    rev=dict(title='Recurring',objective='x',agent_id='control',target=ch.cfg.target(),priority=0,
             depends_on=[],instructions='Test',criteria=['c'])
    sid,_=scheduling.create(e.db,create_key='s'*20,project_id='controltest',rev=rev,
                           spec=Spec('interval','UTC',1000,2200,interval_s=600),activate=True,by='fixture',at=999)
    scheduling.Scheduler(e.db).tick(1000);jid=e.db.reserve_next()
    class Uncertain(GitPublisher):
        def publish(self, commit):
            super().publish(commit)
            raise DeliveryError('Synthetic lost reply')
    deliver(e.db,ch.project,jid,publisher_factory=Uncertain)
    assert e.db.job(jid)['status']=='control_uncertain'
    assert e.db.one('SELECT state FROM schedules WHERE id=?',(sid,))['state']=='paused'
    before=remote_tip(ch)
    deliver(e.db,ch.project,jid,reconcile=True)
    assert e.db.job(jid)['status']=='control_published' and remote_tip(ch)==before
    assert e.db.one('SELECT state FROM schedules WHERE id=?',(sid,))['state']=='paused'


def test_cancel_during_preparation_never_pushes(channel):
    ch=channel;e=ch.env;jid=job(ch);e.db.reserve_next();before=remote_tip(ch)
    class Cancel(GitPublisher):
        def build(self,*args):
            result=super().build(*args)
            assert e.db.cancel(jid,'fixture')=='requested'
            return result
    deliver(e.db,ch.project,jid,publisher_factory=Cancel)
    assert e.db.job(jid)['status']=='cancelled' and remote_tip(ch)==before


def test_channel_configuration_change_requires_repreview(channel):
    # The scheduled destination is immutable across a config edit/restart.
    ch=channel;e=ch.env;jid=job(ch)
    changed=replace(ch.project,control_delivery=replace(ch.cfg,branch='coordination/other'))
    deliver(e.db,changed,jid)
    assert e.db.job(jid)['status']=='control_blocked' and e.db.job(jid)['attempts']==0


def test_actual_symlink_control_is_rejected(channel):
    ch=channel;e=ch.env
    (ch.repo/CONTROL).unlink();(ch.repo/CONTROL).symlink_to('elsewhere')
    git(ch.repo,'add',CONTROL);git(ch.repo,'commit','-m','Synthetic link');git(ch.repo,'push','origin',BRANCH)
    jid=job(ch);before=remote_tip(ch)
    deliver(e.db,ch.project,jid)
    assert e.db.job(jid)['status']=='control_blocked' and remote_tip(ch)==before


def test_concurrent_same_job_only_one_push(channel):
    import threading
    ch=channel;e=ch.env;jid=job(ch)
    barrier=threading.Barrier(2)
    pushes=[]
    class Concurrent(GitPublisher):
        def build(self,*args):
            commit=super().build(*args)
            barrier.wait(timeout=10)
            return commit
        def publish(self,commit):
            pushes.append(commit)
            return super().publish(commit)
    errors=[]
    def run():
        try: deliver(e.db,ch.project,jid,publisher_factory=Concurrent)
        except BaseException as x: errors.append(x)
    threads=[threading.Thread(target=run) for _ in range(2)]
    for t in threads:t.start()
    for t in threads:t.join(15)
    assert not errors and all(not t.is_alive() for t in threads)
    assert len(pushes)==1 and e.db.job(jid)['attempts']==1
    assert e.db.job(jid)['status']=='control_published'


def test_cancelled_while_preparing_is_never_resurrected(channel):
    ch=channel;e=ch.env;jid=job(ch);before=remote_tip(ch)
    class Cancel(GitPublisher):
        def build(self,*args):
            commit=super().build(*args)
            assert e.db.cancel(jid,'fixture')=='cancelled'
            return commit
    deliver(e.db,ch.project,jid,publisher_factory=Cancel)
    assert e.db.job(jid)['status']=='cancelled' and remote_tip(ch)==before


def test_followtags_never_publishes_unrelated_tags(channel):
    ch=channel;e=ch.env;jid=job(ch)
    git(ch.repo,'tag','-a','unrelated-tag','-m','Synthetic tag')
    git(ch.repo,'config','push.followTags','true')
    deliver(e.db,ch.project,jid)
    assert e.db.job(jid)['status']=='control_published'
    assert git(ch.remote,'tag','--list')==b''


@pytest.mark.parametrize('setting',['hook','pushoption'])
def test_unreviewed_push_extensions_block_without_bypass(channel,setting):
    ch=channel;e=ch.env;jid=job(ch);before=remote_tip(ch)
    marker=ch.repo/'hook-was-executed'
    if setting=='hook':
        hook=ch.repo/'.git/hooks/pre-push';hook.write_text('#!/bin/sh\ntouch '+str(marker)+'\n');hook.chmod(0o700)
    else: git(ch.repo,'config','push.pushOption','deploy=true')
    deliver(e.db,ch.project,jid)
    assert e.db.job(jid)['status']=='control_blocked' and remote_tip(ch)==before and not marker.exists()


def control_client(ch):
    from starlette.testclient import TestClient
    from orchestrator.web import create_app
    from orchestrator.dispatcher import Dispatcher
    from test_scheduling import HDR,L,TZ
    e=ch.env
    client=TestClient(create_app(e.cfg,e.db,Dispatcher(e.db,e.engine,.01),e.herdr,b'x'*32,
                                clock=lambda:L('2026-11-20T09:00')),client=('127.0.0.1',1234))
    page=client.get('/schedules/new',headers=HDR).text
    token=page.split('name="csrf" value="')[1].split('"')[0]
    key=page.split('name="request_key" value="')[1].split('"')[0]
    data=dict(csrf=token,request_key=key,title='Control',project='controltest',agent='control',
              target_mode='control',priority='0',instructions='Synthetic',criteria='Criterion',
              kind='once',tz=TZ,run_at='2026-11-20T10:00',grace_min='15')
    return client,HDR,data


def test_control_save_requires_current_preview_and_changed_config_rejected(channel):
    ch=channel;e=ch.env;c,h,data=control_client(ch)
    assert c.post('/schedules',headers=h,data={**data,'activate':'1'}).status_code==400
    preview=c.post('/schedules/preview',headers=h,data=data)
    assert preview.status_code==200 and ch.cfg.branch in preview.text
    data['control_channel_sha256']=ch.cfg.target()['channel_sha256']
    e.cfg.projects['controltest']=replace(ch.project,control_delivery=replace(ch.cfg,assignments_dir='docs/new'))
    r=c.post('/schedules',headers=h,data={**data,'activate':'1'})
    assert r.status_code==400 and 'Cambió el canal CONTROL' in r.text
    assert e.db.rows('SELECT * FROM schedules')==[]


def test_unconfigured_control_visible_but_cannot_schedule_or_dispatch(channel):
    ch=channel;e=ch.env
    e.cfg.projects['controltest']=replace(ch.project,control_delivery=None)
    c,h,data=control_client(ch)
    assert 'CONTROL fixture' in c.get('/schedules/new',headers=h).text
    r=c.post('/schedules/preview',headers=h,data=data)
    assert r.status_code==400 and 'no configurado o desactivado' in r.text
    assert e.db.jobs()==[] and not e.herdr.prompts


def test_http_uncertain_reconcile_requires_csrf_and_never_pushes(channel,monkeypatch):
    ch=channel;e=ch.env;jid=job(ch)
    class LostReply(GitPublisher):
        def publish(self,commit):
            super().publish(commit)
            raise DeliveryError('Lost reply fixture')
    deliver(e.db,ch.project,jid,publisher_factory=LostReply)
    assert e.db.job(jid)['status']=='control_uncertain'
    c,h,data=control_client(ch);tip=remote_tip(ch)
    monkeypatch.setattr(GitPublisher,'publish',lambda *args: (_ for _ in ()).throw(AssertionError('no retry')))
    route=f'/jobs/{jid}/control-reconcile'
    assert c.post(route,headers=h,data={'csrf':'bad'}).status_code==403
    assert e.db.job(jid)['status']=='control_uncertain'
    r=c.post(route,headers=h,data={'csrf':data['csrf']},follow_redirects=False)
    assert r.status_code==303 and e.db.job(jid)['status']=='control_published' and remote_tip(ch)==tip
    assert c.post(route,headers=h,data={'csrf':data['csrf']}).status_code==409


def test_published_assignment_preserves_objective_of_immutable_revision(channel):
    ch=channel;e=ch.env
    rev=dict(title='Short title',objective='Specific separate objective',agent_id='control',target=ch.cfg.target(),
             priority=0,depends_on=[],instructions='Synthetic task',criteria=['Original criterion'])
    sid,_=scheduling.create(e.db,create_key='s'*20,project_id='controltest',rev=rev,
                           spec=Spec('once','UTC',1000),activate=True,by='fixture',at=999)
    scheduling.Scheduler(e.db).tick(1000);jid=e.db.reserve_next()
    with e.db.tx() as c:
        e.db.revise_task(c,e.db.job(jid)['task_id'],{**rev,'objective':'New objective'},'fixture')
    deliver(e.db,ch.project,jid)
    detail=e.db.intent(jid,'send_prompt')['detail']
    payload=json.loads(git(ch.remote,'show',remote_tip(ch)+':'+detail['assignment_path']))
    assert payload['objective']=='Specific separate objective' and payload['task_revision']==1


def test_wait_explanation_shows_control_fence_not_ready(channel):
    from orchestrator.wait_explanation import explain
    ch=channel;e=ch.env;blocked=job(ch)
    e.db.update_job(blocked,status='control_uncertain')
    queued=job(ch)
    assert e.db.reserve_next() is None
    view=explain(e.db,queued)
    assert view['control_blockers']==[{'id':blocked,'status':'control_uncertain'}]
    assert 'control_publication_wait' in [r['code'] for r in view['reasons']]
    assert 'queue_ready' not in [r['code'] for r in view['reasons']]


def test_workspace_keeps_older_control_uncertainty_visible_and_other_waiters_blocked(channel):
    from orchestrator.presentation import snapshot
    ch=channel;e=ch.env;first=job(ch)
    e.db.update_job(first,status='control_uncertain')
    j=e.db.job(first)
    second=job(ch,task_id=j['task_id'],task_revision=1)
    unrelated=job(ch)
    view=snapshot(e.db,e.cfg,{},1000)
    cards={t['id']:t for t in view['cards']}
    assert cards[j['task_id']]['column']=='blocked'
    assert cards[j['task_id']]['job']['id']==first
    assert cards[e.db.job(unrelated)['task_id']]['column']=='blocked'
    assert e.db.reserve_next() is None
