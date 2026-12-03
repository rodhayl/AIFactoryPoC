"""Independent producer audit: synthetic bare Git only; no project publication."""
import sys, threading
from pathlib import Path
from test_control_delivery import channel, env, git, job, remote_tip, BRANCH, CONTROL
from orchestrator.control_delivery import GitPublisher, deliver

def test_single_push_under_concurrent_recovery(channel):
    ch=channel; jid=job(ch); ch.env.db.reserve_next()
    ready=threading.Barrier(2); called=[]; errors=[]
    class Concurrent(GitPublisher):
        def build(self,*args):
            value=super().build(*args); ready.wait(timeout=5); return value
        def publish(self,commit):
            called.append(commit); super().publish(commit)
    def call():
        try: deliver(ch.env.db,ch.project,jid,publisher_factory=Concurrent)
        except BaseException as exc: errors.append(repr(exc))
    workers=[threading.Thread(target=call) for _ in range(2)]
    for w in workers: w.start()
    for w in workers: w.join(10)
    assert not errors, errors
    assert len(called)==1, f'{len(called)} push attempts, status={ch.env.db.job(jid)["status"]}'

def test_remote_mutation_does_not_publish_to_unpinned_destination(channel):
    ch=channel; jid=job(ch)
    other=ch.remote.parent/'other.git'
    git(ch.repo, 'clone','--bare',str(ch.remote),str(other))
    original_tip=remote_tip(ch)
    class Changed(GitPublisher):
        def build(self,*args):
            commit=super().build(*args)
            git(ch.repo,'remote','set-url','origin',str(other))
            return commit
    deliver(ch.env.db,ch.project,jid,publisher_factory=Changed)
    assert git(other,'rev-parse','refs/heads/'+BRANCH).decode().strip()==original_tip, 'Published scheduled instructions to another remote after verify'

def test_no_unrelated_tags_pushed(channel):
    ch=channel; jid=job(ch)
    git(ch.repo,'tag','-a','private-unrelated-tag','-m','Synthetic unrelated metadata')
    git(ch.repo,'config','push.followTags','true')
    deliver(ch.env.db,ch.project,jid)
    assert not git(ch.remote,'tag','-l'), 'Push included unrelated annotated tag'

def test_no_ancestor_path_replaced(channel):
    ch=channel
    (ch.repo/'docs/assignments').write_text('Existing unrelated regular file')
    git(ch.repo,'add','docs/assignments');git(ch.repo,'commit','-m','Synthetic existing file')
    git(ch.repo,'push','origin',BRANCH)
    jid=job(ch); before=remote_tip(ch)
    deliver(ch.env.db,ch.project,jid)
    assert remote_tip(ch)==before, 'Assignment directory replaced an existing tracked file'

def test_stale_preparation_error_cannot_erase_another_publish_intent(channel):
    from orchestrator.control_delivery import DeliveryError
    ch=channel; jid=job(ch); before=remote_tip(ch)
    class Crash(BaseException): pass
    class CrashedAfterPush(GitPublisher):
        def publish(self,commit):
            super().publish(commit)
            raise Crash()
    class StalePreparation(GitPublisher):
        def verify(self):
            try: deliver(ch.env.db,ch.project,jid,publisher_factory=CrashedAfterPush)
            except Crash: pass
            raise DeliveryError('Synthetic stale preparation error')
    deliver(ch.env.db,ch.project,jid,publisher_factory=StalePreparation)
    assert remote_tip(ch)!=before, 'Fixture did not publish'
    intent=ch.env.db.intent(jid,'send_prompt')
    assert intent['state'] in ('in_flight','uncertain') and intent['detail'].get('commit'), f'Retained publication erased: {intent}'

def test_executable_pre_push_hook_is_not_run_or_bypassed(channel):
    ch=channel; jid=job(ch); before=remote_tip(ch)
    sentinel=ch.repo/'hook-ran'
    hook=ch.repo/'.git/hooks/pre-push'
    hook.write_text(f'#!/bin/sh\ntouch "{sentinel}"\nexit 0\n')
    hook.chmod(0o700)
    deliver(ch.env.db,ch.project,jid)
    assert not sentinel.exists() and remote_tip(ch)==before
    assert ch.env.db.job(jid)['status']=='control_blocked'

def test_late_url_rewrite_does_not_redirect_publication(channel):
    ch=channel; jid=job(ch); before=remote_tip(ch)
    other=ch.remote.parent/'rewrite-other.git'
    git(ch.repo, 'clone','--bare',str(ch.remote),str(other))
    class Rewritten(GitPublisher):
        def build(self,*args):
            result=super().build(*args)
            git(ch.repo,'config',f'url.{other}.insteadOf',str(ch.remote))
            return result
    deliver(ch.env.db,ch.project,jid,publisher_factory=Rewritten)
    assert remote_tip(ch)==before
    assert git(other,'rev-parse','refs/heads/'+BRANCH).decode().strip()==before
    assert ch.env.db.intent(jid,'send_prompt')['detail'].get('commit')
