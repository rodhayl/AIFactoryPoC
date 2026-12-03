"""Exercise the installed bridge contracts using a controlled ACP stdio process."""
from dataclasses import asdict, replace
import json
from pathlib import Path
import subprocess
import sys
import time

import pytest

from orchestrator.acp_backends import LAUNCHERS, PROVIDERS
from orchestrator.acp_executor import AcpError, AcpExecutor
from orchestrator.local_agent_bridge import LocalAgentConfig, initialize_local_bridges, parse_project_configs
from orchestrator.remote_bridge import Journal, parse_config
from orchestrator.remote_machines import native_terminal_receipt
from test_local_project_bridges import multi  # noqa: F401
from test_local_agent_bridge import local  # noqa: F401
from test_orchestrator import env  # noqa: F401

SERVER = r"""
import json, pathlib, sys, time
name = pathlib.Path(sys.argv[0]).name
expected = {'droid': ['exec', '--output-format', 'acp'], 'droid-alt-acp': ['exec', '--output-format', 'acp'],
            'claude-agent-acp': []}.get(name, ['acp'])
if sys.argv[1:] != expected:
    raise SystemExit(2)
provider_name = {'droid': '@factory/cli', 'droid-alt-acp': '@factory/cli',
                 'claude-agent-acp': '@agentclientprotocol/claude-agent-acp'}.get(name, 'Antigravity ACP Server')
root = pathlib.Path.cwd()
case = (root / 'scenario').read_text()
session = (root / 'session-id').read_text()
def emit(**msg):
    print(json.dumps({'jsonrpc':'2.0',**msg}),flush=True)
def reply(req, result):
    emit(id=req['id'],result=result)
for line in sys.stdin:
    req=json.loads(line)
    method=req.get('method')
    if method=='initialize':
        caps={'list':{},'resume':{}}
        if case=='load':caps.pop('resume')
        reply(req,{'protocolVersion':1,'agentInfo':{'name':'foreign provider' if case=='wrong_provider' else provider_name},
                   'agentCapabilities':{'loadSession':case=='load','sessionCapabilities':caps}})
    elif method=='session/new':
        assert req['params']=={'cwd':str(root),'mcpServers':[]}
        with (root/'creations').open('a') as f:f.write('new\n')
        if case in ('new_unsupported','new_internal_error'):
            emit(id=req['id'],error={'code':-32601 if case=='new_unsupported' else -32603,'message':'fixture'})
            continue
        if case=='new_missing':
            sys.exit(0)
        if case=='new_permission':
            emit(id=91,method='session/request_permission',params={'sessionId':session})
            continue
        reply(req,{'sessionId':session,'cwd':'/other' if case=='new_wrong' else str(root)})
    elif method=='session/list':
        if case=='slow_inventory':
            time.sleep(.55)
        if case=='list_error':
            emit(id=req['id'],error={'code':-32603,'message':'private diagnostic'})
            continue
        if case=='paging' and not req['params'].get('cursor'):
            reply(req,{'sessions':[],'nextCursor':'page-2'});continue
        reply(req,{'sessions':[{'sessionId':'wrong' if case=='id' else session,
                               'cwd':'/other' if case=='cwd' else str(root)}]})
    elif method in ('session/resume','session/load'):
        if case=='resume_eof': sys.exit(0)
        assert (method=='session/load') == (case=='load')
        assert req['params']=={'sessionId':session,'cwd':str(root),'mcpServers':[]}
        reply(req,{'sessionId':'different' if case=='other_resume' else session})
    elif method=='session/prompt':
        assert req['params']['sessionId']==session
        with (root/'prompts').open('a') as f:f.write(pathlib.Path(sys.argv[0]).name+'\n')
        (root/'prompt-text').write_text(req['params']['prompt'][0]['text'])
        if case in ('lost','new_prompt_lost'):sys.exit(0)
        if case=='timeout':
            time.sleep(30);sys.exit(0)
        if case=='permission':
            emit(id=80,method='session/request_permission',params={'sessionId':session})
            received=json.loads(sys.stdin.readline())
            assert received['result']=={'outcome':{'outcome':'cancelled'}}
        if case=='progress_then_tool':
            emit(method='session/update',params={'sessionId':session,'update':{'sessionUpdate':'agent_message_chunk',
                 'content':{'type':'text','text':'Voy a comprobar el archivo.'}}})
            emit(method='session/update',params={'sessionId':session,'update':{'sessionUpdate':'tool_call',
                 'toolCallId':'checked','title':'Inspect the fixture'}})
        text='invalid' if case=='invalid' else json.dumps({'outcome':'completed','summary':'Done',
                'criteria':[{'id':1,'met':case!='unmet','evidence':'Fixture evidence'}]})
        if case == 'two_checks':
            text=json.dumps({'outcome':'completed','summary':'Dos comprobaciones informadas por el ejecutor de prueba',
                             'criteria':[{'id':n,'met':True,'evidence':'Observación del banco'} for n in (1,2)]})
        if case in ('operator_note', 'operator_note_partial'):
            first = len((root/'prompts').read_text().splitlines()) == 1
            tech = 'El recibo terminal acredita que el agente terminó.'
            human = 'La aceptación humana queda pendiente hasta que el operador revise la entrega.'
            partial = first and case == 'operator_note_partial'
            answer = tech if partial else (tech+' '+human if first else human)
            text = json.dumps({'outcome':'failed' if partial else 'completed','summary':answer,
                               'criteria':[{'id':1,'met':True,'evidence':tech},
                                           {'id':2,'met':not partial,'evidence':'Pendiente' if partial else human}]})
        if case in ('fenced', 'fenced_extra'):
            text = '```json\n' + text + '\n```' + ('\nextra' if case == 'fenced_extra' else '')
        for chunk in (text[:10],text[10:]):
            emit(method='session/update',params={'sessionId':'foreign' if case=='foreign_update' else session,
                 'update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':chunk}}})
        if case=='busy':
            limit=time.monotonic()+5
            while not (root/'finish').exists() and time.monotonic()<limit:time.sleep(.01)
        emit(id=999 if case=='wrong_ack' else req['id'],
             result={'stopReason':'cancelled' if case=='cancelled' else 'end_turn'})
    else:
        raise AssertionError(method)
"""


