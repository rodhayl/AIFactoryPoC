"""Independent fault-oriented tests. All data/identities are temporary fixtures."""
import json
import sqlite3
from dataclasses import replace
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from orchestrator.access import AccessError, AccessPolicy, AUDIT, SETTING
from orchestrator.db import DB
from orchestrator.web import create_app
from test_orchestrator import env, H
from test_workspace import InertDispatcher

OWNER='ok@example.com'
OTHER='second@example.com'
NEW='third@example.com'
SECRET=b'z'*32

def policy(env, **kwargs):
    return AccessPolicy(env.cfg, env.db, SECRET, **kwargs)

def save(p, actor, logins, rev=0, key='A'*20):
    text='\n'.join(logins)
    revision=str(rev)
    return p.save(actor, text, revision, key, p.confirmation(actor,text,revision,key))

def test_absent_policy_is_readonly_and_current_config_exact(env):
    before=list(env.db.conn().iterdump())
    p=policy(env)
    assert p.snapshot()['logins']==(OWNER,)
    assert p.snapshot()['source']=='config'
    assert p.preview(OWNER, OWNER+'\n'+OTHER,'0','A'*20)['added']==[OTHER]
    assert list(env.db.conn().iterdump())==before

def test_actor_revocation_between_preview_and_commit(env):
    p=policy(env)
    save(p,OWNER,[OWNER,OTHER])
    token=p.confirmation(OTHER,OTHER+'\n'+OWNER+'\n'+NEW,'1','B'*20)
    save(p,OWNER,[OWNER],1,'C'*20)
    with pytest.raises(AccessError) as caught:
        p.save(OTHER,OTHER+'\n'+OWNER+'\n'+NEW,'1','B'*20,token)
    assert caught.value.status==403
    assert p.snapshot()['logins']==(OWNER,)
    assert len(p.history())==2

def test_audit_insert_failure_rolls_back_allowlist(env):
    p=policy(env)
    env.db.conn().execute("CREATE TRIGGER test_fail_audit BEFORE INSERT ON events WHEN NEW.kind='web_access.changed' BEGIN SELECT RAISE(ABORT, 'synthetic write error'); END")
    with pytest.raises(AccessError) as caught:save(p,OWNER,[OWNER,OTHER])
    assert caught.value.status==503
    assert env.db.one('SELECT * FROM settings WHERE key=?',(SETTING,)) is None
    assert not env.db.conn().in_transaction
    assert p.history()==[]

def test_restart_and_toml_fingerprint_fail_closed(env):
    p=policy(env);save(p,OWNER,[OWNER,OTHER])
    reopened=AccessPolicy(env.cfg,DB(env.db.path),SECRET)
    assert reopened.snapshot()['logins']==(OWNER,OTHER)
    for changed in (replace(env.cfg,allowed_logins=(OWNER,NEW)),replace(env.cfg,trading_sources=SimpleNamespace(allowed_logins=(OWNER,)))):
        with pytest.raises(AccessError) as caught:AccessPolicy(changed,DB(env.db.path),SECRET).snapshot()
        assert caught.value.status==503

def test_confirmation_cannot_change_actor_content_or_revision(env):
    p=policy(env);text=OWNER+'\n'+OTHER
    token=p.confirmation(OWNER,text,'0','A'*20)
    for a,t,r,k in ((OTHER,text,'0','A'*20),(OWNER,text+'\n'+NEW,'0','A'*20),(OWNER,text,'1','A'*20),(OWNER,text,'0','B'*20)):
        with pytest.raises(AccessError) as caught:p.save(a,t,r,k,token)
        assert caught.value.status==403
    assert p.snapshot()['source']=='config'

@pytest.mark.parametrize('version',[True,1.0])
def test_corrupt_policy_version_type_fail_closed(env,version):
    p=policy(env);save(p,OWNER,[OWNER,OTHER])
    value=json.loads(env.db.one('SELECT value FROM settings WHERE key=?',(SETTING,))['value'])
    value['version']=version
    env.db.conn().execute('UPDATE settings SET value=? WHERE key=?',(json.dumps(value),SETTING))
    with pytest.raises(AccessError) as caught:p.snapshot()
    assert caught.value.status==503

