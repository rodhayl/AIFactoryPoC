"""UI setting -> persistent instance DB -> actual argv of a controlled child process."""
import json
import time
from pathlib import Path
from dataclasses import replace
from starlette.testclient import TestClient
from test_workspace import HDR, InertDispatcher
from test_goal_recovery_live import Inputs
from test_orchestrator import env  # noqa: F401
from test_acp_executor import fake
from orchestrator.acp_executor import managed_connection
from orchestrator.acp_backends import PROVIDERS
from orchestrator.web import create_app
from orchestrator import agy_policy

def test_own_instance_settings_live_argv_csrf_scope_and_persistence(env,tmp_path):
    cfg=replace(env.cfg,allowed_logins=(HDR['tailscale-user-login'],))
    conn=managed_connection(env.db)
    app=create_app(cfg,env.db,InertDispatcher(),env.herdr,b'x'*32)
    def launch(name):
        folder=tmp_path/name/'checkout';folder.parent.mkdir(exist_ok=True)
        p=Path(fake(folder,name,'success','bound'))
        raw=p.read_text()
        raw=raw.replace('if sys.argv[1:] != expected:',"pathlib.Path('actual-argv.json').write_text(json.dumps(sys.argv[1:]))\nif False:")
        p.write_text(raw)
        with conn(str(p),str(folder),'bound') as c:c.capabilities(time.monotonic()+3)
        return json.loads((folder/'actual-argv.json').read_text())
    with TestClient(app,client=('127.0.0.1',4000)) as c:
        page='/settings/system';action=page+'/agy-tools'
        def html():return c.get(page,headers=HDR).text
        def post(data):return c.post(action,headers=HDR,data=data,follow_redirects=False).status_code
        assert 'probablemente se detendrá' in html() and launch('agy7')==['acp']
        csrf=Inputs(html()).csrf
        form={'csrf':csrf,'revision':'0','enabled':'1'}
        assert post({**form,'csrf':'wrong'})==403 and not agy_policy.enabled(env.db)
        assert post(form)==303 and agy_policy.read(env.db)=={'enabled':True,'revision':1}
        assert 'Activado: ejecutar sin preguntar' in html()
        for agy in PROVIDERS['antigravity'].launchers:
            assert launch(agy)==['acp','--dangerously-skip-permissions']
        assert launch('droid')==['exec','--output-format','acp']
        assert launch('claude-agent-acp')==[]
        assert post({**form,'enabled':'0'})==409 and agy_policy.enabled(env.db)
        assert post({**form,'enabled':'0','revision':'1'})==303 and launch('agy7')==['acp']
        assert 'probablemente se detendrá' in html() and len(env.db.rows("SELECT * FROM events WHERE kind='managed_agy_policy'"))==2
        assert not env.db.jobs()

def test_no_authority_from_a_bad_stored_value(env):
    env.db.conn().execute("INSERT INTO settings(key,value) VALUES (?,?)",(agy_policy.KEY,'{"enabled":"yes"}'))
    assert not agy_policy.enabled(env.db)