def fake(root, profile, scenario, session='bound-session'):
    root.mkdir(exist_ok=True)
    (root/'scenario').write_text(scenario)
    (root/'session-id').write_text(session)
    exe = root.parent/profile
    exe.write_text(f'#!{sys.executable}\n'+SERVER)
    exe.chmod(0o700)
    if profile == 'claude-agent-acp':
        cli = exe.with_name('claude')
        logged_in = scenario != 'logged_out'
        cli.write_text(f'#!{sys.executable}\nimport json, sys\n'
                       "assert sys.argv[1:] == ['auth', 'status', '--json']\n"
                       f'print(json.dumps(dict(loggedIn={logged_in})))\nraise SystemExit({int(not logged_in)})\n')
        cli.chmod(0o700)
    return str(exe)


def wait(executor, command, timeout=30):
    deadline=time.monotonic()+timeout
    while command in executor.active and time.monotonic()<deadline:
        time.sleep(.01)
    assert command not in executor.active


@pytest.mark.parametrize('profile', sorted(LAUNCHERS))
def test_profiles_use_exact_executable_and_one_prompt(tmp_path,profile):
    project=tmp_path/'project'
    cmd=fake(project,profile,'busy')
    journal=Journal(tmp_path/'journal.sqlite','machine','authority')
    executor=AcpExecutor(journal)
    request={'command_id':'command','payload':{'instructions':'Complete the fixture','criteria':['evidence']}}
    assert executor.discover(cmd,'bound-session',str(project))=={'agent_status':'unknown','verified':True}
    assert not (project/'prompts').exists()
    executor.dispatch(cmd,'bound-session',project,request)
    executor.dispatch(cmd,'bound-session',project,request)
    with pytest.raises(AcpError):
        executor.dispatch(cmd,'bound-session',project,{**request,'payload':{**request['payload'],'instructions':'Changed'}})
    deadline=time.monotonic()+3
    while executor._row('command')['state']!='OBSERVED' and time.monotonic()<deadline:
        time.sleep(.01)
    with pytest.raises(AcpError, match='pendiente'):
        executor.dispatch(str(tmp_path/'agy7'),'bound-session',project,{**request,'command_id':'peer'})
    state, _ = executor.observe(cmd,'bound-session',project,None,request)
    assert state['technical_status']=='running'
    (project/'finish').touch()
    wait(executor,'command')
    assert (project/'prompts').read_text().splitlines()==[profile]
    restarted=AcpExecutor(journal)
    result,state=restarted.observe(cmd,'bound-session',project,None,request)
    assert result['technical_status']=='succeeded' and state=='RECONCILED'
    backend = LAUNCHERS[profile]
    remote = {'backend': backend, 'id': 'command', 'result': result, 'identity': {'thread_id': 'bound-session'}}
    assert native_terminal_receipt(remote, result)
    assert not native_terminal_receipt({**remote, 'identity': {'thread_id': 'foreign'}}, result)
    assert not native_terminal_receipt({**remote, 'backend': 'droid' if backend == 'claude' else 'claude'}, result)