@pytest.mark.parametrize('bad',[None,12,False,{},[None]])
def test_corrupt_audit_entry_does_not_disable_editor(env,bad):
    value={'revision':1,'by':OWNER,'before':bad,'after':[OWNER,OTHER],'request_key':'A'*20}
    env.db.conn().execute('INSERT INTO events(at,kind,message) VALUES(?,?,?)',(10,AUDIT,json.dumps(value)))
    app=create_app(env.cfg,env.db,InertDispatcher(),env.herdr,SECRET)
    with TestClient(app,client=('127.0.0.1',5000),raise_server_exceptions=False) as client:
        response=client.get('/settings/access',headers=H)
    assert response.status_code==200
    assert 'Registro no interpretable' in response.text
    assert len(env.db.rows('SELECT * FROM events WHERE kind=?',(AUDIT,)))==1

def test_commit_failure_does_not_leave_dirty_authority_connection(env,monkeypatch):
    p=policy(env);real=env.db.conn()
    class Proxy:
        def __getattr__(self,name):return getattr(real,name)
        def execute(self,sql,*args):
            if sql=='COMMIT':raise sqlite3.OperationalError('synthetic commit busy')
            return real.execute(sql,*args)
    monkeypatch.setattr(env.db,'conn',lambda:Proxy())
    with pytest.raises(AccessError) as caught:save(p,OWNER,[OWNER,OTHER])
    assert caught.value.status==503
    assert not real.in_transaction
    assert p.snapshot()['logins']==(OWNER,)


def test_access_never_joins_or_rolls_back_foreign_transaction(env):
    p=policy(env);connection=env.db.conn()
    connection.execute('BEGIN IMMEDIATE')
    connection.execute("INSERT INTO settings(key,value) VALUES('fixture_foreign','pending')")
    with pytest.raises(AccessError) as caught:save(p,OWNER,[OWNER,OTHER])
    assert caught.value.status==503
    assert connection.in_transaction
    assert connection.execute("SELECT value FROM settings WHERE key='fixture_foreign'").fetchone()[0]=='pending'
    assert connection.execute('SELECT * FROM settings WHERE key=?',(SETTING,)).fetchone() is None
    with pytest.raises(AccessError) as caught:p.snapshot()
    assert caught.value.status==503
    connection.execute('ROLLBACK')


def test_error_after_actual_commit_is_reconciled_not_reapplied(env,monkeypatch):
    p=policy(env);real=env.db.conn()
    class Proxy:
        def __getattr__(self,name):return getattr(real,name)
        def execute(self,sql,*args):
            result=real.execute(sql,*args)
            if sql=='COMMIT':raise sqlite3.OperationalError('synthetic lost commit acknowledgement')
            return result
    monkeypatch.setattr(env.db,'conn',lambda:Proxy())
    with pytest.raises(AccessError) as caught:save(p,OWNER,[OWNER,OTHER])
    assert caught.value.status==503
    assert not real.in_transaction
    assert p.snapshot()['logins']==(OWNER,OTHER)
    monkeypatch.setattr(env.db,'conn',lambda:real)
    assert save(p,OWNER,[OWNER,OTHER])=={'revision':1,'changed':False}
    assert len(p.history())==1




def test_commit_and_rollback_failure_discard_only_dirty_thread_connection(env,monkeypatch):
    p=policy(env);original_conn=env.db.conn;real=original_conn()
    class Proxy:
        def __getattr__(self,name):return getattr(real,name)
        def execute(self,sql,*args):
            if sql in ('COMMIT','ROLLBACK'):raise sqlite3.OperationalError('synthetic transaction I/O failure')
            return real.execute(sql,*args)
    monkeypatch.setattr(env.db,'conn',lambda:Proxy())
    with pytest.raises(AccessError) as caught:save(p,OWNER,[OWNER,OTHER])
    assert caught.value.status==503
    monkeypatch.setattr(env.db,'conn',original_conn)
    fresh=env.db.conn()
    assert fresh is not real
    assert not fresh.in_transaction
    assert p.snapshot()['logins']==(OWNER,)
    assert p.history()==[]

