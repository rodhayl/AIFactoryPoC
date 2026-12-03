import os,stat,sys,json
from pathlib import Path
import pytest
from orchestrator.remote_preparation import runner
from test_remote_preparation_web import wizard
from test_orchestrator import env
from test_workspace import HDR


def test_native_preparation_child_creates_private_artifacts_without_chmod(tmp_path):
 target=tmp_path/'new-venv';previous=os.umask(0o002)
 try:
  code='import pathlib; p=pathlib.Path('+repr(str(target))+'); p.mkdir(); (p/"created").write_text("owned")'
  status,_=runner([sys.executable,'-c',code],env=dict(os.environ))
  assert status==0 and stat.S_IMODE(target.stat().st_mode)==0o700
  assert stat.S_IMODE((target/'created').stat().st_mode)==0o600
  # No parent-process policy change and no modification of existing artifacts.
  check=os.umask(0o002);assert check==0o002
 finally:os.umask(previous)

@pytest.mark.parametrize('action,offered',[('review',True),('prepare_release',False)])
def test_partial_preparation_gui_offers_only_explicit_recovery_not_retry(wizard,action,offered):
 c,m,_=wizard
 m.admin.records=lambda mid:[dict(id='r'*24,action=action,phase='prepared',created_at=1,by='owner',plan=dict(component='release_preparation',release={'sha':'a'*40},unit='',authority_id='central',bindings=[],plan_token='b'*64,observed={'preparation_status':'requirements_pending'},diagnostics=[{'message':'Partial own environment needs reconciliation'}],progress=[]))]
 page=c.get('/machines/machine',headers=HDR);assert page.status_code==200
 assert ('/maintenance/'+('r'*24)+'/apply' in page.text)==offered
 assert not m.admin.calls