def test_linked_session_inventory_can_exceed_startup_budget(tmp_path, monkeypatch):
    monkeypatch.setattr('orchestrator.acp_executor.START_TIMEOUT', .25)
    monkeypatch.setattr('orchestrator.acp_executor.SESSION_SETUP_TIMEOUT', 3)
    project = tmp_path / 'project'
    launcher = fake(project, 'agy', 'slow_inventory')
    executor = AcpExecutor(Journal(tmp_path / 'journal.sqlite', 'machine', 'authority'))
    request = {'command_id': 'slow-inventory', 'payload': {'instructions': 'Test', 'criteria': ['Evidence']}}
    assert executor.discover(launcher, 'bound-session', str(project))['verified']
    assert not (project / 'prompts').exists()
    executor.dispatch(launcher, 'bound-session', project, request)
    wait(executor, 'slow-inventory')
    executor.dispatch(launcher, 'bound-session', project, request)
    assert (project / 'prompts').read_text().splitlines() == ['agy']
    assert executor.observe(launcher, 'bound-session', project, None, request)[0]['technical_status'] == 'succeeded'


def test_note_is_sampled_only_after_acp_initialization(tmp_path, monkeypatch):
    from orchestrator.acp_executor import StdioClient
    project = tmp_path / 'project'
    launcher = fake(project, 'agy', 'success')
    executor = AcpExecutor(Journal(tmp_path / 'journal.sqlite', 'machine', 'authority'))
    original = StdioClient.initialize
    initialized = []
    def initialize(client, *args):
        original(client, *args)
        initialized.append(True)
    def ready():
        assert initialized == [True]
        return '\nNote ready during initial verification.'
    monkeypatch.setattr(StdioClient, 'initialize', initialize)
    request = {'command_id': 'prepared-before-wire', 'payload': {'instructions': 'Original', 'criteria': ['Evidence']}}
    assert executor.dispatch(launcher, 'bound-session', project, request, ready_auxiliary=ready)
    wait(executor, 'prepared-before-wire')
    executor.dispatch(launcher, 'bound-session', project, request, ready_auxiliary=ready)
    assert (project/'prompt-text').read_text().endswith('Note ready during initial verification.')
    assert (project/'prompts').read_text().splitlines() == ['agy']


