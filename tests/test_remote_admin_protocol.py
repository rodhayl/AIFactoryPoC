"""Real Lifecycle/file/SQLite tests with inert systemd, no SSH or actual agents."""
from copy import deepcopy
import pytest

from orchestrator.remote_admin import handle, SCHEMA, journal
from test_remote_lifecycle import machine  # noqa: F401


def request(m, action='install', rid='protocol-request-00001', recovery=None):
    return {'schema': SCHEMA, 'request_id':rid, 'machine_id':'vm1', 'authority_id':'central',
            'config':str(m.config), 'scope':'user', 'action':action, 'release':str(m.tmp/'release1'),
            'apply':False, 'expected_sha':None, 'expected_plan':None, 'recovery':recovery}


def plan(m,r):return handle(r, lambda *a,**k:m.lifecycle())['result']


def apply(m,r,p):
    return plan(m,{**r,'apply':True,'expected_sha':p['release']['sha'],'expected_plan':p['plan_token']})


def recovery(r,p,ancestors=None):
    return {'id':r['request_id'],'action':r['action'],'expected_sha':p['release']['sha'],
            'expected_plan':p['plan_token'],'ancestors':ancestors or []}


def test_install_and_retry_use_same_retained_receipt(machine):
    m=machine;r=request(m);p=plan(m,r)
    assert not m.unit.exists() and not (m.tmp/'state').exists()
    done=apply(m,r,p)
    assert done['verified'] and m.unit.exists() and m.active
    starts=sum(x[0]=='systemctl' and 'start' in x for x in m.calls)
    assert apply(m,r,p)==done
    assert sum(x[0]=='systemctl' and 'start' in x for x in m.calls)==starts


def test_lost_success_recovers_exact_original_without_restart(machine):
    m=machine;r=request(m);p=plan(m,r);apply(m,r,p)
    rev=request(m,'review','protocol-recovery-00001',recovery(r,p));rp=plan(m,rev)
    starts=sum(x[0]=='systemctl' and 'start' in x for x in m.calls)
    result=apply(m,rev,rp)
    assert result['recovery_of']==r['request_id'] and result['verified']
    assert sum(x[0]=='systemctl' and 'start' in x for x in m.calls)==starts
    with pytest.raises(ValueError):apply(m,r,p)


def test_never_received_install_is_fenced_without_installing(machine):
    m=machine;r=request(m);p=plan(m,r)
    rev=request(m,'review','protocol-recovery-00001',recovery(r,p));rp=plan(m,rev)
    assert rp['recovery_no_effect'] and not m.unit.exists()
    assert apply(m,rev,rp)['verified'] and not m.unit.exists() and not m.active
    with pytest.raises(ValueError):apply(m,r,p)


def test_recovery_of_lost_recovery_fences_only_chain(machine):
    m=machine;r=request(m);p=plan(m,r)
    rev=request(m,'review','protocol-recovery-00001',recovery(r,p));rp=plan(m,rev)
    apply(m,rev,rp)  # reply lost; both requests are still uncertain in central UI
    ancestor={k:v for k,v in recovery(r,p).items() if k!='ancestors'}
    newer=request(m,'review','protocol-recovery-00002',recovery(rev,rp,[ancestor]))
    np=plan(m,newer);result=apply(m,newer,np)
    assert result['verified'] and not m.unit.exists() and not m.active
    for old,op in ((r,p),(rev,rp)):
        with pytest.raises(ValueError):apply(m,old,op)
    rows=journal(m.tmp/'state/admin-requests.json')
    assert rows[r['request_id']]['reconciliation']==newer['request_id']
    assert rows[rev['request_id']]['reconciliation']==newer['request_id']


def test_partial_lifecycle_failure_can_complete_through_exact_review(machine):
    m=machine;r=request(m);p=plan(m,r);m.fail_start=True
    with pytest.raises(ValueError):apply(m,r,p)
    assert journal(m.tmp/'state/admin-requests.json')[r['request_id']]['phase']=='prepared'
    with pytest.raises(ValueError):apply(m,r,p)
    rev=request(m,'review','protocol-recovery-00001',recovery(r,p));rp=plan(m,rev)
    assert apply(m,rev,rp)['verified'] and m.active


def test_wrong_original_or_stale_wrapper_token_never_changes_service(machine):
    m=machine;r=request(m);p=plan(m,r);apply(m,r,p)
    rev=request(m,'review','protocol-recovery-00001',recovery(r,p));rev['recovery']['expected_sha']='f'*40
    rp=plan(m,rev)
    before=deepcopy(m.calls)
    with pytest.raises(ValueError):apply(m,rev,rp)
    assert not any('stop' in x or 'start' in x for x in m.calls[len(before):])
