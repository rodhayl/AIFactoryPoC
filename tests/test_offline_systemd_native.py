"""Model the real systemctl show ExecStart observed across stop/start."""
import hashlib,json
import pytest
from test_offline_maintenance import worker,apply
from test_backup import state
from orchestrator.offline_maintenance import MaintenanceError
from orchestrator.bridge_manager import canonical

def volatile(w,s):
 original=w.run
 def run(args):
  text=original(args)
  if 'show' in args:
   status='start_time=[2026-11-13 09:38:57 CET] ; stop_time=[n/a] ; pid=1405646 ; code=(null) ; status=0/0' if s.active else 'start_time=[2026-11-13 09:38:57 CET] ; stop_time=[2026-11-13 12:40:01 CET] ; pid=1405646 ; code=exited ; status=0'
   text=text.replace('ignore_errors=no ; }','ignore_errors=no ; '+status+' ; }')
  return text
 w.run=run

def test_actual_show_metadata_does_not_block_backup_or_active_recovery(worker):
 state,w,s=worker;volatile(w,s)
 record=apply(w)
 assert record['outcome']=='verified' and record['phase']=='completed' and record['service_state']=='active'
 assert len([c for c in s.calls if 'stop' in c])==1 and len([c for c in s.calls if 'start' in c])==1

def legacy_uncertain(w,s):
 p=w.plan('backup','legacy-native-backup1');service=p['service']
 service['binding_sha256']=hashlib.sha256(canonical({'unit':w.unit,'scope':w.scope,'command':service['ExecStart']})).hexdigest()
 record={**p,'service':service,'phase':'uncertain','outcome':'unconfirmed','initially_active':True,'recovery_required':True}
 w._save(record);return record

def test_existing_volatile_hash_journal_reconciles_without_claiming_a_backup(worker):
 state,w,s=worker;volatile(w,s);legacy_uncertain(w,s);s.active=False
 result=w.recover_service('legacy-native-backup1')
 assert s.active and result['outcome']=='no_verified_backup' and result['phase']=='completed'
 assert not list(w.backup_root.iterdir()) and not any('stop' in c for c in s.calls)

@pytest.mark.parametrize('change',['executable','arguments','ignore_errors','configuration'])
def test_legacy_recovery_never_accepts_a_changed_unit_or_config(worker,change):
 state,w,s=worker;volatile(w,s);legacy_uncertain(w,s);s.active=False;original=w.run
 if change=='configuration':state.config.write_text(state.config.read_text()+'\n# changed\n')
 else:
  def run(args):
   text=original(args)
   if 'show' in args:
    if change=='executable':text=text.replace('/opt/aio/.venv/bin/python','/different/python')
    elif change=='arguments':text=text.replace('-m orchestrator','-B -m orchestrator')
    else:text=text.replace('ignore_errors=no','ignore_errors=yes')
   return text
  w.run=run
 with pytest.raises(MaintenanceError):w.recover_service('legacy-native-backup1')
 assert not s.active and not any('start' in c for c in s.calls)