@pytest.mark.parametrize(('case','n','status','terminal'), [
    ('id',0,'failed',True),('cwd',0,'failed',True),('list_error',0,'failed',True),
    ('other_resume',0,'failed',True),('load',1,'succeeded',True),('paging',1,'succeeded',True),
    ('permission',1,'failed',True),('invalid',1,'failed',True),('unmet',1,'failed',True),
    ('fenced',1,'succeeded',True),('fenced_extra',1,'failed',True),
    ('cancelled',1,'failed',True),('lost',1,'unknown',False),('wrong_ack',1,'unknown',False),
    ('foreign_update',1,'unknown',False),('timeout',1,'unknown',False),
])
def test_failure_and_recovery(tmp_path,monkeypatch,case,n,status,terminal):
    if case=='timeout':
        monkeypatch.setattr('orchestrator.acp_executor.TURN_TIMEOUT',.25)
    project=tmp_path/'project'
    cmd=fake(project,'agy2',case)
    journal=Journal(tmp_path/'journal.sqlite','machine','authority')
    request={'command_id':'command','payload':{'instructions':'Fixture','criteria':['criterion']}}
    e=AcpExecutor(journal)
    e.dispatch(cmd,'bound-session',project,request)
    wait(e,'command')
    e=AcpExecutor(journal)
    e.dispatch(cmd,'bound-session',project,request)
    result,state=e.observe(cmd,'bound-session',project,None,request)
    assert result['technical_status']==status
    assert (state=='RECONCILED')==terminal
    assert 'private diagnostic' not in json.dumps(result)
    assert ((project/'prompts').read_text().splitlines() if n else [])==['agy2']*n
    if not n:assert not (project/'prompts').exists()
    with pytest.raises(AcpError):
        e.observe(cmd,'other',project,None,request)


def test_remote_bridge_config_allows_mixed_backends_without_accepting_unpinned_commands(tmp_path):
    base=dict(machine_id='machine',authority_id='authority',local_config=str(tmp_path/'aio.toml'),
              state_dir=str(tmp_path/'state'))
    binding=dict(project_id='design',agent_id='agy7',thread_id='agy-conversation',
                 backend='antigravity',agy_launcher=str(tmp_path/'agy7'))
    codex=dict(project_id='design',agent_id='codex',thread_id='codex-conversation',
               backend='codex',native_endpoint='ws://127.0.0.1:1234')
    assert [b.backend for b in parse_config({**base,'bindings':[binding,codex]}).bindings]==['antigravity','codex']
    for change in ({'agy_launcher':'agy7'}, {'agy_launcher':str(tmp_path/'run-anything')},
                   {'native_endpoint':'ws://127.0.0.1:1234'}, {'pane_id':'pane'}, {'dispatch_enabled':True}):
        with pytest.raises(ValueError):
            parse_config({**base,'bindings':[{**binding,**change}]})
    with pytest.raises(ValueError):
        parse_config({**base,'bindings':[binding,{**binding,'agent_id':'alias','agy_launcher':str(tmp_path/'agy2')}]})


@pytest.mark.parametrize(('launcher', 'agent_id'), [('agy3', 'agy3'), ('droid', 'droid'),
                                                    ('droid-alt-acp', 'droid-alt'), ('claude-agent-acp', 'claude')])
