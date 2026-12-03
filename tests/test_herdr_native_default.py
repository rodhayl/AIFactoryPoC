"""Regressions from official v0.9.5 default-session JSON and the installed unit."""
import hashlib,json
import pytest
from test_herdr_maintenance import runtime
from test_remote_lifecycle import machine as bridge_machine
from orchestrator.herdr_maintenance import HerdrMaintenance
from orchestrator.remote_bridge import RemoteBridgeError

def configured(r, session, response_session=None, missing=False, wrong_socket=False):
 p=json.loads(r.profile.read_text());p['session']=session;r.profile.write_text(json.dumps(p))
 original=r.new().runner
 def runner(argv,env):
  if argv[1:3]==['--session',session]:
   if argv[3:]==['status','server','--json']:
    data={'status':'running','running':True,'version':'0.9.5','protocol':22,'socket':'/wrong' if wrong_socket else r.m.local.herdr_socket}
    if not missing:data['session']=response_session
    return 0,json.dumps(data)
   argv=[argv[0],'--session','managed',*argv[3:]]
  return original(argv,env)
 return HerdrMaintenance(r.m.config,profile_path=r.profile,base=r.m.lifecycle(),runner=runner)

def test_native_default_null_is_a_real_runtime_not_an_unknown_one(runtime):
 r=runtime;lc=configured(r,'default');state=lc.runtime(require_idle=True,require_identity=True)
 assert state['server_version']=='0.9.5' and state['agents'][0]['identity']=='verified'
 assert not any(a[0]=='systemctl' and a[2] in ('stop','start') for a in r.calls)

@pytest.mark.parametrize('options',[{'session':'named'},{'session':'default','missing':True},{'session':'default','wrong_socket':True}])
def test_null_session_does_not_substitute_for_another_runtime(runtime,options):
 with pytest.raises(RemoteBridgeError):configured(runtime,**options).runtime()

def test_status_read_of_pinned_legacy_unit_does_not_authorize_mutation(runtime):
 r=runtime;r.unit.write_text('[Unit]\nDescription=Existing runtime\n[Service]\nExecStart='+r.m.local.herdr_bin+' server\nEnvironment=PATH=/usr/bin:/bin\n')
 p=json.loads(r.profile.read_text());p['unit_sha256']=hashlib.sha256(r.unit.read_bytes()).hexdigest();r.profile.write_text(json.dumps(p))
 lc=configured(r,'default');plan=lc.plan('herdr_status',release=r.m.tmp/'release1')
 assert plan['component_status']['service_binding']=='unverified'
 assert plan['component_status']['server_version']=='0.9.5'
 for action in ['herdr_stop','herdr_start','herdr_restart','herdr_update']:
  with pytest.raises(RemoteBridgeError):lc.plan(action,release=r.m.tmp/'release1')
 assert not any(a[0]=='systemctl' and a[2] in ('stop','start','enable') for a in r.calls)
 assert not lc.state.exists()