def test_same_project_codex_and_acp_available_on_web_and_dispatch_exact_profile(multi, launcher, agent_id):
    from starlette.testclient import TestClient
    from orchestrator.web import create_app
    from test_workspace import HDR, InertDispatcher
    from test_remote_web import fields

    x=multi
    project=Path(x.design.project_path)
    machine, session = 'design-' + agent_id, agent_id + '-design-session'
    backend = LAUNCHERS[launcher]
    title = PROVIDERS[backend].label + ' (ACP)'
    executable = fake(project, launcher, 'success', session)
    owner=x.cfg.local_agent_bridge
    codex=replace(x.design,native_endpoint='ws://127.0.0.1:1234')
    acp = LocalAgentConfig(machine, 'design', agent_id, session, str(project),
                           enabled=True, dispatch_enabled=True, handoff_confirmed=True,
                           **{('agy_launcher' if backend == 'antigravity' else 'acp_launcher'): executable})
    entries=parse_project_configs([asdict(codex),asdict(acp)],Path(owner.project_path),owner)
    x.cfg=replace(x.cfg,local_project_bridges=entries)
    x.m.cfg=x.cfg
    initialize_local_bridges(x.m,x.h)
    # Test metadata for the Codex profile. No Codex dispatch is needed here.
    x.m.local_runtime(codex.machine_id).adapter.native.identity=lambda *_: {'agent_status':'idle'}
    c=x.m.get_machine(codex.machine_id)
    x.m.verify(c['id'],c['revision'],'owner','verify-mixed-codex-profile')
    m=x.m.get_machine(machine)
    m=x.m.verify(m['id'],m['revision'],'owner','verify-acp-profile')
    x.m.action(m['id'],'activate',m['revision'],'activate-acp-profile','owner')
    app=create_app(x.cfg,x.db,InertDispatcher(),x.h,b'q'*32,remotes=x.m)
    with TestClient(app,client=('127.0.0.1',4321)) as client:
        page=client.get('/jobs/new',headers=HDR)
        assert page.status_code==200
        assert title in page.text and 'Codex nativo' in page.text
        assert f'data-acp-profile="{agent_id}" data-external-destination="{machine}:design:{agent_id}"' in page.text
        assert page.text.count(f'data-external-destination="{machine}:design:{agent_id}"') == 1
        path = f'/machines/{machine}/jobs'
        target = f'design|{agent_id}|{session}'
        page = client.get(path, headers=HDR)
        assert page.status_code == 200 and target in page.text
        assert 'design|codex|' not in page.text and title in page.text
        data = fields(page, '/jobs')
        data.update(target=target, delivery='now', title='ACP fixture', instructions='Inert', criteria='Owner result')
        draft = client.post(path + '/preview', data=data, headers=HDR)
        assert draft.status_code == 200 and target in draft.text and not x.db.jobs()
        schedule = {**data, 'delivery': 'schedule', 'kind': 'once', 'tz': 'UTC',
                    'run_at': '2030-11-20T09:00', 'grace_min': '15'}
        schedule_preview = client.post(path + '/preview', data=schedule, headers=HDR)
        assert schedule_preview.status_code == 200 and target in schedule_preview.text and not x.db.jobs()
        schedule = {**schedule, **fields(schedule_preview, '/jobs'), 'confirm_send': 'yes'}
        assert client.post(path, data=schedule, headers=HDR, follow_redirects=False).status_code == 303
        stored = x.m.list_schedules(machine)
        assert len(stored) == 1 and stored[0]['state'] == 'paused' and not x.db.jobs()
        assert stored[0]['target']['machine_id'] == machine
        assert (stored[0]['project_id'], stored[0]['agent_id'], stored[0]['target']['thread_id']) == ('design', agent_id, session)
        data = {**data, **fields(client.get(path, headers=HDR), '/jobs'), 'confirm_send': 'yes'}
        for _ in range(2):
            assert client.post(path,data=data,headers=HDR,follow_redirects=False).status_code==303
    assert len(x.db.jobs())==1
    job=x.db.jobs()[0]
    assert x.db.reserve_next()==job['id']
    x.m.dispatch_queued(job['id'])
    remote=x.m.queued_remote_job(machine,job['id'])
    assert remote['backend'] == backend
    wait(x.m.local_runtime(machine).adapter.acp,remote['id'])
    x.m.refresh_job(machine,remote['id'],'owner')
    assert x.db.job(job['id'])['status']=='succeeded'
    assert x.m._closures().get(remote['id'])['acceptance']=='NOT_REVIEWED'
    assert not x.db.reservations()
    assert (project/'prompts').read_text().splitlines()==[launcher] and not x.h.prompts


@pytest.mark.parametrize('launcher_name', ['agy7', 'droid', 'droid-alt-acp', 'claude-agent-acp'])
def test_authenticated_remote_bridge_releases_project_only_after_acp_terminal(tmp_path, launcher_name):
    from types import SimpleNamespace
    from orchestrator import remote_bridge as rb
    from orchestrator.config import Agent, Project
    from orchestrator.db import DB
    from test_remote_bridge import SECRET, request, wire

    root = tmp_path/'product'
    launcher = fake(root, launcher_name, 'busy', 'thread1')
    backend = LAUNCHERS[launcher_name]
    cfg = SimpleNamespace(herdr_socket='', projects={'demo': Project('demo','Demo',root,'herdr')},
                          agents={'worker': Agent('worker', 'Worker', PROVIDERS[backend].kind, (), {}, ('demo',))})
    db = DB(tmp_path/'app.sqlite')
    binding = rb.Binding('demo', 'worker', 'thread1', backend, ('dispatch', 'status', 'results'),
                         True, True, acp_launcher=launcher)
    remote = rb.BridgeConfig('vm1','central',tmp_path/'aio.toml',tmp_path,(binding,),enabled=True)
    journal = rb.Journal(tmp_path/'journal.sqlite','vm1','central')
    adapter = rb.LocalAdapter(cfg,db,None,None)
    service = rb.BridgeService(remote,journal,adapter,SECRET,clock=lambda:1000)
    raw, headers = wire(service, request())
    assert json.loads(raw)['status']=='DELIVERED'
    assert headers['X-AIO-Signature']==rb.sign_response(SECRET,'1000','a'*32,raw)
    with pytest.raises(rb.RemoteBridgeError):
        service.handle(request(cid='another'))
    with pytest.raises(rb.RemoteBridgeError):
        service.handle(request('results','wrong-session',thread_id='foreign'))
    (root/'finish').touch()
    wait(adapter.acp,'cmd1')
    resumed = rb.BridgeService(remote,journal,rb.LocalAdapter(cfg,db,None,None),SECRET)
    result = resumed.handle(request('results','readback'))['result']
    assert result['technical_status']=='succeeded' and result['phase']=='validated_acp_report'
    assert result['acceptance']=='NOT_INFERRED'
    assert (root/'prompts').read_text().splitlines()==[launcher_name]
    assert resumed.handle(request())['status']=='RECONCILED'
    assert journal.lookup('cmd1')['state']=='RECONCILED'

def test_claude_without_login_is_visible_and_has_no_prompt(tmp_path):
    from orchestrator.remote_availability import normalize_agents, presentation

    project = tmp_path / 'project'
    launcher = fake(project, 'claude-agent-acp', 'logged_out')
    journal = Journal(tmp_path / 'journal.sqlite', 'machine', 'authority')
    executor = AcpExecutor(journal)
    observed = executor.discover(launcher, 'bound-session', project)
    assert observed == {'agent_status': 'blocked', 'verified': False, 'availability_reason': 'acp_auth_required'}
    row = {'project_id': 'demo', 'agent_id': 'claude', 'thread_id': 'bound-session',
           'backend': 'claude', 'profile': 'claude'}
    machine = {'projects': ['demo'], 'agents': {'demo': ['claude']},
               'capabilities': {'demo': {'projects': [{'project_id': 'demo', 'agents': [row]}]}}}
    normalized = normalize_agents(machine, 'demo', [{**row, 'observed': False, 'diagnostic': observed['availability_reason']}])
    machine['availability'] = {'demo': {'agents': normalized}}
    assert 'requiere iniciar sesión' in presentation(machine)[0]['agents'][0]['diagnostic_label']
    request = {'command_id': 'command', 'payload': {'instructions': 'Fixture', 'criteria': ['Evidence']}}
    executor.dispatch(launcher, 'bound-session', project, request)
    wait(executor, 'command')
    result, state = executor.observe(launcher, 'bound-session', project, None, request)
    assert state == 'RECONCILED' and result['phase'] == 'acp_pre_send_rejected'
    assert not (project / 'prompts').exists()


def test_mismatched_provider_and_unsafe_droid_alias_cannot_dispatch(tmp_path):
    from orchestrator.acp_executor import launcher_path

    with pytest.raises(AcpError):
        launcher_path(str(tmp_path / 'droid-alt'), backend='droid')
    with pytest.raises(AcpError):
        launcher_path(str(tmp_path / 'droid'), backend='claude')
    project = tmp_path / 'project'
    launcher = fake(project, 'droid', 'wrong_provider')
    executor = AcpExecutor(Journal(tmp_path / 'journal.sqlite', 'machine', 'authority'))
    assert not executor.discover(launcher, 'bound-session', project)['verified']
    assert not (project / 'prompts').exists()


def test_droid_alt_applies_profile_without_rewriting_shared_history_or_auth(tmp_path):
    from os import environ

    script = Path(__file__).resolve().parents[1] / 'scripts/droid-alt-acp'
    profile = tmp_path / '.droid-alt-home'
    factory = profile / '.factory'
    factory.mkdir(parents=True)
    config = tmp_path / '.config/droid-alt'
    config.mkdir(parents=True)
    binary = tmp_path / '.local/libexec/droid'
    binary.parent.mkdir(parents=True)
    binary.write_text(f'#!{sys.executable}\n'
                      "import json, os, sys\n"
                      "print(json.dumps([os.environ['HOME'], os.environ['XDG_CONFIG_HOME'], "
                      "'FACTORY_API_KEY' in os.environ, *sys.argv[1:]]))\n")
    binary.chmod(0o700)
    primary = tmp_path / '.factory'
    primary.mkdir()
    history = primary / 'history.json'
    history.write_text('shared history fixture')
    (factory / 'history.json').symlink_to(history)
    primary_auth = primary / 'auth.v2.file'
    primary_auth.write_text('primary fixture')
    profile_auth = factory / 'auth.v2.file'
    profile_auth.write_text('profile fixture')
    env = dict(environ, HOME=str(tmp_path), FACTORY_API_KEY='inert fixture')
    args = [str(script), 'exec', '--output-format', 'acp']
    result = subprocess.run(args, env=env, capture_output=True, check=True)
    assert json.loads(result.stdout) == [str(profile), str(config), False, *args[1:]]
    profile_auth.write_bytes(primary_auth.read_bytes())
    result = subprocess.run(args, env=env, capture_output=True)
    assert result.returncode == 2 and not result.stdout
    assert history.read_text() == 'shared history fixture'
    assert profile_auth.read_bytes() == primary_auth.read_bytes()


def test_web_discovery_shows_claude_login_required_without_creating_a_job(multi):
    from starlette.testclient import TestClient
    from orchestrator.web import create_app
    from test_workspace import HDR, InertDispatcher
    from test_remote_web import fields

    x = multi
    root = Path(x.design.project_path)
    launcher = fake(root, 'claude-agent-acp', 'logged_out')
    claude = LocalAgentConfig('design-claude', 'design', 'claude', 'bound-session', str(root),
                              enabled=True, dispatch_enabled=False, acp_launcher=launcher)
    x.cfg = replace(x.cfg, local_project_bridges=(x.design, claude))
    x.m.cfg = x.cfg
    initialize_local_bridges(x.m, x.h)
    machine = x.m.get_machine(claude.machine_id)
    x.m.verify(machine['id'], machine['revision'], 'owner', 'verify-claude-fixture')
    app = create_app(x.cfg, x.db, InertDispatcher(), x.h, b'q' * 32, remotes=x.m)
    with TestClient(app, client=('127.0.0.1', 4321)) as client:
        url = '/machines/design-claude'
        data = fields(client.get(url, headers=HDR), '/availability')
        for _ in range(2):
            client.post(url + '/availability', data=data, headers=HDR)
        page = client.get(url, headers=HDR)
        assert page.status_code == 200 and 'requiere iniciar sesión' in page.text
        assert 'design|claude|bound-session' not in client.get('/jobs/new', headers=HDR).text
    assert not x.db.jobs() and not x.h.prompts and not (root / 'prompts').exists()


@pytest.mark.parametrize('field,value', [('enabled', True), ('dispatch_enabled', True), ('handoff_confirmed', True)])
def test_unlinked_acp_configuration_cannot_enable_work(multi, field, value):
    cfg = LocalAgentConfig('demo-droid', 'design', 'droid', '', multi.design.project_path,
                           acp_launcher='/runtime/droid')
    with pytest.raises(ValueError, match='sin sesión'):
        parse_project_configs([asdict(replace(cfg, **{field: value}))], Path(multi.cfg.local_agent_bridge.project_path))


def test_unlinked_profiles_visible_without_destinations_or_probe_side_effects(multi, monkeypatch):
    from starlette.testclient import TestClient
    from orchestrator.web import create_app
    from test_remote_web import Forms
    from test_workspace import HDR, InertDispatcher

    from orchestrator import acp_executor

    calls = []
    actual_probe = acp_executor.probe_unbound

    def probe_once(launcher, cwd):
        calls.append((launcher, cwd))
        return actual_probe(launcher, cwd)

    monkeypatch.setattr(acp_executor, 'probe_unbound', probe_once)
    x = multi
    x.h.agent_list = lambda: []
    parent = Path(x.design.project_path).parent
    fixture = parent / 'auth-fixture'
    executable = fake(fixture, 'claude-agent-acp', 'logged_out')
    extras = [
        LocalAgentConfig('demo-' + name, 'design', name, '', x.design.project_path, acp_launcher=launcher)
        for name, launcher in [('agy', '/runtime/agy'), ('droid', '/runtime/droid'),
                               ('droid-alt', '/runtime/droid-alt-acp'), ('claude', executable)]
    ]
    entries = parse_project_configs([asdict(b) for b in [x.design, *extras]],
                                    Path(x.cfg.local_agent_bridge.project_path), x.cfg.local_agent_bridge)
    x.cfg = replace(x.cfg, local_project_bridges=entries)
    x.m.cfg = x.cfg
    initialize_local_bridges(x.m, x.h)
    assert all(x.m.local_runtime(b.machine_id) is None for b in extras)
    app = create_app(x.cfg, x.db, InertDispatcher(), x.h, b'q' * 32, remotes=x.m)
    with TestClient(app, client=('127.0.0.1', 4321)) as client:
        for url in ('/agents', '/machines', '/jobs/new'):
            page = client.get(url, headers=HDR)
            assert page.status_code == 200
            assert all(f'data-acp-profile="{b.agent_id}"' in page.text for b in extras)
            assert 'Sin sesión vinculada' in page.text
            assert 'data-external-destination="demo-claude:' not in page.text
        action = '/agents/acp/demo-claude'
        form = next(f['fields'] for f in Forms(page.text).forms if f['action'].startswith(action))
        denied = client.post(action, headers=HDR, data={'csrf': 'incorrect'})
        assert denied.status_code == 403
        diagnostic = client.post(action, headers=HDR, data=form)
        assert diagnostic.status_code == 200 and 'requiere iniciar sesión' in diagnostic.text
        for url in ('/agents', '/jobs/new', '/machines'):
            passive = client.get(url, headers=HDR)
            assert 'requiere iniciar sesión' in passive.text and 'Última comprobación' in passive.text
        assert calls == [(executable, x.design.project_path)]
        assert client.post('/agents/acp/other', headers=HDR, data=form).status_code == 404
    assert not x.db.jobs() and not x.db.reservations() and not (fixture / 'prompts').exists()


def test_correlated_progress_renews_only_the_silence_deadline(monkeypatch):
    import orchestrator.acp_executor as acp
    client=acp.StdioClient(None,'same')
    deadlines=[]
    packets=iter([{'method':'session/update','params':{'sessionId':'same','update':{'sessionUpdate':'plan'}}},
                  {'method':'log','params':{}}, {'id':4,'result':{'stopReason':'end_turn'}}])
    def receive(deadline):
        deadlines.append(deadline)
        return next(packets)
    monkeypatch.setattr(client,'receive',receive)
    monkeypatch.setattr(acp.time,'monotonic',lambda:19)
    monkeypatch.setattr(acp,'TURN_TIMEOUT',10)
    assert client.result(4,20,lambda update:None)['stopReason']=='end_turn'
    assert deadlines==[20,29,29]


def test_restore_waits_for_correlated_history_without_collecting_it(monkeypatch):
    import orchestrator.acp_executor as acp
    client=acp.StdioClient(None,'same')
    packets=iter([{'method':'session/update','params':{'sessionId':'same','update':{'sessionUpdate':'tool_call'}}},
                  {'id':3,'result':{}}])
    deadlines=[]
    def read(deadline):
        deadlines.append(deadline)
        return next(packets)
    monkeypatch.setattr(client,'receive',read)
    monkeypatch.setattr(acp.time,'monotonic',lambda:18)
    monkeypatch.setattr(acp,'RESTORE_IDLE_TIMEOUT',20)
    assert client.result(3,21,restoring=True)=={} and deadlines==[21,38]
    assert not client.tool_calls
